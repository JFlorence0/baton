"""`baton app`: a page on this computer to chat, start baton jobs and watch them. One server, for one person.

It listens on 127.0.0.1 only. Every request must name that address as its Host, come from this page or from no
page at all, and carry the cookie of a signed-in browser (signin.py); only the files in OPEN are given without it. The jobs it
starts are ordinary background baton runs in their own sessions, so closing the page or stopping the app never stops one.
"""
import contextlib
import errno
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import background, card, chats, checklist, commands, config, copied,dashboard, dots, gitcard, jobs, launch, ollama, onward, pictures, replay, runs, shells, signin, sounds, starter, terminals, tools, trial, update, usage, watch
from .chats import No
from . import benchmark, posttests, qwen_comparison, qwen_lessons, qwen_log, qwen_reports
from .config import ConfigError
from .pictures import NotAPicture

# Always the same one: the installed app, the sign-in and the notification setting belong to it. Tests set another.
PORT = int(os.environ.get("BATON_APP_PORT") or 8377)
BODY_MAX = 1_000_000
PICKS = 3         # projects with a tab, at most
PICKED_UP = 20    # seconds for a job to be going again
GROK_EVERY = 600  # seconds between asking Grok for its plan usage, if you use Grok
LOOK_AGAIN = float(os.environ.get("BATON_LOOK_AGAIN") or 10)  # seconds between looks at a project macOS keeps it out of, and at the size of its log
LOCAL_AGAIN = float(os.environ.get("BATON_LOCAL_AGAIN") or 30)  # seconds between looks at a local model that can't be used
SIGNED_IN = 400 * 86400  # seconds a browser keeps the cookie, the most Chrome allows. Each time you open the page it starts over
PAGE = Path(__file__).with_name("app.html")
LOGO = Path(__file__).resolve().parent.parent / "docs" / "logo"
ICONS = {"baton-icon-192.png": 192, "baton-icon-512.png": 512, "baton-icon.png": 1024}  # for the Dock; the small ones are made from the last
LOGO_FILES = {"baton-logo-light-slate.svg": "image/svg+xml", "baton-logo-dark-slate.svg": "image/svg+xml",
              **dict.fromkeys(ICONS, "image/png")}
MANIFEST = {"id": "/", "name": "Baton", "short_name": "Baton", "description": "Chat, start jobs and watch them, on this computer.",
            "start_url": "/", "scope": "/", "display": "standalone", "display_override": ["window-controls-overlay"], "background_color": "#f9f9f9", "theme_color": "#ffffff",
            "icons": [{"src": f"/logo/{name}", "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any"} for name, n in ICONS.items()]}
# All that's given without signing in: a browser fetches these without the cookie.
OPEN = {"/manifest.webmanifest": "application/manifest+json", **{f"/logo/{name}": kind for name, kind in LOGO_FILES.items()}}


def project_name(path):
    return os.path.basename(path) or path


def _count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def _lesson_cards(cfg, records):
    model = config.local_model(cfg)["name"]
    approved = {k: r for k, r in records.items() if r.get("approval")}
    used = {r["lesson_id"] for task in ("bulk", "project_qa") for r in qwen_lessons.rank(approved, task, model)}
    eligible = approved.copy()
    cards = []
    ordered = sorted(records.items(), key=lambda item: (
        item[0] not in approved, item[1]["status"] == "disabled", -len(item[1]["occurrence_ids"]), item[0]))
    for key, record in ordered[:6]:
        if not qwen_lessons.valid(key, record):
            continue
        proof = record.get("proof", {})
        reasons = qwen_lessons.unproved(cfg, record)
        if not reasons and key not in approved and qwen_lessons._outdated(cfg, record):
            reasons = [qwen_lessons.HISTORY]
        if not reasons and record["status"] == "candidate":
            eligible[key] = record
        cards.append(dict(id=key, action=record["action"], task=record["task"], model=record["model"],
                          status=qwen_lessons._state(record, key in used, model), approved=key in approved,
                          support=len(record["occurrence_ids"]), reasons=reasons,
                          pairs={source: _count(proof[source].get("paired"))
                                 for source in ("local", "simulated") if source in proof}))
    ranked = {r["lesson_id"] for task in ("bulk", "project_qa") for r in qwen_lessons.rank(eligible, task, model)}
    for card in cards:
        card["suggested"] = not card["approved"] and card["id"] in ranked
    return cards


def _private_cases(cfg):
    project = cfg["project"]
    # As in 'lessons list', recheck support and expired approvals before describing them.
    records = qwen_lessons.load(project, cfg)
    if records is None:
        return dict(initialized=False)
    with qwen_log.locked(project) as store:
        data = qwen_log.reconcile(store, project, write=False)
        rows = data["occurrences"]
        recipes = store.visible_records(qwen_log.REPRODUCTIONS, data)
        visible = {k: r for k, r in records.items() if all(i in rows for i in r["occurrence_ids"])}
        cases = []
        for key in sorted(rows, key=lambda k: (rows[k]["date"] or "", k), reverse=True)[:5]:
            row = rows[key]
            status = "No recipe"
            if key in recipes:
                try:
                    recipe, measurement = qwen_reports._record(recipes[key])
                    status = "Unchecked recipe"
                    if measurement:
                        matched = qwen_reports._matches(recipe, measurement["result"])
                        status = "Simulation matched" if matched else "Simulation mismatch"
                except (ValueError, KeyError, TypeError):
                    status = "Invalid recipe"
            cases.append(dict(id=key, task=row["task"], model=row["requested_model"], category=row["category"], takeover=row["takeover"],
                              repair=row["repair_outcome"], grade=row["grade"]["total"],
                              pattern_count=data["patterns"][row["pattern_id"]]["count"], reproduction=status))
    lessons = _lesson_cards(cfg, visible)
    return dict(initialized=True, count=len(rows), patterns=len(data["patterns"]), cases=cases,
                authored=len(recipes), lessons=lessons, lesson_count=len(visible))


def _times(summary):
    def seconds(t):
        return t if type(t) in (int, float) and 0 <= t < 2**53 else None
    return dict(n=_count(summary["n"]), median=seconds(summary["median"]), p90=seconds(summary["p90"]))


def _repair_card(row, source="observed"):
    """Copy only counters and fixed advice. A saved experiment can contain arbitrary extra text."""
    def arm(summary):
        fields = ("n", "started", "verified", "accepted", "takeovers", "completed", "failed", "ungraded",
                  "timeouts", "safety_failures", "calls", "tokens", "incomplete")
        return dict({k: _count(summary.get(k)) for k in fields}, time=_times(summary["time"]))

    advice = row if source == "observed" else row["proposals"][0]
    allowed = ("Historical results", "Settings changed", "Hosted model changed", "No active trial",
               "Scripted failures only", qwen_comparison.INSUFFICIENT, "Safety regression", "Lost a correct result",
               "Incomplete hosted evidence", "Worse hosted usage", "Incomplete timing evidence",
               "Tail time regression", "No demonstrated improvement", qwen_comparison.TAIL_WARNING)
    warnings = [s for s in allowed if s in advice["reasons"] or s in advice["warnings"]]
    if row.get("stale") and "Settings changed" not in warnings:
        warnings.append("Settings changed")
    control, assigned = arm(row["control"]), arm(row["repair"]["assigned"])
    if source == "local" and advice["recommend"] is True:
        # A saved proposal can't overrule missing or inconsistent measurements on the page.
        if any(a[k] is None for a in (control, assigned) for k in ("n", "takeovers", "safety_failures")):
            warnings.append("Incomplete measurements")
        else:
            enough = min(control["n"], assigned["n"]) >= trial.COMPARE_LEAST
            checked = qwen_comparison.advise(control, assigned, enough=enough, lost=False)
            warnings.extend(checked["reasons"] + checked["warnings"])
    window = row["window"][:10] if source == "observed" else ""
    return dict(source=source, control=control, assigned=assigned,
                window=window if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", window) else None,
                limit=_count(row["policy"]["local_limit_seconds"] if source == "observed" else row.get("limit_seconds")),
                started=arm(row["repair"]["started"]), warnings=list(dict.fromkeys(warnings)),
                favorable=source != "simulated" and advice["recommend"] is True and not warnings
                and not advice["reasons"] and not advice["warnings"],
                pairs=_count(row.get("pairs")), eligible_pairs=_count(row.get("eligible_pairs")),
                outside={k: _times(row["outside_local"][k]) for k in ("control", "repair")} if source == "observed" else {})


def _repair_results(cfg):
    observed = qwen_comparison.observed(cfg)
    def priority(cohort):
        return cohort["window"], bool(cohort["control"]["n"] and cohort["repair"]["assigned"]["n"])

    cohorts = sorted(observed["cohorts"], key=priority, reverse=True)
    results = [_repair_card(row) for row in cohorts[:5]]
    for report in qwen_comparison.latest(cfg):
        results.append(_repair_card(report, report["source"]))
    return dict(eligible=observed["eligible"], excluded=observed["excluded_total"], groups=len(cohorts),
                unmatched=sum(observed["excluded"].get(k, 0) for k in ("no_matching_control", "no_matching_repair")),
                results=results)


class App:
    """What the page can see and do. Everything except the project list is about the selected project."""

    def __init__(self, started_in, behind=False):
        self.lock = threading.RLock()
        self.behind = behind  # whether launchd runs it in the background
        self.address = ""  # the page's own, once it has one
        self.code = update.Code()
        self.gate, self.doing, self.closing = threading.Lock(), 0, False
        self.asked, self.passed, self.failed = False, None, (None, "")  # a restart: wanted, the code that passed its trial, and the code that didn't with why
        self.access = {}  # project -> what keeps workers out of it, or None; only in the background
        self.local = (None, None)  # the project whose local model was checked last, and what's wrong with it or None
        self.moved = threading.Event()  # set when the selected project changes, so even a quick switch away and back is checked
        self.watch = watch.Watch()
        self.git_cards = gitcard.Cache()
        self.shells = shells.Sessions()
        self.chats = chats.Chats(self.watch)
        self.settings_file = signin.folder() / "settings.json"
        try:
            self.settings = json.loads(self.settings_file.read_text())
        except (OSError, ValueError):
            self.settings = {}
        self.settings = {"project": self.settings.get("project"), **{k: [p for p in self.settings.get(k) or [] if isinstance(p, str)] for k in ("picked", "added")},
                         "providers": tools.provider_settings(self.settings.get("providers")),
                         "sounds": sounds.settings(self.settings.get("sounds")), "seen": dots.saved(self.settings.get("seen"))}
        self.bell = sounds.Bell(self.watch, self.chats, lambda: self.settings["sounds"])
        self.chats.heard = self.bell.replied
        if Path(started_in, config.PROJECT_FILE).exists() and str(started_in) not in self.settings["added"]:
            self.settings["added"].append(str(started_in))
        known = self.projects(self.watch.runs())
        picked = self.picked(known)
        if self.settings["project"] not in known:
            self.settings["project"] = picked[0] if picked else str(started_in) if str(started_in) in known else (known[0] if known else None)
        if self.project and self.project not in picked:
            if len(picked) < PICKS:  # from before there were tabs
                self.settings["picked"] = picked + [self.project]
            else:  # it was only visited, see choose()
                self.settings["project"] = picked[0]
        runs.save_private(self.settings_file, self.settings)

    # Projects
    def projects(self, every):
        """Folders baton has run in or you added, that still exist. The most recently used come first."""
        used = [r.state["project"] for r in reversed(every)]
        return [p for p in dict.fromkeys(used + self.settings["added"]) if os.path.isdir(p)]

    @property
    def project(self):
        return self.settings["project"]

    def select_project(self, path):
        # Under the same lock as shell input. Even a quick switch away and back retires the old IDs.
        if path != self.project:
            self.shells.clean(all_sessions=True)
            self.settings["project"] = path
            self.moved.set()

    def picked(self, known):
        """The projects with a tab, in the order you picked them."""
        return [p for p in dict.fromkeys(self.settings["picked"]) if p in known][:PICKS]

    def choose(self, body):
        """Open a project. One without a tab gets one, if there's room. With visit it opens without a tab when there's none."""
        with self.lock:
            path, picked = self.pickable(body)
            if path not in picked and not (body.get("visit") is True and len(picked) >= PICKS):
                self.settings["picked"] = self.with_one_more(picked, path)
            self.select_project(path)
            runs.save_private(self.settings_file, self.settings)
        return {}

    def pick(self, body):
        """Tick or untick a project in the list. The open one stays open, unless it's the one you untick."""
        with self.lock:
            path, picked = self.pickable(body)
            if not isinstance(body.get("on"), bool):
                raise No("Say whether to tick it or untick it.")
            if body["on"] == (path in picked):
                return {}
            if body["on"]:
                picked = self.with_one_more(picked, path)
            else:
                if len(picked) == 1:
                    raise No("At least one project stays picked.")
                n = picked.index(path)
                picked.remove(path)
                if path == self.project:
                    self.select_project(picked[max(0, n - 1)])
            self.settings["picked"] = picked
            if not self.project or not os.path.isdir(self.project):  # its folder is gone, or there was none yet
                self.select_project(picked[0])
            runs.save_private(self.settings_file, self.settings)
        return {}

    def pickable(self, body):
        path, known = text_of(body, "path"), self.projects(self.watch.runs())
        if path not in known:
            raise No("That project isn't in the list.")
        return path, self.picked(known)

    def with_one_more(self, picked, path):
        if len(picked) >= PICKS:
            raise No(f"{os.path.basename(path)} isn't one of your {PICKS} picked projects. Untick one in the project list first.")
        return picked + [path]

    def add(self, body):
        given = text_of(body, "path")
        path = Path(given).expanduser()
        if not path.is_absolute():
            raise No("Give the folder's full path, starting with / or ~.")
        if not path.is_dir():
            raise No("There's no folder there.")
        path = path.resolve()
        if not (path / config.PROJECT_FILE).is_file():
            raise No("That folder has no .baton.json. Add one first (copy baton.example.json), then try again.")
        try:
            config.load(path)
        except ConfigError as e:
            raise No(f"Its settings have a mistake: {e}")
        with self.lock:
            if str(path) not in self.settings["added"]:
                self.settings["added"].append(str(path))
                runs.save_private(self.settings_file, self.settings)
        return {"path": str(path)}

    def set_provider(self, body):
        tool, enabled = body.get("tool"), body.get("enabled")
        if tool not in tools.SWITCHABLE or not isinstance(enabled, bool) or body.keys() - {"project", "tool", "enabled"}:
            raise No("Choose Claude or Codex and switch it on or off.")
        with self.lock:
            providers = {**self.settings["providers"], tool: enabled}
            with tools.provider_lock():
                runs.save_private(self.settings_file, dict(self.settings, providers=providers))
            self.settings["providers"] = providers
            # Cached job actions depend on the available handoff and escalation targets.
            with self.watch.lock:
                self.watch.cards.clear()
                self.watch.ended.clear()

    # Sounds
    def set_sounds(self, body):
        """Only these four settings, and a sound only by its name from the list: never a path."""
        with self.lock:
            fresh = {k: body.get(k, old) for k, old in self.settings["sounds"].items()}
            if not all(ok(fresh[k]) for k, ok in sounds.ALLOWED.items()):
                raise No("That isn't one of the sound settings.")
            self.settings["sounds"] = fresh
            runs.save_private(self.settings_file, self.settings)

    def hear(self, body):
        """The button next to a sound: play it as it's set now, also while sounds are off."""
        if body.get("kind") not in ("done", "needs"):
            raise No("There's no such sound.")
        chosen = self.settings["sounds"]
        sounds.play(chosen[body["kind"]], chosen["volume"])

    # What you've opened
    def opened(self, run):
        return dots.opened(self.settings["seen"], run.id, watch.seconds(run.state["updated"]))

    def see(self, body):
        """The page has these jobs of its project on screen, in their chat or on their own page. Only those that finished are noted."""
        ids = body.get("jobs")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise No("That isn't a list of jobs.")
        fresh = {r.id: watch.seconds(r.state["updated"]) for r in self.chats.runs()
                 if r.id in ids and r.state["project"] == self.project and watch.status_of(r) == "done" and not self.opened(r)}
        if fresh:
            with self.lock:
                old = {i: at for i, at in self.settings["seen"]["jobs"].items() if (runs.home() / "runs" / i).is_dir()}
                self.settings["seen"] = dict(self.settings["seen"], jobs={**old, **fresh})
                runs.save_private(self.settings_file, self.settings)

    # What the page shows
    def listed(self, run, status, handled):
        """One job for a list, with its dot. handled: the ones baton sees to itself."""
        j = dict(self.watch.brief(run, status), handled=run.id in handled or watch.finished_interruption(run, status))
        return dict(j, dot=dots.of(j, self.opened(run)))

    def state(self, _):
        project = self.project
        report = trial.Report(self.watch.config_or_example(project), compare=True)
        with self.chats.lock:  # so a chat deleted right now takes its jobs along
            whole, every, mine = self.watch.runs(), self.chats.runs(), self.chats.jobs()  # whole: also the runs of deleted chats
            chat_activity = self.chats.chat_activity(project, report)
        here, needs, going, handled = {}, {}, {}, self.chats.onward.handled()  # what baton sees to itself doesn't need you
        shown, known = {}, {r.id for r in every}  # shown: project -> the dots its own is the most urgent of
        with self.chats.lock:
            for c in self.chats.all.values():
                asks = self.chats.onward.asks(c)
                if asks:
                    needs[c["project"]] = needs.get(c["project"], 0) + asks
                begins = any(m["kind"] == "job" and m["starting"] and m["job"] not in known for m in c["messages"])
                shown.setdefault(c["project"], []).extend(dots.of_chat_itself(asks, c["busy"] or begins, self.chats.busy_itself(c)))
        for r in every:
            status = watch.status_of(r)
            if r.state["project"] == project or not (status == "done" and self.opened(r)):  # another project's old ones have nothing to show
                j = self.listed(r, status, handled)
                shown.setdefault(r.state["project"], []).append(j["dot"])
                if r.state["project"] == project:
                    here[r.id] = j
            if watch.needs_you(r, status) and r.id not in handled:
                needs[r.state["project"]] = needs.get(r.state["project"], 0) + 1
            if status == "running":
                going[r.state["project"]] = going.get(r.state["project"], 0) + 1
        problem, routes = None, []
        if project:
            try:
                routes = list(self.watch.config(project)["routes"])
            except ConfigError as e:
                problem = f"This project's settings have a mistake, so nothing can start: {e}"
        plans, thresholds = self.watch.plans(project or "", every, report=report, **chat_activity)
        if project and not problem and (experiments := benchmark.latest(report.cfg)):
            plans[-1]["scorecard"]["benchmarks"] = experiments
        others = [j for j in reversed(here.values()) if j["id"] not in mine]
        rest = [j for j in others if not in_sight(j)]
        listed = self.chats.listed(project, here, whole)
        for c in listed:
            for j in c["jobs"]:
                j.setdefault("dot", dots.of(j, False))  # one that's still choosing its route
            c["dot"] = dots.first(dots.of_chat_itself(c["asks"], c["busy"], c["going"]) + [j["dot"] for j in c["jobs"]])
        known_projects = self.projects(whole)
        checked, local_problem = self.local
        return {"local_problem": local_problem if checked == project else None,
                "code": self.code.running, "update": self.news_of_update(whole), "login": self.login(), "blocked": self.access.get(project),
                "project": project, "problem": problem, "plans": plans, "thresholds": thresholds, "routes": routes,
                "providers": dict(self.settings["providers"], qwen=True),
                "news": self.bell.told(), "chime": self.bell.chime,
                "sounds": dict(self.settings["sounds"], names=sounds.NAMES, by="server" if sounds.player() else "page"),
                "chats": listed, "deleted": self.chats.deleting.listed(project), "other": [j for j in others if in_sight(j)],
                "done": {"count": len(rest), "failed": sum(j["status"] in watch.NEEDS_YOU and not (j["dismissed"] or j["handled"]) for j in rest), "dot": dots.first(j["dot"] for j in rest)},
                "picked": self.picked(known_projects), "picks": PICKS,
                "projects": [{"path": p, "name": project_name(p), "needs": needs.get(p, 0), "running": going.get(p, 0), "dot": dots.first(shown.get(p, ()))} for p in known_projects]}

    def scorecard(self, _):
        """The Qwen scorecard of every project in the list together. Asked for only while the page shows it: it reads each
        project's history by its own settings."""
        seen = set()
        reports = {p: trial.Report(self.watch.config_or_example(p), seen) for p in self.projects(self.watch.runs())}
        with self.chats.lock:
            every = self.chats.runs()
            for project, report in reports.items():
                self.chats.chat_activity(project, report)
        for project, report in reports.items():
            report.jobs(watch.countable(project, every))
        return trial.scorecard(list(reports.values()))

    def eligible_jobs(self, query):
        project = self.project
        if not project or any(query.get(key, project) != project for key in ("project", "path")):
            raise No("This preview is only available for the selected project.")
        with self.chats.lock:
            return replay.preview(project, self.chats.runs())

    def improvements(self, query):
        """Only on demand. Reading comparison history on every state poll would slow ordinary work."""
        project = self.project
        if not project or query.get("project") != project or query.get("path", project) != project:
            raise No("Select the project again to see its Qwen results.")
        try:
            cfg = self.watch.config(project)
        except ConfigError:
            raise No("Check this project's settings before reading the Qwen results.") from None
        settings = cfg.get("qwen_trial") or {}
        card = dict(enabled=settings.get("quick_repair", False), active=trial.active(cfg),
                    sampled=settings.get("sampled_review", False), bulk=bool(settings.get("bulk_paths")))
        for name, read in (("log", _private_cases), ("repair", _repair_results)):
            try:
                card[name] = read(cfg)
            except Exception:
                card[name] = None  # don't return paths, bad fields or a misleading zero
        if self.project != project:
            raise No("The selected project changed.")
        return card

    def done(self, query):
        """The jobs behind "Show done", newest first: as many as its page has room for, and how many there are."""
        n, mine, handled = query.get("n", ""), self.chats.jobs(), self.chats.onward.handled()
        if not re.fullmatch(r"[1-9]\d{0,5}", n, re.A):
            raise No("That isn't a number of jobs.")
        outside = (self.listed(r, watch.status_of(r), handled) for r in reversed(self.chats.runs()) if r.state["project"] == self.project and r.id not in mine)
        rest = [j for j in outside if not in_sight(j)]
        return {"jobs": rest[:int(n)], "count": len(rest)}

    def search(self, query):
        return {"chats": self.chats.search(self.project, query.get("q", ""))}

    def git(self, query):
        project = self.project
        if not project or query.get("project") != project:
            raise No("This project was changed in another tab. Reload the page.")
        data = self.git_cards.get(project)
        if self.project != project:
            raise No("This project was changed in another tab. Reload the page.")
        return data

    # Your dictionary of commands: not about any one project, and never part of api/state
    def saved_commands(self, query):
        return {"commands": commands.load(), "folder": self.project}

    def save_command(self, body):
        commands.save(body)

    def delete_command(self, body):
        commands.delete(body.get("name"))

    # The terminal cards: the same in every project, and never part of api/state either
    def terminals(self, _):
        listed = terminals.listed()
        if not listed["terminals"]:
            return listed
        known = {}
        for path in self.projects(self.watch.runs()):
            known.setdefault(Path(os.path.realpath(path)), path)
        for card in listed["terminals"]:
            saved = card.pop("folder")
            folder = os.path.expanduser(saved) if isinstance(saved, str) else ""
            if not os.path.isabs(folder):
                continue
            working = Path(os.path.realpath(folder))
            path = next((known[p] for p in (working, *working.parents) if p in known), os.path.normpath(folder))
            card["project"] = {"name": project_name(path), "path": path}
        return listed

    def terminal_output(self, query):
        return terminals.output(query.get("id"), query.get("since"))

    def start_terminal(self, body):
        return terminals.start(terminals.only(body, "name"), body.get("values"))

    def stop_terminal(self, body):
        terminals.stop(terminals.only(body, "id"))

    def keep_terminal(self, body):
        terminals.keep_running(terminals.only(body, "id"))

    def terminal_again(self, body):
        return terminals.again(terminals.only(body, "id"))

    def close_terminal(self, body):
        terminals.close(terminals.only(body, "id"))

    def shell_action(self, body, action):
        with self.lock:
            if self.closing or not self.project or body.get("project") != self.project:
                raise No("This project is no longer open.")
            if action in ("open", "test"):
                observe = None
                if action == "test" and "message" in body:
                    from . import test_commands
                    with self.chats.lock:
                        chat = self.chats.get(self.project, text_of(body, "chat"))
                        message = next((m for m in chat["messages"] if m["id"] == body["message"]), None)
                        command = text_of(body, "command")
                        if command != body["command"] or set(body) != {"project", "chat", "message", "command", "rows", "cols"}:
                            raise No("Use the exact test shown in the chat.")
                        if not message or message.get("test_command") != command or message.get("done"):
                            raise No("This test request is no longer available.")
                        if why := test_commands.refusal(command, command, self.watch.config(self.project)):
                            raise No(why)
                        request = {k: v for k, v in body.items() if k not in ("chat", "message")}
                        result = self.shells.open(self.project, request, test=True)
                        message["done"] = self.chats.clock()
                        self.chats.save(chat)
                        return result
                if action == "test" and "job" in body:
                    def observe(command):
                        return self.observation(body, command)
                return self.shells.open(self.project, body, test=action == "test", observe=observe)
            return self.shells.use(self.project, body, close=action == "close")

    def observation(self, body, command, target=None):
        run = self.watch.run(body.get("job"), self.project)
        if not run or runs.gone(run.state) or os.environ.get("BATON_WORKER"):
            raise No("Choose an available job in this project.")
        return posttests.Observation(run, command, self.watch.config_or_example(self.project)["test_command_pattern"], target=target)

    def report_test(self, body):
        with self.lock:
            if self.closing or not self.project or self.project != body.get("project"):
                raise No("Choose a test in this project.")
            field = "target" if "target" in body else "command"
            if (set(body) != {"project", "job", field, "outcome"} or not isinstance(body[field], str)
                    or not body[field] or body["outcome"] not in ("passed", "failed")):
                raise No("Choose the test and whether it passed or failed.")
            try:
                self.observation(body, body.get("command", ""), body.get("target")).finish(reported=body["outcome"])
            except (ValueError, OSError) as e:
                raise No(f"Couldn't save this result. {e}")

    def close_shells(self):
        with self.lock:
            self.closing = True
            self.shells.clean(all_sessions=True)

    def job(self, query):
        with self.chats.lock:
            project = self.project
            run = self.run(query.get("id"))
            chat = self.chats.jobs().get(run.id)
            job_part = self.chats.job_part(project, chat, run.id)
            detail = self.watch.detail(run)
            found = {r.id: r for r in self.watch.runs() if r.state["project"] == project}
            finish_test = self.chats.finish_test_offer(chat, detail["card"], found)
        return dict(detail, chat=chat and {"id": chat["id"], "title": chat["title"]}, card=dict(detail["card"], job_part=job_part, finish_test=finish_test),
                    dot=self.listed(run, watch.status_of(run), self.chats.onward.handled())["dot"])

    def changes(self, query):
        """The lines a job changed, only when its page asks: they can be long."""
        return {"diffs": card.changed_lines(self.run(query.get("id")))}

    def chat(self, query):
        with self.chats.lock:
            project = self.project
            shown = self.chats.shown(project, query.get("id"))
            chat = self.chats.get(project, shown["id"])
            found = {r.id: r for r in self.watch.runs() if r.state["project"] == project}
            jobs_here = dict.fromkeys(m["job"] for m in shown["messages"] if m.get("job") in found)
            cards = {job: self.watch.card(found[job]) for job in jobs_here}
            for c in cards.values():
                c["finish_test"] = self.chats.finish_test_offer(chat, c, found)
            for part in (shown["parts"] or {}).get("parts", []):
                if offer := part.get("finish_test"):
                    part["finish_test"] = cards.get(offer["job"], {}).get("finish_test")
            return dict(shown, cards=cards)

    def copy(self, query):
        """The text the copy icon of a job, a plan or an old report copies. A job is read as it stands at the click."""
        if query.get("message"):
            m = next((m for m in self.chats.get(self.project, query.get("chat"))["messages"] if m["id"] == query["message"]), None)
            make = {"plan": copied.plan, "report": copied.report, "summary": copied.summary}.get(m and m["kind"])
            if not make:
                raise No("There's nothing to copy there.")
            return {"text": make(m)}
        chat = self.chats.jobs().get(query.get("job"))
        if chat and chat["project"] == self.project and not self.watch.run(query["job"], self.project):
            m = next(m for m in chat["messages"] if m["kind"] == "job" and m["job"] == query["job"])
            if m["starting"]:
                return {"text": copied.starting(m)}
        run = self.run(query.get("job"))
        return {"text": copied.job(run, self.watch.card(run))}

    # Chatting
    def send(self, body):
        chat = text_of(body, "chat") if body.get("chat") else None
        added = body.get("pictures") or []
        carried = {"from": text_of(body, "from"), **{k: text_of(body, name) if body.get(name) else "" for k, name in (("text", "note"), ("more", "more"))}} if body.get("from") else None
        if "shortcut" in body:
            if body.get("text") or added or carried:
                raise No("Send a file action by itself.")
            return {"chat": self.chats.send(self.project, chat, "", False, keep=body.get("keep") is not False,
                                            shortcut=body["shortcut"], policy=body.get("policy"))}
        return {"chat": self.chats.send(self.project, chat, "" if added and not body.get("text") else text_of(body, "text"), body.get("direct") is True, added, carried, body.get("keep") is not False, policy=body.get("policy"))}

    def carry(self, query):
        return self.chats.carry(self.project, query.get("id"), self.address)

    # Pictures
    def upload(self, query, data):
        """Keep one picture until its message is sent. It's for the chat or job the page names now, and no other."""
        if query.get("project") != self.project or not self.project:
            raise No("This project was changed in another tab. Reload the page.")
        if query.get("job"):
            where = ("job", self.project, self.run(query["job"]).id)
        else:
            where = ("chat", self.project, self.chats.get(self.project, query["chat"])["id"] if query.get("chat") else "")
        return {"picture": self.chats.waiting.add(data, where)}

    def picture(self, query):
        """(its type, its bytes), for one of a chat's or a job's own pictures."""
        name = query.get("name")
        if query.get("job"):
            run = self.run(query["job"])
            if name not in run.state.get("pictures", []):
                raise No("That picture isn't in this job.")
            path = run.picture(name)
        else:
            path = self.chats.picture(self.project, query.get("chat"), name)
        kind, data = pictures.read(path)
        return pictures.KINDS[kind], data

    def quiet(self, body):
        self.chats.stop(self.project, text_of(body, "chat"))

    def override(self, body):
        self.chats.yours(self.project, text_of(body, "chat"), text_of(body, "message"), "refused")

    def start(self, body):
        self.chats.yours(self.project, text_of(body, "chat"), text_of(body, "message"), "held")

    def control(self, body):
        self.chats.control(self.project, text_of(body, "chat"), text_of(body, "do"))

    def decide(self, body):
        with self.chats.lock:
            self.chats.onward.decide(self.chats.get(self.project, text_of(body, "chat")), text_of(body, "message"), body.get("answers"))

    def migrated(self, body):
        with self.chats.lock:
            self.chats.onward.migrated(self.chats.get(self.project, text_of(body, "chat")), text_of(body, "message"))

    def upload_card(self, body):
        """A button on an upload card. Nothing but this request can press one."""
        self.chats.uploads.act(self.project, *(text_of(body, k) for k in ("chat", "message", "do", "mark")))

    def upload_picture(self, query):
        """(its type, its bytes): baton's own copy of a card's picture, which is what would be sent."""
        return self.chats.uploads.picture(self.project, query.get("chat"), query.get("message"))

    def run(self, run_id):
        run = self.project and next((r for r in self.chats.runs() if r.id == run_id and r.state["project"] == self.project), None)
        if not run:
            raise No("That job isn't in this project.")
        return run

    def dashboard(self):
        cfg = self.watch.config_or_example(self.project or "")
        return dashboard.render(dashboard.collect(self.project or "", cfg))

    # One job: each of these only when its page offers it
    def stop(self, body):
        starting = body.get("job")
        chat = self.chats.jobs().get(starting) if isinstance(starting, str) else None
        if chat and chat["project"] == self.project and not self.watch.run(starting, self.project):
            jobs.stop_starting(starting)  # it's still choosing a route, so there's no run to keep
            return
        done, said = jobs.stop(runs.Run(self.offered(body, "stop").dir))
        if not done:
            raise No(said[0].upper() + said[1:])

    def answer(self, body):
        tickets = body.get("pictures") or []
        text = "The answer is in the attached pictures." if tickets and not body.get("text") else text_of(body, "text")
        run = self.offered(body, "answer")
        self.may_go_on(run, held=True)
        files = self.chats.waiting.paths(tickets, ("job", self.project, run.id))
        chat, names = self.chats.jobs().get(run.id), []
        if chat and files:  # they're part of its chat too, under the same names as in the job
            with self.chats.lock:
                names = self.chats.keep(chat, [pictures.read(path) for path in files])
            files = self.chats.files(chat, names)
        with self.chats.lock:
            if chat and self.chats.onward.hold_answer(chat, run, text, names):  # paused, or its files are in use: it goes on by itself
                self.chats.waiting.drop(tickets)
                self.chats.add(chat, "note", job=run.id, text=f"You answered “{chats.short(run.state['task'], 60)}”: {text}", tell=f"The person answered job {run.id}: {text}", **chats.with_some(pictures=list(names)))
                return
        try:
            self.pick_up(body, "answer", chats.picture_flags(files), " -" if text == "-" else text, names)  # a bare - would mean stdin
        except Exception:
            for path in self.chats.files(chat, names) if names else []:
                path.unlink(missing_ok=True)  # nothing was sent; the page still has them
            raise
        self.chats.waiting.drop(tickets)

    def retry(self, body):
        self.pick_up(body, "retry", [])

    def stronger(self, body):
        self.pick_up(body, "stronger", ["--stronger"])

    def hand_over(self, body):
        self.pick_up(body, "handover", ["--switch"])

    def dismiss(self, body):
        run = runs.Run(self.offered(body, "dismiss").dir)
        run.state["dismissed"] = runs.now()
        run.write_state()

    def mark_part_done(self, body):
        self.chats.mark_part_done(body.get("project"), text_of(body, "job"))

    def finish_tested(self, body):
        if body.get("confirmed") is not True:
            raise No("Confirm that you ran the tests and they passed.")
        run = self.run(text_of(body, "job"))
        if run.state["project"] != body.get("project"):
            raise No("That job isn't in this project.")
        self.chats.finish_tested(run, body.get("part"), body.get("revision"))

    def offered(self, body, what):
        run = self.run(body.get("job"))
        if what not in self.watch.detail(run)["can"]:
            raise No(f"That job is {watch.status_of(run).replace('_', ' ')} now, so that can't be done.")
        return run

    def may_go_on(self, run, held=False):
        """Raises No when this job may not be picked up now: its chat is being deleted, or files are being put back in its project. held: a
        chat that keeps going can keep an answer until then."""
        with self.chats.lock:
            chat = self.chats.jobs().get(run.id)
            if chat:
                self.chats.deleting.free(chat)
            if not (held and chat and onward.on(chat)):
                self.chats.deleting.ready(run.state["project"])

    def pick_up(self, body, what, flags, answer=None, names=()):
        """`baton continue` in the background, like a chat outside would do it. Returns once it's going."""
        run = self.offered(body, what)
        with self.chats.lock:  # its chat isn't deleted between this look and noting that the job is on its way
            self.run(run.id)
            if run.id in self.chats.moving:
                raise No("That's already on its way.")
            self.may_go_on(run)
            self.chats.moving.add(run.id)
        try:
            shown = self.watch.card(run)
            onward = shown["stronger" if what == "stronger" else "next"]
            if watch.status_of(run) == "running":
                done, said = jobs.stop(runs.Run(run.dir))
                if not done:
                    raise No(said[0].upper() + said[1:])
            child = jobs.spawn(["continue", *flags, "--", run.id] + ([answer] if answer else []), run.id, cwd=self.project)
            threading.Thread(target=child.wait, daemon=True).start()
            until = time.time() + PICKED_UP
            while time.time() < until:
                ended = child.returncode is not None  # looked at first: it may save its number and end in between
                if runs.Run(run.dir).state.get("pid") == child.pid:
                    break
                if ended:
                    raise No(jobs.outcome(run.id)[2][-1500:] or "Baton ended without picking it up, and didn't say why.")
                time.sleep(0.1)
        finally:
            self.chats.moving.discard(run.id)
        chat, task = self.chats.jobs().get(run.id), chats.short(run.state["task"], 60)
        if chat:
            with self.chats.lock:
                checklist.picked_up(chat, run.id)
            did = {"answer": f"answered “{task}”: {answer}", "retry": f"picked “{task}” up again", "handover": f"handed “{task}” to {onward}", "stronger": f"handed “{task}” to {onward}"}[what]
            self.chats.add(chat, "note", job=run.id, text=f"You {did}", tell=f"The person {did} (job {run.id})", **chats.with_some(pictures=list(names)))

    def part(self, body):
        self.chats.part(self.project, text_of(body, "chat"), text_of(body, "part"), text_of(body, "do"))

    def rename(self, body):
        self.chats.rename(self.project, text_of(body, "chat"), body.get("title"))

    # Deleting chats
    def delete(self, body):
        return self.chats.deleting.delete(self.project, body.get("chats"))

    def restore(self, body):
        return self.chats.deleting.restore(self.project, body.get("chats"))

    def forget(self, body):
        return self.chats.deleting.forget(self.project, body.get("chats"))

    def leaving(self, body):
        self.chats.deleting.keep(self.project, text_of(body, "chat"), body.get("on"))

    def undo(self, query):
        return {"undo": self.chats.deleting.undo_of(self.project, query.get("id"))}

    def do_undo(self, body):
        return self.chats.deleting.do(self.project, text_of(body, "chat"), body.get("do"))

    # Starting when you log in
    def login(self):
        if not background.launchctl():
            return None
        on = background.is_on()
        return {"on": on, "here": self.behind, "trouble": background.trouble() if on and not self.behind else None}

    def set_login(self, body):
        """Off never stops the app you're looking at; `baton app --background off` does."""
        if not isinstance(body.get("on"), bool):
            raise No("That isn't on or off.")
        try:
            if body["on"]:
                background.turn_on()
            elif self.behind:
                background.forget()
            else:
                background.turn_off()
        except (background.Problem, OSError, subprocess.TimeoutExpired) as e:
            raise No(f"That didn't work: {e}")

    # A newer version of baton's own code
    def news_of_update(self, every):
        if not self.code.changed():
            return None
        return {"asked": self.asked, "waiting": self.busy_with() if self.asked else None, "why": self.failed[1] if self.failed[0] == self.code.now else None,
                "job": any(r.state["project"] == str(config.BATON_DIR) and watch.status_of(r) == "running" for r in every)}

    def restart(self, _):
        if not self.code.changed():
            raise No("Baton already runs the code that's on this computer.")
        self.asked = True

    @contextlib.contextmanager
    def at_work(self):
        """Around everything the page asks to do, so a restart never comes in the middle of it."""
        with self.gate:
            if self.closing:
                raise No("Baton is restarting. Nothing was sent; try again in a moment.")
            self.doing += 1
        try:
            yield
        finally:
            with self.gate:
                self.doing -= 1

    def busy_with(self):
        """What a restart has to wait for, or None."""
        with self.chats.lock:
            undoing = self.chats.deleting.at_work()
            if undoing:
                return undoing
            if self.chats.talking:
                return "the chat has answered"
            if self.chats.moving or any(m["kind"] == "job" and m["starting"] for c in self.chats.all.values() for m in c["messages"]):
                return "the job has started"
        return "its sound has played" if self.bell.waiting else None

    def may_restart(self):
        """Whether to restart now. Only after you asked, with nothing in progress, and with new code that was seen to start."""
        if not self.asked or self.busy_with():
            return False
        now = update.fingerprint()
        if now != self.passed:
            why = update.trial()
            if update.fingerprint() != now:
                return False  # it's being changed right now: look again
            if why:
                self.failed, self.asked = (now, why), False
                return False
            self.passed = now
        with self.gate:
            if self.doing or self.busy_with():
                return False
            self.closing = True  # nothing new gets in from here on
        return True

    def keep_access(self, tell):
        """In the background: whether macOS lets workers into the selected project, tried from here. Again while it doesn't."""
        while True:
            project = self.project
            if project not in self.access or self.access[project]:
                self.access[project] = background.access(project) if project else None
                tell(access={"project": project, "problem": self.access[project]} if project else None)
            until = time.time() + LOOK_AGAIN
            while time.time() < until and self.project == project:
                time.sleep(0.5)

    def local_trouble(self, project):
        """What's wrong with the local model this project uses, or None. Settings with a mistake have a message of their own."""
        try:
            cfg = self.watch.config(project) if project else None
            return ollama.problem(config.local_model(cfg)["name"]) if cfg and config.uses_local(cfg) else None
        except ConfigError:
            return None
        except Exception:
            traceback.print_exc()
            return None

    def keep_local_checked(self):
        """Away from the page's own requests: whether the selected project's local model can be used. Again while it can't."""
        said = None
        while True:
            self.moved.clear()  # before reading the project, so a switch during the check counts too
            project = self.project
            problem = self.local_trouble(project)
            self.local = (project, problem)
            if problem and problem != said:  # once, not every time it looks
                print(f"baton: {problem}", flush=True)
            said = problem
            self.moved.wait(LOCAL_AGAIN if problem else None)

    READS = {"api/state": state, "api/git": git, "api/done": done, "api/search": search, "api/scorecard": scorecard, "api/job": job, "api/job/changes": changes, "api/chat": chat, "api/chat/carry": carry, "api/chat/undo": undo, "api/copy": copy, "api/commands": saved_commands,
             "api/scorecard/eligible": eligible_jobs, "api/scorecard/improvements": improvements,
             "api/terminals": terminals, "api/terminals/output": terminal_output}
    ACTS = {"api/project": choose, "api/project/pick": pick, "api/project/add": add, "api/background": set_login, "api/restart": restart, "api/sounds": set_sounds, "api/sounds/hear": hear, "api/chat/send": send, "api/chat/stop": quiet, "api/chat/part": part, "api/chat/rename": rename, "api/chats/delete": delete, "api/chats/restore": restore, "api/chats/forget": forget, "api/chat/leaving": leaving, "api/chat/undo": do_undo,
            "api/chat/override": override, "api/chat/start": start, "api/chat/control": control, "api/chat/decide": decide, "api/chat/migrated": migrated, "api/chat/upload": upload_card, "api/seen": see,
            "api/job/stop": stop, "api/job/answer": answer, "api/job/retry": retry, "api/job/handover": hand_over, "api/job/stronger": stronger, "api/job/dismiss": dismiss,
            "api/job/mark-part-done": mark_part_done, "api/job/finish-tested": finish_tested,
            "api/job/test-result": report_test,
            "api/provider": set_provider, "api/commands/save": save_command, "api/commands/delete": delete_command,
            "api/shell/open": lambda self, body: self.shell_action(body, "open"),
            "api/shell/test": lambda self, body: self.shell_action(body, "test"),
            "api/shell/exchange": lambda self, body: self.shell_action(body, "exchange"),
            "api/shell/close": lambda self, body: self.shell_action(body, "close"),
            "api/terminals/start": start_terminal, "api/terminals/stop": stop_terminal, "api/terminals/keep": keep_terminal,
            "api/terminals/again": terminal_again, "api/terminals/close": close_terminal}
    ANYWHERE = ("api/project", "api/project/pick", "api/project/add", "api/background", "api/restart", "api/sounds", "api/sounds/hear",
                "api/provider",
                "api/commands/save", "api/commands/delete", "api/terminals/start", "api/terminals/stop", "api/terminals/keep",
                "api/terminals/again", "api/terminals/close")  # the ones that aren't about the project the page is showing

    def act(self, path, body):
        if path not in self.ANYWHERE and body.get("project") != self.project:
            raise No("This project was changed in another tab. Reload the page.")
        return self.ACTS[path](self, body) or {}

    def details(self):
        return str(background.log_file()) if self.behind else "The terminal running `baton app`"

    def post_reports(self):
        """Every second, page open or not: what became of the chats' jobs."""
        while True:
            try:
                if not self.closing:
                    self.chats.tick()
            except Exception:
                traceback.print_exc()
            time.sleep(1)

    def listen(self):
        """Every second, page open or not: what stopped, for the sounds and the page's notifications."""
        while True:
            try:
                self.bell.tick()
            except Exception:
                traceback.print_exc()
            time.sleep(1)

    def keep_grok_fresh(self):
        """Grok keeps its usage nowhere, so it's asked now and then, away from the page's own requests."""
        while True:
            try:
                usage.refresh_grok(self.watch.runs(), self.watch.config_or_example(self.project or ""))
            except Exception:
                traceback.print_exc()
            time.sleep(GROK_EVERY)


def in_sight(j):
    """Whether a job started elsewhere is on the page's list by itself: it runs, or waits for you. The rest is behind "Show done"."""
    return j["status"] == "running" or (j["status"] == "needs_decision" and not j["dismissed"])


def text_of(body, key):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise No("That was empty.")
    if len(value) > chats.TEXT_MAX:
        raise No(f"That's too long: {len(value):,} characters, and the limit is {chats.TEXT_MAX:,}.")
    return value.replace("\0", "").strip()


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "baton", ""
    timeout = 30

    def do_GET(self):
        url = urlsplit(self.path)
        if not self.from_here(post=False):
            return self.refuse()
        if url.path in OPEN:
            return self.open_file(url.path)
        given = parse_qs(url.query).get("code", [""])[0]
        if url.path == "/" and given:
            if not signin.use(given) and not self.signed_in():
                return self.signed_out("That address was used already, or is older than a minute.")
            self.send_response(303)  # from the address to a cookie no script can read
            self.keep_signed_in()
            self.send_header("Location", "/")
            return self.finish_with(b"", "text/plain")
        if not self.signed_in():
            return self.signed_out()
        try:
            if url.path == "/":
                return self.page(self.server.page, "frame-ancestors 'none'", self.keep_signed_in)
            if url.path == "/dashboard":
                return self.page(self.server.app.dashboard(), "frame-ancestors 'self'")
            asked = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path in ("/api/picture", "/api/upload/picture"):
                kind, data = (self.server.app.picture if url.path == "/api/picture" else self.server.app.upload_picture)(asked)
                self.send_response(200)
                return self.finish_with(data, kind)
            read = App.READS.get(url.path.lstrip("/"))
            if not read:
                return self.json({"error": "There's nothing here."}, 404)
            with posttests.page_read():
                return self.json(read(self.server.app, asked))
        except (No, NotAPicture) as e:
            return self.json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page went away
        except Exception as e:
            return self.failed(e)

    def do_POST(self):
        if not self.from_here(post=True):
            return self.refuse()
        if not self.signed_in():
            return self.signed_out()
        path = urlsplit(self.path).path.lstrip("/")
        if path == "api/picture":
            return self.upload()
        try:
            size = int(self.headers.get("Content-Length") or -1)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json" or not 0 <= size <= BODY_MAX:
                return self.json({"error": "That's too long to send, or isn't what this page sends."}, 400)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError:
            return self.json({"error": "That couldn't be read."}, 400)
        if path not in App.ACTS:
            return self.json({"error": "There's nothing here."}, 404)
        try:
            with self.server.app.at_work():
                done = self.server.app.act(path, body)
            return self.json(done)
        except (No, ConfigError, NotAPicture) as e:
            return self.json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            return self.failed(e)

    def upload(self):
        """One picture's bytes, with a limit of its own. Who may send it was checked already, like any other request."""
        try:
            size = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            size = -1
        if self.headers.get("Content-Type") != "application/octet-stream" or size < 0:
            return self.json({"error": "That isn't what this page sends."}, 400)
        if size > pictures.BYTES:
            return self.json({"error": f"That picture is too big: {size / 1e6:.1f} MB, and the limit is {pictures.BYTES / 1e6:.1f} MB."}, 400)
        try:
            data = self.rfile.read(size)
            if len(data) < size:
                return self.json({"error": "That picture didn't arrive whole. Try again."}, 400)
            with self.server.app.at_work():
                done = self.server.app.upload({k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}, data)
            return self.json(done)
        except (No, NotAPicture) as e:
            return self.json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as e:
            return self.failed(e)

    # Who's asking
    def from_here(self, post):
        """The Host must be this server's own address, so a name that points at 127.0.0.1 gets nothing (DNS
        rebinding). Anything another website makes your browser send names that site, or says it's cross-site."""
        if self.headers.get_all("Host") != [self.server.host]:
            return False
        origin = self.headers.get("Origin")
        if origin != f"http://{self.server.host}" and (post or origin is not None):
            return False
        return self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")

    def signed_in(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.server.cookie and signin.fits(value):
                return True
        return False

    def keep_signed_in(self):
        self.send_header("Set-Cookie", f"{self.server.cookie}={signin.cookie()}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SIGNED_IN}")

    def refuse(self):
        self.send_response(403)
        self.finish_with(b"This request didn't come from baton's own page.\n", "text/plain; charset=utf-8")

    def signed_out(self, why=""):
        """The page itself says what to do, and looks again every few seconds, so it opens once you've signed in."""
        if urlsplit(self.path).path != "/":
            return self.json({"error": "You're signed out. Run `baton app` in Terminal to sign in again.", "signed_out": True}, 403)
        self.send_response(403)
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.finish_with(SIGNED_OUT.replace("__WHY__", why).encode(), "text/html; charset=utf-8")

    # What it gets
    def json(self, data, status=200):
        self.send_response(status)
        self.finish_with(json.dumps(data).encode(), "application/json")

    def page(self, html, policy, more=lambda: None):
        self.send_response(200)
        more()
        self.send_header("Content-Security-Policy", policy)
        self.finish_with(html.encode(), "text/html; charset=utf-8")

    def open_file(self, path):
        """The manifest or one of the logo's files, by its exact name, so no other file can be asked for."""
        if path == "/manifest.webmanifest":
            data = json.dumps(MANIFEST).encode()
        else:
            try:
                data = (LOGO / path.rpartition("/")[2]).read_bytes()
            except OSError:
                return self.json({"error": "There's nothing here."}, 404)
        self.send_response(200)
        self.finish_with(data, OPEN[path])

    def finish_with(self, body, kind):
        for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                            ("Cross-Origin-Resource-Policy", "same-origin"), ("Cross-Origin-Opener-Policy", "same-origin")):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def failed(self, e):
        traceback.print_exc()
        self.json({"error": f"Baton hit a mistake of its own: {type(e).__name__}. {self.server.app.details()} has the details."}, 500)

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", PORT), Handler)
        self.app, self.port = None, self.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self.cookie = f"baton-{self.port}"  # cookies are shared by every port, so the name says which
        self.page = page()

    def handle_error(self, request, client_address):
        pass  # a browser that hung up


SIGNED_OUT = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>baton</title>
<meta http-equiv="refresh" content="5;url=/"><style>
:root { color-scheme: light dark; } body { font: 15px/1.5 system-ui, sans-serif; display: grid; place-items: center; min-height: 90vh; margin: 0 24px; text-align: center; }
h1 { font-size: 18px; margin: 0 0 6px; } p { margin: 0 0 6px; } code { font-family: ui-monospace, Menlo, monospace; }
</style></head><body><main><h1>You're signed out</h1><p>Run <code>baton app</code> in Terminal to sign in.</p><p>__WHY__</p></main></body></html>
"""


def page():
    """app.html, allowed to run its own script and nothing else (by its hash), and knowing which code it belongs to."""
    html = PAGE.read_text().replace("__CODE__", update.RUNNING, 1)
    return html.replace("__SCRIPT_HASH__", dashboard.script_hash(re.search(r"<script>(.*?)</script>", html, re.S).group(1)), 1)


def serve(project, behind=False):
    """Be the running app, until Ctrl-C or until launchd says so. Only one can be; behind is the background one, which waits its turn."""
    told = {"end": False}  # set by signals, read below: a handler must not take a lock
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: told.update(end=True))
    again = "BATON_APP_LOCK" in os.environ  # restarted for an update: the page is open and comes back by itself
    lock, other = launch.take_lock(behind, told)
    if not lock:
        return 0 if told["end"] else launch.join(other)
    if again:
        adopt()
    about = {"background": behind}

    def tell(**more):
        about.update(more)
        launch.write_lock(lock, **about)
    server = listening(behind, told, tell)
    if not server:
        return 0 if told["end"] else 1
    signin.key(make=True)
    app = server.app = App(project, behind)
    app.address = f"http://{server.host}/"
    if behind and background.is_on():
        background.put_starter()
    tell(port=server.port, waiting=None)
    work = [server.serve_forever, app.keep_grok_fresh, app.post_reports, app.listen, app.chats.deleting.keep_clearing]
    for one in work + ([lambda: app.keep_access(tell), keep_log_short] if behind else []):
        threading.Thread(target=one, daemon=True).start()
    print(f"baton app: http://{server.host}/" + ("" if behind else "\nPress Ctrl-C to stop the page. Jobs keep running without it."), flush=True)
    threading.Thread(target=app.keep_local_checked, daemon=True).start()  # here, so what it prints comes after the address
    if not behind and not again:
        launch.open_page(server.port)
    while not told["end"]:
        with app.lock:
            app.shells.clean()
        if app.may_restart() and not told["end"]:
            server.shutdown()
            server.server_close()
            app.close_shells()
            app.chats.lock.acquire()  # and kept: no job is being sent off while this process is replaced
            print("baton: restarting with the new code.", flush=True)
            os.set_inheritable(lock.fileno(), True)  # it's never let go of, so no other app gets in between
            os.environ["BATON_APP_LOCK"] = str(lock.fileno())
            os.execv(update.COMMAND[0], [*update.COMMAND, *sys.argv[1:]])  # the same process carries on with the new code, so its jobs and launchd notice nothing
        time.sleep(0.2)
    server.shutdown()
    app.close_shells()
    app.chats.close()
    print("\nbaton: the page is closed. Jobs keep running; `baton app` shows them again.", flush=True)
    return 0


def listening(patient, told, tell):
    """The server on its one port, or None. When another program has it, say so; a patient one tries until it's free."""
    said = False
    while not told["end"]:
        try:
            return Server()
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
        if not said:
            why = f"Baton always uses port {PORT}, and {launch.port_user(PORT)} has it now. Quit that program, then run `baton app` again."
            tell(waiting=why)
            print(f"baton: {why}", flush=True)
            said = True
        if not patient:
            return None
        time.sleep(2)
    return None


def adopt():
    """See off the jobs started before a restart, once each ends. They're still this process's children."""
    listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    for pid, parent in (map(int, row.split()) for row in listed.splitlines() if len(row.split()) == 2):
        if parent == os.getpid():
            threading.Thread(target=see_off, args=(pid,), daemon=True).start()


def see_off(pid):
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def keep_log_short():
    while True:
        starter.trim(background.log_file())
        time.sleep(LOOK_AGAIN)
