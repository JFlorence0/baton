"""The sampled grading pilot of the Qwen trial: qwen_trial.sampled_review, off unless a project turns it on.

It is only about exact replacements in one text file, whose whole result is known before Qwen starts. Codex grades every one of them
until 30 in a row have passed. After that it grades one in five, and Baton accepts the others on its own check of the bytes. Whatever
is failed, unclear or outside these rules is graded as always, and so is everything after a regression, until 30 in a row pass again.

~/.baton/pilot.json is the only record of who has graduated. It is never made again from the run history, so clearing or deleting work
can't bring a revoked pilot back, and losing the file means starting from nothing. It holds ids and fixed phrases, no text of a job:

  {project: {"key": what the evidence is for, "streak": [[event, run], ...], "open": {event: {"run", "epoch"}} being graded now,
             "epoch": goes up at every setback, so a job from before one is no evidence after it, "suspended": why, "returned": why}}
"""
import contextlib
import fcntl
import hashlib
import json
from pathlib import Path

from . import areas, config, footprint, measurements, ollama_worker, prompts, reader, review, router, runs, shortcuts, tools, trial

VERSION = 1   # of the rules here, sampling included. It is part of each selection and each cohort
VERIFIER = 3  # raise it when verify() or outside() changes what they accept: evidence from before then no longer counts
NEEDED, JOBS, ONE_IN = 30, 10, 5
LEAST = 8.0   # the trial's own passing grade

BROKEN = "Baton's record of the pilot couldn't be used"
REGRESSED = "Codex did not accept a graded result"
CORRECTED = "a linked job corrected an accepted result"
UNGRADED = "a grade is missing"
MOVED = "files changed, or it isn't certain who changed them"


def on(cfg):
    return (cfg.get("qwen_trial") or {}).get("sampled_review") is True and trial.active(cfg)


def selected(event_id):
    """Whether this attempt is one of the one in five. The same answer for the same attempt, always."""
    return int(hashlib.sha256(f"{VERSION}:{event_id}".encode()).hexdigest(), 16) % ONE_IN == 0


# What the evidence is for

def _digest(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def policy(cfg, project):
    """One project, trial window, kind of work and version of the rules and prompts. The prompts are read, so an edit to one counts."""
    sample = {"exact_replacement": {"files": {"a.md": {}}, "old": "old", "new": "new"}}
    told = prompts.exact_worker(sample, {"tool": "ollama"}) + prompts.TRIAL_JUDGE
    settings = cfg["qwen_trial"]
    checks = [(a["files"], a["tests"]) for a in cfg["areas"].values() if a.get("tests")]
    return _digest(VERSION, VERIFIER, str(project), trial._utc(config.trial_window(settings)[0]), "replace", told,
                   sorted(settings.get("bulk_paths", [])), checks, cfg["claude_allowed_tools"], cfg["claude_denied_tools"],
                   cfg["sensitive_words"], cfg["sensitive_route"], cfg["review"]["codex"], config.local_plan(cfg))


def cohort(cfg, run, att):
    told = trial.guidance(att["trial"])  # an approved lesson starts the evidence again, and so does rolling it back
    return _digest(policy(cfg, run.state["project"]), att["tool"], att["model"], att.get("model_id"),
                   att.get("effort"), att["trial"].get("rules_version"), *([told] if told else []))


def _listed(told):
    return [list(lesson) for lesson in told]  # as JSON gives it back


def rules_version(state, plan, prompt):
    """Project instructions appended to the actual prompt, without retaining their text."""
    return _digest(prompt.removeprefix(prompts.exact_worker(state, plan)))


def outside(run, cfg, att):
    """Why this exact replacement isn't the pilot's kind of work, or None."""
    s, event = run.state, att["trial"]
    if (att.get("tool") != "ollama" or att.get("plan") != "trial" or "quick_repair" in event):
        return "it isn't a current trial replacement"
    if reason := replacement_scope(run, cfg, event, att["trial_targets"]):
        return reason
    if len(s["attempts"]) != 1:
        return "it is more than one plain replacement"
    if review.due(run, cfg) or s.get("reviews") or att.get("fixes"):
        return "it needs an independent review"
    return None


def replacement_scope(run, cfg, event, targets):
    """Document, request and permission checks shared by the two independent pilots."""
    s, paths = run.state, list(run.state["exact_replacement"]["files"])
    if not trial.active(cfg):
        return "the trial has ended"
    if (event.get("kind") != "worker"
            or event.get("starts_at") != trial._utc(config.trial_window(cfg["qwen_trial"])[0])
            or s["project"] != cfg["project"] or s["route"] != "bulk" or s["exact_replacement"].get("version") != 1):
        return "it isn't a current trial replacement"
    if event.get("source_id") != run.id or event.get("attempt") != 1 or s.get("touches") != paths:
        return "the attempt and the request don't match"
    if len(paths) != 1 or targets != paths:
        return "it changes more than one file"
    path = paths[0]
    if not path.lower().endswith(trial.WRITING_FILES):
        return "it changes something other than a text document"
    if event["task_type"] != "bulk" or not ollama_worker.permitted(path, cfg["qwen_trial"].get("bulk_paths", [])):
        return "the file isn't in bulk_paths"
    if any(s.get(k) for k in ("repairs", "repair", "answers", "plan_only", "plan_text", "part_of_plan", "pictures")):
        return "it is more than one plain replacement"
    exact = s["exact_replacement"]
    if not shortcuts.valid_paths(paths) or s["task"] != shortcuts.task(exact):
        return "the task isn't the structured replacement"
    if (s.get("sensitive") or s.get("sorter_sensitive") or router.sensitive(s["route"], s["task"], cfg)
            or any(trial._blocked(text) for text in (path, exact["old"], exact["new"]))):
        return "it is sensitive work"
    return None


# Baton's own check

def verify(run, cfg, att):
    """("passed", "failed" or "uncertain", why). Works the result out again from the file's bytes before the job, and never goes by
    what the worker said or by the check made when it finished."""
    exact = run.state["exact_replacement"]
    [(path, saved)] = exact["files"].items()
    edits = [a["edit"] for a in att["actions"] if "edit" in a]
    if att.get("scope_refused") or any(p != path for p in edits) or att["files"] != [path]:
        return "failed", "the attempt went outside its file"
    checked = att.get("verification") or {}
    if any(c["outcome"] == "failed" for c in checked.get("checks", [])):
        return "failed", "a required check failed"
    if (edits != [path] or not att.get("exit_confirmed") or not att.get("model_id")
            or any(att.get(k) for k in ("under_way", "cut_off_edits", "uncertain_edits", "pending_files", "stopped",
                                        "blocked", "not_run", "interrupted_checks"))):
        return "uncertain", MOVED
    if (checked.get("outcome") != "passed" or checked.get("checks_incomplete")
            or any(t.get("failed") or t.get("blocked") for t in att.get("tests", []))):
        return "uncertain", "a check couldn't be completed"
    project = run.state["project"]
    try:
        root = reader.Project(project, tools.baton_home())
        shortcuts.decode(json.dumps(exact, ensure_ascii=False))
        if any(reader.Git.of(root.root).run("ls-files", "-u", "-z")):
            return "uncertain", "the project has an unresolved merge"
        before = footprint.starting(run, path)
        if not before or hashlib.sha256(before[0]).hexdigest() != saved["sha256"] or before[1] != saved["mode"]:
            return "uncertain", "the file isn't certain to have started as it was submitted"
        data, old, new = before[0], exact["old"].encode(), exact["new"].encode()
        at = data.find(old)
        if not old or at < 0 or data.find(old, at + 1) >= 0:
            return "uncertain", "the old text didn't occur exactly once"
        expected = data[:at] + new + data[at + len(old):]
        if hashlib.sha256(expected).hexdigest() != saved["expected"]:
            return "uncertain", "the expected result isn't certain"
        relative = Path(path)
        with ollama_worker.directory(root.root, relative.parts[:-1]) as folder:
            info, raw = ollama_worker.original(folder, relative.name)
            now = ollama_worker.fingerprint(raw, info, folder)
        required = [_digest(t) for t in _required(root, cfg, path)]
    except Exception:  # not in git, a link in its place, unreadable: whatever it is, it isn't proof
        return "uncertain", "the file couldn't be checked"
    if raw != expected:
        return "failed", "the file isn't exactly the expected result"
    if now["mode"] != saved["mode"] or now["parent"] != saved["parent"]:
        return "failed", "the file's permissions or folder changed"
    checks = checked.get("checks", [])
    if [c.get("command_id") for c in checks] != required or any(c.get("outcome") != "passed" for c in checks):
        return "uncertain", "a required check couldn't run here"
    return ("passed", "") if footprint.only_change(run, path) else ("uncertain", MOVED)


def _required(root, cfg, path):
    return dict.fromkeys(t for area in cfg["areas"].values() if areas.covered(path, area["files"], root.root)
                         for t in area.get("tests", []))


def run_checks(run, cfg, att, request):
    """Run area tests while the original local budget and queue reservation still apply."""
    if att["outcome"] != "done" or not att.get("exit_confirmed") or outside(run, cfg, att):
        return
    try:
        _run_checks(run, cfg, att, request)
    except (OSError, reader.No, ValueError, RuntimeError):
        att["verification"]["checks_incomplete"] = True


def _run_checks(run, cfg, att, request):
    root = reader.Project(run.state["project"], tools.baton_home())
    rules = {"allow": cfg["claude_allowed_tools"], "deny": cfg["claude_denied_tools"]}
    for command in _required(root, cfg, att["trial_targets"][0]):
        # The sandbox has a 60 second timeout. Don't launch a check that could outlive the request.
        left = request.remaining()
        if request.cancelled() or (left is not None and left < 60):
            break
        started = measurements.now()
        _, failed, blocked = ollama_worker.run_command(root, rules, command)
        outcome = "uncertain" if blocked else "failed" if failed else "passed"
        ended = att["verification"]["ended"] = measurements.now()
        att["verification"].setdefault("checks", []).append(dict(command_id=_digest(command), started=started, ended=ended, outcome=outcome))
        if outcome != "passed":
            break


# The record

def _read():
    try:
        book = json.loads((runs.home() / "pilot.json").read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(book, dict):
        raise ValueError(BROKEN)
    return book


def _reset(project):
    return runs.home() / ("pilot-" + _digest(str(project)) + ".reset")


@contextlib.contextmanager
def _record(project):
    """This project's row, {} when it has none, with every other baton kept out. Saved on leaving, or not at all on an error."""
    runs.home().mkdir(parents=True, exist_ok=True)
    with open(runs.home() / "pilot.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Leave a project-only marker across a crash or failed write. Even on a full disk a
        # failed revocation must never expose an old streak or discard other projects' data.
        reset = _reset(project)
        interrupted = reset.exists()
        reset.touch(mode=0o600)
        book = _read()
        if interrupted:
            book[str(project)] = {}
        yield book.setdefault(str(project), {})
        runs.save_private(runs.home() / "pilot.json", book)
        reset.unlink()


def graduated(row):
    streak = row["streak"]
    return (len(streak) >= NEEDED and all(isinstance(e, str) and e and isinstance(j, str) and j for e, j in streak)
            and len({event for event, _ in streak}) == len(streak)
            and len({job for _, job in streak}) >= JOBS)


def state(row):
    if graduated(row):
        return "suspended" if row["suspended"] else "sampling"
    return "returned" if row["returned"] else "collecting"


def _doubt(row, why):
    """Something isn't known. It breaks a streak that is still being built, and holds sampling back until a later job passes in full."""
    row["epoch"] += 1
    if graduated(row):
        row["suspended"] = why
    else:
        row["streak"] = []


def _revoke(row, why):
    """Something was wrong. All the evidence goes."""
    if graduated(row) or row["returned"]:
        row["returned"] = why
    row.update(epoch=row["epoch"] + 1, streak=[], suspended=None)


def _disqualified(event):
    got = _grade(event) or event.get("judgment")
    return isinstance(got, dict) and (got.get("usable_as_is") is False or got.get("problem") not in (None, "none") or
                                      type(got.get("total")) in (int, float) and got["total"] < LEAST)


def _grade(event):
    """Revalidate saved data before it can qualify a job, including after a restart."""
    reviewer = event.get("reviewer") or {}
    if reviewer.get("tool") == "codex" and reviewer.get("status") == "ok":
        try:
            return trial.score(event.get("judgment"))
        except (TypeError, ValueError):
            pass
    return None


def _clear_up(row, mine):
    """Close what ended without a verdict, such as a job that crashed while it was graded. True when another grade is still on its way."""
    waiting = False
    for event_id, entry in list(row["open"].items()):
        if event_id == mine:
            continue
        try:
            s = runs.Run(runs.home() / "runs" / entry["run"]).state
        except (OSError, ValueError):
            s = {"status": "gone", "attempts": []}
        if s["status"] == "running" and runs.at_work(s):
            waiting = True
            continue
        del row["open"][event_id]
        events = [a["trial"] for a in s["attempts"] if (a.get("trial") or {}).get("event_id") == event_id]
        if any(map(_disqualified, events)):
            _revoke(row, REGRESSED)  # it was graded, and baton was cut off before it noted that here
        else:
            _doubt(row, UNGRADED)
    return waiting


# What the engine calls

def decide(run, cfg, att, why):
    """Once per attempt, after it ended and before any grade: True when this one may do without. why is what is wrong with it already.
    What was decided is saved on its event. Nothing here can fail a job: any trouble means a grade."""
    if (not att.get("trial") or "quick_repair" in att["trial"]
            or (cfg.get("qwen_trial") or {}).get("sampled_review") is not True
            or not run.state.get("exact_replacement")):
        return False
    event = att["trial"]
    if reason := outside(run, cfg, att):
        event["pilot"] = dict(version=VERSION, mode="outside", why=reason)
        return False
    if why:
        verification = att.get("verification") or {}
        wrong = (att.get("scope_refused") or verification.get("outcome") == "failed"
                 or any(c.get("outcome") == "failed" for c in verification.get("checks", [])))
        outcome, reason = ("failed", "the attempt failed its own check") if wrong else ("uncertain", "the attempt didn't finish")
    else:
        outcome, reason = verify(run, cfg, att)
    chosen = selected(event["event_id"])
    event["pilot"] = dict(version=VERSION, mode="full", state="suspended", selected=chosen, evidence=0,
                          verification=dict(version=VERIFIER, outcome=outcome, why=reason))
    try:
        key = cohort(cfg, run, att)
        with _record(run.state["project"]) as row:
            if row.get("key") != key or row.get("version") != VERSION:
                row.clear()
                row.update(version=VERSION, key=key, policy=policy(cfg, run.state["project"]), streak=[], open={}, epoch=0,
                           suspended=None, returned=None, judge="")
                if told := trial.guidance(event):
                    row["lessons"] = _listed(told)
            waiting = _clear_up(row, event["event_id"])
            if outcome == "failed":
                _revoke(row, reason)
            elif outcome != "passed":
                _doubt(row, reason)
            now = state(row)
            repeated = any(e == event["event_id"] for e, _ in row["streak"]) or event["event_id"] in row["open"]
            mode = "full"
            if not trial.active(cfg):
                event["pilot"]["why"] = "the trial has ended"
            elif outcome == "passed" and now == "sampling" and not repeated and row["judge"]:
                if chosen:
                    mode = "sampled"
                elif not waiting:
                    mode = "unsampled"
            if mode != "unsampled":
                row["open"][event["event_id"]] = dict(run=run.id, epoch=row["epoch"])
            found = dict(mode=mode, state=now, evidence=len(row["streak"]), cohort=key, judge=row["judge"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        event["pilot"]["why"] = BROKEN
        return False
    event["pilot"].update(found)
    if mode != "unsampled":
        return False
    # No call was made, and that is known: nothing spent, and nothing missing.
    event["reviewer"].update(status="unsampled", skip="unsampled", counted=True)
    return True


def settle(run, att, why):
    """After the grade of a job that decide() sent to one. why is why it was handed over, or "" when it was accepted."""
    event = att["trial"]
    mine = event.get("pilot") or {}
    if mine.get("mode") not in ("full", "sampled") or not mine.get("cohort"):
        return
    try:
        with _record(run.state["project"]) as row:
            if row.get("key") != mine["cohort"] or not (entry := row["open"].pop(event["event_id"], None)):
                return  # another cohort has started since, or this one was settled already
            graded = _grade(event)
            if graded and not _disqualified(event) and entry["epoch"] == row["epoch"]:
                judge = trial._actual_model(event["reviewer"])
                if row["judge"] and row["judge"] != judge:
                    # A deployment behind the configured model changed. Other in-flight
                    # grades still belong to the previous generation.
                    row.update(streak=[], suspended=None, epoch=row["epoch"] + 1)
                    entry["epoch"] = row["epoch"]
                row["judge"] = judge
            if _disqualified(event):
                _revoke(row, REGRESSED)
            elif (why or not graded or event["outcome"] != "done" or event.get("takeover")
                  or event.get("handoff_reason") or att.get("outcome") != "done" or run.state.get("reviews")):
                _doubt(row, UNGRADED if not graded else "another model had to finish a job")
            elif (mine["verification"]["outcome"] == "passed" and entry["epoch"] == row["epoch"]
                  and not any(e == event["event_id"] for e, _ in row["streak"])):
                row["streak"].append([event["event_id"], run.id])
                row["suspended"] = None
                if graduated(row):
                    row["returned"] = None
            mine.update(state=state(row) if mine["mode"] == "sampled" or _disqualified(event) else mine["state"])
    except (OSError, ValueError, KeyError, TypeError):
        mine.update(state="suspended", why=BROKEN)


def withdraw(run, att, *, grade_due=False):
    """Withdraw acceptance, retaining the pending judgment if the job is still running."""
    event = att["trial"]
    mine = event.get("pilot") or {}
    if not mine.get("cohort"):
        return
    if mine["verification"]["outcome"] == "passed":
        mine["verification"].update(outcome="uncertain", why=MOVED)
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError), _record(run.state["project"]) as row:
        if row.get("key") == mine["cohort"]:
            row["open"].pop(event["event_id"], None)
            row["streak"] = [e for e in row["streak"] if e[0] != event["event_id"]]
            _doubt(row, MOVED)
            if grade_due:
                row["open"][event["event_id"]] = dict(run=run.id, epoch=row["epoch"])


def corrected(run):
    """A job that repaired another one is done. If it changed the file of a replacement accepted here, that result was wrong."""
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        before, rec = runs.Run(runs.home() / "runs" / run.state["repairs"]).state, footprint.usable(run)
        edited = rec.edited() if rec else run.files_touched()
        for att in before["attempts"]:
            event = att.get("trial") or {}
            mine = event.get("pilot") or {}
            if (before["project"] == run.state["project"] and mine.get("cohort") and event["outcome"] == "done"
                    and set(edited) & set(att["trial_targets"])):
                with _record(before["project"]) as row:
                    if row.get("key") == mine["cohort"]:
                        _revoke(row, CORRECTED)


# What the pages say

def unsampled(event):
    """Whether this attempt has no grade on purpose."""
    return ((event or {}).get("reviewer") or {}).get("status") == "unsampled"


def kind(event):
    """Which of the scorecard's four counts an attempt is in, or None: each is in one at most."""
    mine = event.get("pilot") or {}
    mode = mine.get("mode")
    verified = (event.get("outcome") == "done" and not event.get("takeover")
                and (mine.get("verification") or {}).get("outcome") == "passed")
    if mode == "unsampled":
        return "verified" if unsampled(event) and verified else None
    if mode not in ("full", "sampled"):
        return None
    if mine.get("state") == "returned":
        return "returned"
    if mode == "sampled":
        return "sampled" if verified and _grade(event) and not _disqualified(event) else None
    return "full"


def line(event):
    """One sentence for the job's timeline, or ""."""
    mine = event.get("pilot") or {}
    why = (mine.get("verification") or {}).get("why") or mine.get("why")
    if mine.get("mode") == "outside":
        return f"Graded as usual. The sampling pilot leaves it out, because {why}."
    if mine.get("mode") == "sampled":
        if mine.get("state") == "returned":
            return "This sample failed. Baton returned to full grading."
        return "Baton picked this verified replacement for a sample grade."
    if mine.get("mode") == "full":
        if why:
            return f"Graded in full, because {why}."
        return {"returned": "Returned to full grading after an earlier problem.",
                "suspended": "Graded in full, because sampling is suspended.",
                "sampling": "Graded in full, because another grade was still on its way."}.get(
                    mine.get("state"), f"Graded in full: {mine.get('evidence', 0)} of {NEEDED} passes in a row before this one.")
    return ""


def summary(cfg, events):
    """The pilot on a project's scorecard, or None when it is off and never did anything there. It only reads."""
    counts = dict.fromkeys(("verified", "sampled", "full", "returned"), 0)
    for event in events:
        if which := kind(event):
            counts[which] += 1
    if not on(cfg) and not any(counts.values()):
        return None
    out = dict(counts, on=on(cfg), state="collecting", evidence=0, jobs=0, needed=NEEDED, jobs_needed=JOBS, one_in=ONE_IN, why="")
    with contextlib.suppress(OSError, KeyError, TypeError, ValueError):
        from . import qwen_lessons  # which reads this module

        row = _read()[str(cfg["project"])]
        if (out["on"] and not _reset(cfg["project"]).exists() and row["policy"] == policy(cfg, cfg["project"])
                and row.get("lessons", []) == _listed(qwen_lessons.standing(cfg).get("bulk", ()))):
            out.update(state=state(row), evidence=len(row["streak"]), jobs=len({job for _, job in row["streak"]}),
                       why=row["suspended"] or row["returned"] or "")
    return out
