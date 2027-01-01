"""What `baton app` shows about runs, read from ~/.baton/runs. Changes nothing, and starts nothing."""
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import card, config, dashboard, engine, posttests, progress, proof, qwen_failures, reviewed, runs, tools, trial, usage
from .overview import status_of
from .workers import answer_text

NEEDS_YOU = ("needs_decision",) + usage.FAILED
DONE_SHOWN = 40  # jobs from outside the page that ended, given at a time
EVENTS_SHOWN = 600
PLANS_EVERY = 15   # seconds between reads of the tools' usage reports


class Watch:
    def __init__(self):
        self.lock = threading.RLock()
        self.saved = {}       # run folder -> (state.json's time and size, Run)
        self.configs = {}     # project -> (its files' times, config or ConfigError)
        self.plans_read = {}  # project -> (when, cards)
        self.cards = {}       # run id -> (what it was made from, its card)
        self.unproven = {}    # run id -> (its Run, "" or what a test that still failed makes of a job that ended as done)
        self.ended = {}       # run id -> (its Run and config, what its page shows): a long run's proof takes a while

    def runs(self):
        """Every run, reading again only the ones whose state.json changed."""
        root = runs.home() / "runs"
        with self.lock:
            found = {}
            try:
                folders = [e.path for e in os.scandir(root) if e.is_dir()]
            except OSError:
                folders = []
            for folder in folders:
                try:
                    st = os.stat(os.path.join(folder, "state.json"))
                    mark = (st.st_mtime_ns, st.st_size, st.st_ino)
                    old = self.saved.get(folder)
                    found[folder] = old if old and old[0] == mark else (mark, runs.Run(folder))
                except (OSError, ValueError):
                    continue  # being made, damaged, or not a run
            self.saved = found
            return sorted((r for _, r in found.values()), key=lambda r: r.state.get("created", 0))

    def run(self, run_id, project):
        """A run by its full id, only if it belongs to this project."""
        return next((r for r in self.runs() if r.id == run_id and r.state["project"] == project), None)

    def config(self, project):
        """The project's settings. Raises ConfigError when its .baton.json has a mistake."""
        marks = tuple(_mtime(p) for p in (config.EXAMPLE, Path(project, config.PROJECT_FILE)))
        with self.lock:
            old = self.configs.get(project)
            if not old or old[0] != marks:
                try:
                    old = (marks, config.load(project))
                except config.ConfigError as e:
                    old = (marks, e)
                self.configs[project] = old
        if isinstance(old[1], config.ConfigError):
            raise old[1]
        return old[1]

    def config_or_example(self, project):
        try:
            if project:
                return self.config(project)
        except config.ConfigError:
            pass
        return self.config(str(config.BATON_DIR / "baton"))  # a folder without a .baton.json: the example's settings

    def plans(self, project, visible=None, *, chat_replies=0, chat_rerouted=0, chat_models=None, report=None):
        """Cache subscription reports and show current Qwen usage from the page's visible history."""
        cfg = self.config_or_example(project)
        with self.lock:
            when, cards = self.plans_read.get(project, (0, None))
        if cards is None or time.time() - when > PLANS_EVERY:
            cards = [p for p in dashboard.plan_cards(self.runs(), cfg, time.time()) if p["tool"] != "grok"]
            with self.lock:
                self.plans_read[project] = (time.time(), cards)
        if visible is None:
            visible = (r for r in self.runs() if not runs.gone(r.state))
        mine = countable(project, visible)
        models = {name: counts.copy() for name, counts in (chat_models or {}).items()}
        jobs = qwen_jobs(project, mine, models)
        local = chat_replies + jobs["jobs_finished"]
        total = local + chat_rerouted + jobs["jobs_rerouted"]
        activity = dict(jobs, tool="qwen", name="Qwen", local=local, total=total,
                        models=[dict(model=name, **counts) for name, counts in sorted(models.items())],
                        chat_replies=chat_replies, chat_rerouted=chat_rerouted)
        report = report or trial.Report(cfg, compare=True)
        report.jobs(mine)
        if trials := report.results():
            activity["trials"] = trials
        activity["scorecard"] = trial.scorecard([report])
        return cards + [activity], dashboard.thresholds(cfg)

    def card(self, run):
        """A job's card. Made again only when something it's made from changed; the counting itself is done by the job's own baton."""
        status, cfg = status_of(run), self.config_or_example(run.state["project"])
        stamp = posttests.mark(run)
        mark = (run, cfg, status, _mtime(run.dir / "changes.json"), stamp)
        old = self.cards.get(run.id)
        if old and all(a is b or (a == b and i > 1) for i, (a, b) in enumerate(zip(old[0], mark))):
            made = old[1]
        else:
            made = dict(card.of(run, status, cfg, stamp), next=next_plan(cfg, run.state) if status != "done" else None, can=can_do(cfg, run, status), stronger=stronger(cfg, run, status))
            with self.lock:
                self.cards[run.id] = (mark, made)
        return dict(brief(run, status), **made)

    def brief(self, run, status):
        """One job in the list, with whether a job that ended as done has a test that still failed: baton ended those as done once."""
        if status != "done":
            return brief(run, status)
        old = self.unproven.get(run.id)
        stamp = posttests.mark(run)
        if not old or old[0] is not run or old[2] != stamp:
            pattern = self.config_or_example(run.state["project"])["test_command_pattern"]
            old = self.unproven[run.id] = (run, self.doubt(run, pattern, stamp), stamp)
        return dict(brief(run, status), unproven=old[1])

    def detail(self, run):
        """Everything one job's page shows."""
        status, cfg = status_of(run), self.config_or_example(run.state["project"])
        old = self.ended.get(run.id)
        if old and old[0] is run and old[1] is cfg and status != "running":
            return dict(old[2], card=self.card(run))
        shown = self._detail(run, status, cfg)
        if status != "running":
            self.ended[run.id] = (run, cfg, shown)
        return shown

    @staticmethod
    def doubt(run, pattern, stamp=None):
        state = card.assessment(run, "done", pattern, stamp)[0]
        return "" if state == "done" else state

    def _detail(self, run, status, cfg):
        s = run.state
        atts = s["attempts"]
        events = timeline(run, cfg)[-EVENTS_SHOWN:]
        files = {}
        for e in events:
            if e["kind"] == "edit":
                f = files.setdefault(e["text"], {"path": e["text"], "count": 0, "t": 0})
                f["count"], f["t"] = f["count"] + 1, e["t"]
        for path in run.files_touched():  # from runs saved before edits had a time
            files.setdefault(path, {"path": path, "count": 0, "t": 0})
        ended = status != "running"
        onward, can = next_plan(cfg, s) if status != "done" else None, can_do(cfg, run, status)
        return dict(brief(run, status), reason=s["reason"], pictures=s.get("pictures", []), plans=plans_said(s), model_id=atts[-1].get("model_id") if atts else None,
                    last_what=events[-1]["what"] if events else "starting", files=list(files.values()), tests=usage.tests_result(run),
                    handoffs=sum(usage.changes(atts)), events=events, next=onward, can=can,
                    question=card.question(s) if status == "needs_decision" else "", card=self.card(run), full=card.full(run),
                    report=report(run, cfg) if ended else "", proof=proof.show(run, cfg) if ended else "")


def countable(project, visible):
    """A project's jobs for the Qwen figures, each once."""
    return list({r.id: r for r in visible if r.state["project"] == project and not r.state.get("plan_only")
                 and not r.state.get("cleared")}.values())


def count_model(models, name, outcome):
    models.setdefault(name, dict(local=0, rerouted=0))[outcome] += 1


def qwen_jobs(project, visible, models=None):
    """Count each job once against its first local choice, including skips and handoffs to another tag."""
    def local(attempt):
        if attempt.get("tool") == "ollama":
            return qwen_failures.model_tag(attempt.get("model"))

    jobs = {}
    for run in visible:
        s = run.state
        if s["project"] != project or s.get("plan_only"):
            continue
        skipped = next(filter(None, map(local, s.get("initial_skips", ()))), None)
        if skipped:
            jobs[run.id] = skipped, "rerouted"
            continue
        tried = None
        for attempt in s["attempts"]:
            name = local(attempt)
            if tried and name != tried:
                jobs[run.id] = tried, "rerouted"
                break
            tried = name
        else:
            if tried and s["status"] == "done":
                jobs[run.id] = tried, "local"
    if models is not None:
        for name, outcome in jobs.values():
            count_model(models, name, outcome)
    finished = sum(outcome == "local" for _, outcome in jobs.values())
    return {"jobs_finished": finished, "jobs_rerouted": len(jobs) - finished}


def _mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def seconds(iso):
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0


def needs_you(run, status):
    return status in NEEDS_YOU and not run.state.get("dismissed") and not finished_interruption(run, status)


def finished_interruption(run, status):
    return status == "interrupted" and posttests.finished_by_person(run)


def brief(run, status=None):
    """One job in the list. `worked` is how long its workers ran, without the time it waited for you; while it
    runs, `since` is the moment that gives the same number when you count from it."""
    s = run.state
    status = status or status_of(run)
    atts, on = s["attempts"], status == "running"
    updated = seconds(s["updated"])
    spans = [(seconds(a["started"]), seconds(a.get("ended")) or updated) for a in atts]
    last = updated
    if on:
        try:
            last = max(updated, os.stat(run.dir / "events.jsonl").st_mtime)
        except OSError:
            pass  # its worker hasn't said anything yet
    before = sum(max(0, b - a) for a, b in (spans[:-1] if on else spans))
    current = atts[-1] if atts else {}
    return {"id": run.id, "task": s["task"], "route": s["route"], "status": status, "dismissed": bool(s.get("dismissed")),
            "progress": progress.worker(s) if on else "",
            "model": " ".join(filter(None, (current.get("model") or current.get("model_id"), current.get("effort")))),
            "created": s.get("created", 0),
            "since": (spans[-1][0] if spans else s.get("created", 0)) - before if on else None, "worked": None if on else before,
            "last": last, "ended": None if on else updated, "why": progress.route_reason(s),
            "switched": next((w for w in (took_over(atts, i, s) for i in reversed(range(len(atts)))) if w), "")}


def took_over(atts, i, s):
    """Why this attempt wasn't on the route's first choice, or the model changed. Empty when neither."""
    if i == 0 and not atts[i].get("trial") and (s.get("balance") or {}).get("shifted"):
        return plans_said(s)
    if not atts[i].get("plan") or i > 0 and not atts[i - 1].get("plan"):
        return ""
    return proof.takeover_reason(atts, i, s).removeprefix("handoff: ")


def plans_said(s):
    """What balancing decided before the run started, from the plans' reported usage. Empty when it didn't look."""
    return re.sub(r"\Abalance: ", "", (s.get("balance") or {}).get("line") or "")


def can_do(cfg, run, status):
    """The buttons a job has now."""
    if status == "done":
        return []
    can = ["stop"] if status == "running" else ["answer"] if status == "needs_decision" else ["retry"]
    return can + (["stronger"] if stronger(cfg, run, status) else []) + (["handover"] if next_plan(cfg, run.state) else []) + (["dismiss"] if needs_you(run, status) else [])


def stronger(cfg, run, status):
    """The route's stronger model, when this job can go to it now. Else None."""
    try:
        up = None if status in ("running", "done") else engine.stronger_plan(cfg, run.state)
        return up and f"{up['model']} {up['effort']}"
    except config.ConfigError:
        return None


def next_plan(cfg, s):
    """The model `baton continue --switch` would hand it to, or None when the route never switches."""
    try:
        route = cfg["routes"][s["route"]]
        target = config.plan(route[engine.switch_to(cfg, route, s["current"], s["out"], s)], cfg)
        if target and tools.disabled(target["tool"]):
            return None
        return target and not engine.restricted(target, s) and f"{target['model']} {target['effort']}" or None
    except (KeyError, config.ConfigError):
        return None  # the route is gone from the config, or has a mistake


def report(run, cfg=None):
    """Baton's own report for a run that ended. One whose baton died never got to write it, so it says so."""
    if status_of(run) == "interrupted" and run.state["status"] == "running":
        copy = runs.Run(run.dir)
        copy.state.update(status="interrupted", message="Baton ended before the job did (a crash, or the computer shut down). "
                                                        "What it did so far is saved, and it can be picked up again.")
        run = copy
    return engine.report(run, cfg)


def timeline(run, cfg):
    """What happened in a run, oldest first: [{n, t, kind, text, ok, what}]. Runs made before baton
    noted when each message was said show them at the start of their attempt."""
    s, out = run.state, []
    tests = re.compile(cfg["test_command_pattern"], re.I)

    def put(t, kind, text, what, ok=None):
        t = max(t, out[-1]["t"] if out else 0)  # an attempt's start is only known to the second
        out.append({"n": len(out), "t": t, "kind": kind, "text": text[:8000], "ok": ok, "what": what})

    atts, answers = s["attempts"], [x for x in s.get("answers", []) if x.get("at")]
    reviews = list(reviewed.all_of(s))

    def put_reviews(before):
        while reviews and seconds(reviews[0].get("ended") or reviews[0].get("started")) <= before:
            found = reviews.pop(0)
            t = seconds(found.get("ended") or found.get("started"))
            said = reviewed.shown(found, s["status"] == "running")
            put(t, "note", said["line"], "being reviewed" if found.get("state") == "running" else "reviewed")
            for x in reviewed.check_this(said):
                put(t, "note", f"Check this: {x}", "reviewed")

    for i, a in enumerate(atts):
        began = seconds(a["started"])
        if i:
            put_reviews(began)
        while i and answers and answers[0]["at"] < began + 1:
            put(answers[0]["at"], "answer", answers.pop(0)["answer"], "your answer")
        why = took_over(atts, i, s)
        if why:
            put(began, "handoff" if i else "note", why[0].upper() + why[1:], "handed over" if i else "started")
        elif i:
            put(began, "note", f"Carried on with {a['model']} {a['effort']}", "picked up again")
        said = a.get("said_at") or []
        rows = []
        for n, m in enumerate(a["messages"]):
            final = n == len(a["messages"]) - 1
            text = answer_text(m)
            t = said[n] if n < len(said) else (seconds(a.get("ended")) if final else 0)
            if text:
                asks = final and a.get("outcome") == "needs_decision"
                rows.append((t or began, n, "asked" if asks else "said", text, "asked you" if asks else "a message", None))
        for n, x in enumerate(a.get("actions", [])):
            if "edit" in x:
                rows.append((x["t"], n, "edit", x["edit"], f"edited {os.path.basename(x['edit'])}", None))
            else:
                test = x["test"] if "test" in x else bool(tests.search(x["ran"]))
                rows.append((x["t"], n, "test" if test else "command", x["ran"], "ran tests" if test else "ran a command", not x["failed"]))
        for t, _, kind, text, what, ok in sorted(rows, key=lambda r: r[0]):
            put(t, kind, text, what, ok)
    put_reviews(float("inf"))
    if s["status"] not in ("running", "done", "needs_decision") and s.get("message"):
        put(seconds(s["updated"]), "note", s["message"], "ended")
    return out
