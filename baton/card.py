"""One job's card in `baton app`: what is known about it, and nothing else.

The title, the summary and the tasks are the worker's words. The files, line counts, tests, times and model are what
baton saw. What isn't known, as with a job from before baton kept it, is left out rather than guessed.
"""
import json
import os
import re

from . import engine, posttests, progress, reviewed, testruns
from .workers import answer_text

FILES = 500  # listed on a card; the totals count them all
STATE = {"running": "working", "done": "done", "needs_decision": "waiting", "not_finished": "unfinished", "checks_failed": "unfinished"}  # the rest: stopped
TESTED_FINISH = ("running", "stopped", "interrupted")


def assessment(run, status, pattern, stamp=None):
    original = testruns.result(run, pattern)
    tests, left, choices, history, failed = posttests.view(run, original, pattern, stamp)
    state = STATE.get(status, "stopped")
    if state == "done" and tests["state"] == "failed":
        state = "check" if not failed and engine.to_check(run, tests) else "unfinished"
    return state, tests, left, choices, history, failed


def of(run, status, cfg, stamp=None):
    s = run.state
    last = s["attempts"][-1] if s["attempts"] else {}
    state, tests, left, choices, history, failed = assessment(run, status, cfg["test_command_pattern"], stamp)
    if tests["state"] == "passed" and any(t.get("outside") and not t["failed"] for t in run.tests()):
        tests["by_baton"] = True  # Codex's sandbox blocks some, so baton ran those itself
    tasks = s.get("tasks") or {}
    known = files(run)
    return {"id": run.id, "state": state, "title": bare(tasks.get("title", "")) or ("Plan: " + " ".join(s["task"].split())[:80] if s.get("plan_only") else ""), "task": s["task"][:300], "summary": "A later test failed." if failed and status == "done" else bare(summary(s, last, status, state)),
            "tasks": listed(tasks.get("list", []), state, status), "doing": last.get("now", "") if state == "working" and not last.get("ended") else "",
            "provider": (last.get("tool") or "").capitalize(),
            "worker_choices": progress.worker_choices(s),
            "trial_result": progress.job_result(s, status), "journey": progress.journey(s, status),
            "files": known["files"][:FILES], "totals": known["totals"], "changes": known["changes"],
            "tests": tests, "test_choices": choices if s["status"] not in ("running", "needs_decision") else [],
            "test_history": history, "later_failed": failed,
            "finish_revision": posttests.finish_revision(run) if s["status"] in TESTED_FINISH else None,
            "finish_reported": any(r.get("finish") and not r.get("reason") for r in history),
            "for_you": for_you(run, left), "for_you_tests": left, "decided": decided(run), "reason": reason(s, status) if state == "stopped" else "",
            "question": question(s) if status == "needs_decision" else "",
            "review": reviewed.shown(reviewed.latest(s), status == "running")}


def bare(text):
    """Without the marks around code and bold words, since a card shows plain text."""
    return re.sub(r"`([^`]+)`|\*\*([^*]+)\*\*", lambda m: m.group(1) or m.group(2), text)


def summary(s, last, status, state):
    """The worker's sentence about how it ended, unless baton knows better."""
    if state in ("working", "stopped", "waiting"):
        return ""
    if s.get("missing"):
        return f"It can't finish without this, which isn't here: {'; '.join(s['missing'])}. Baton didn't try again."
    if last.get("outcome") == "done" and state == "unfinished":  # it said it was finished
        return s.get("message") or "The worker said it finished, but a test still failed when baton last saw it run."
    if last.get("summary"):
        return last["summary"]
    return last.get("detail", "") if status == "not_finished" else ""


def listed(tasks, state, status):
    """The tasks in the card's order, each with its small line. A job that ended has failed ones first, then open, then done."""
    out = []
    for t in tasks:
        note = t.get("why", "")
        if t["is"] == "open" and state != "working":
            note = "Not marked as done" if state in ("done", "check") else "Not started"
        out.append({"text": bare(t["text"]), "is": t["is"], "note": bare(note)})
    opened = [t for t in out if t["is"] == "open"]
    if opened and state == "working":
        opened[0]["is"] = "now"  # the worker goes down its list, and only ticks what ended
    elif opened and state in ("waiting", "stopped"):
        opened[0]["note"] = "Not finished"  # it was at this one, or about to be
    order = {"failed": 0, "open": 1, "done": 2}
    return out if state == "working" else sorted(out, key=lambda t: order[t["is"]])


def for_you(run, left=None):
    """Everything the person has to do: what the workers named, and the tests that couldn't run here."""
    named = [x for a in run.state["attempts"] for x in a.get("run_yourself", [])]
    if left is None:
        left = run.not_run()
    return list(dict.fromkeys(named)) + ([("Run this test yourself: " if len(left) == 1 else "Run these tests yourself: ") + " ; ".join(left)] if left else [])


def decided(run):
    """What its workers chose for you, in their words."""
    return list(dict.fromkeys(bare(x) for a in run.state["attempts"] for x in a.get("decided", [])))


# How a migration gets into a project's files and into a command, for a worker that wrote one and didn't say so.
MIGRATIONS = re.compile(r"(?:^|/)(?:migrations?|migrate)/(?!.*(?:^|/)__init__\.py$).+\.(?:sql|py|rb|js|ts|php|go|java|kt|cs|exs?|xml|ya?ml)$", re.I)
RUNS_ONE = re.compile(r"\bmigrat\w*|\bdb (?:push|upgrade)\b|\balembic\b|\bdb:(?:push|schema)", re.I)


def migrations(run):
    """[{'file', 'command'}]: the migrations a job wrote and nobody has run. The worker's word, and if it gave none, a new file
    where migrations live, with the command if it named one for you."""
    atts, out = run.state["attempts"], {}
    for a in atts:
        for m in a.get("migrations", []):
            out[m["file"]] = {"file": m["file"], "command": m["command"] or out.get(m["file"], {}).get("command", "")}
    if out or any("migrations" in a for a in atts[-1:]) or run.state.get("plan_only"):
        return list(out.values())
    new = [f["path"] for f in files(run)["files"] if f.get("how") == "new" and MIGRATIONS.search(f["path"])]
    named = [x for a in atts for x in a.get("run_yourself", []) if RUNS_ONE.search(x)]
    return [{"file": name, "command": named[0] if named else ""} for name in new] or [{"file": "", "command": x} for x in dict.fromkeys(named)]


def question(s):
    return plain_question(engine.last_message(s) or s.get("decision") or "")


def plain_question(text):
    return re.sub(r"\s*NEEDS_DECISION:\s*", "\n\n", text).strip()


def reason(s, status):
    if status == "interrupted" and s["status"] == "running":
        return "Baton ended before the job did (a crash, or the computer shut down). What it did so far is saved."
    return re.sub(r"\s*`baton continue[^`]*`[^.]*\.", "", s.get("message") or "").strip()  # here that's a button


def files(run):
    """{'files', 'totals', 'changes'} from the last count, or just the names for a job from before baton counted."""
    try:
        with open(run.dir / "changes.json") as f:
            found = json.load(f)["files"]
    except (OSError, ValueError, KeyError, TypeError):
        if (run.dir / "start" / "base.json").exists():  # it counts, but nothing was changed yet
            return {"files": [], "totals": {"files": 0}, "changes": False}
        names = [f for f in run.files_touched() if not f.startswith("..") and not os.path.isabs(f)]
        return {"files": [{"path": f} for f in names], "totals": {"files": len(names)}, "changes": False}
    counted = [f for f in found if "added" in f]
    totals = {"files": len(found), "unknown": len(found) - len(counted), "shared": sum(bool(f.get("shared")) for f in found)}
    if counted:
        totals.update(added=sum(f["added"] for f in counted), removed=sum(f["removed"] for f in counted))
    return {"files": found, "totals": totals, "changes": bool(found)}


def changed_lines(run):
    """{path: its diff}, for the job's page."""
    try:
        with open(run.dir / "changes.diff.json") as f:
            found = json.load(f)
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def full(run):
    """What goes under "Full report" besides baton's own report and proof."""
    atts = run.state["attempts"]
    return {"id": run.id, "log": str(run.dir), "blocked": list(dict.fromkeys(b for a in atts for b in a["blocked"])),
            "answers": [{"by": f"{a['model']} {a['effort']}", "text": answer_text(a["messages"][-1])} for a in atts if a["messages"]],
            "failing_before": list(dict.fromkeys(x for a in atts for x in a.get("already_failing", []))),
            "review": reviewed.lists(run.state)}

