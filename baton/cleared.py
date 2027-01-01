"""Turning a deleted chat and its runs into numbers only, so the totals stay and the text doesn't.

What's kept is a fixed list, field by field, and never "everything except": something new in a run or a chat is gone
once it's cleared unless it's added here. The keys every reader expects stay, empty. What `baton stats` and
`baton usage` work out from a run's logs is worked out and saved before the logs go. Saving the reduced state.json or
chat file is the one step that counts; everything after it is removing, so doing it all again after a crash is safe.

When a chat is cleared is for the caller to decide. Its runs go first (clear_run), then the chat (clear_chat).
"""
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import config, finding, overview, qwen_log, reviewed, runs

STATUSES = ("done", "needs_decision", "stopped", "interrupted", "error", "not_finished", "checks_failed", "out_of_plans",
            "limit_stopped", "missing")
TOOLS = ("claude", "codex", "grok", "ollama")
PLANS = ("first", "backup", "third", "escalate")
OUTCOMES = STATUSES + ("limit", "cant_see", "too_many_requests", "refused_command")
REVIEWS = ("fixing", "done", "skipped", "cut off")
SKIPS = ("plan", *reviewed.SKIPPED)
NAME = re.compile(r"[\w.:\[\]-]{1,60}(?: [\w.:\[\]-]{1,20})?")  # a model or an effort, never a sentence
STAMP = re.compile(r"[\d:T.+-]{10,32}")
TOKENS = ("input", "cached", "output")


def clear_run(folder, keep_plan=False):
    """Reduce a run folder to state.json with numbers only. keep_plan leaves plan.md, for a newer chat that still uses
    it; calling again without it removes that too. A run that is still going is refused."""
    run = runs.Run(folder)
    s = run.state
    if not s.get("cleared"):
        if s["status"] == "running" and runs.at_work(s):
            raise ValueError(f"run {run.id} is still running")
        runs.save_private(run.dir / "state.json", _run_numbers(run))
    qwen_log.refresh(s["project"])  # retry even when a crash left only the numbers
    for entry in run.dir.iterdir():
        if entry.name != "state.json" and not (keep_plan and entry.name == "plan.md"):
            _remove(entry)
    for kind in ("log", "pid", "who", "exit"):  # what a background job printed, and which process it was
        _remove(runs.home() / "jobs" / f"{run.dir.name}.{kind}")
    _forget_elsewhere(run.dir.name)


def clear_chat(path):
    """Reduce a chat's file to numbers only, and remove its pictures. Returns what is saved now."""
    path = Path(path)
    chat = json.loads(path.read_text())
    if not chat.get("cleared"):
        qwen_log.before_clear_chat(chat)
        chat = chat_numbers(chat)
        runs.save_private(path, chat)
    qwen_log.refresh(chat["project"])
    _remove(path.with_suffix(""))  # the folder with its pictures
    _remove(path.with_name(path.name + ".tmp"))
    _forget_elsewhere(f"chat {chat['id']}")
    return chat


def chat_numbers(chat):
    """What is left of a chat: what `baton stats` and `baton usage` count, with the keys the app expects, empty."""
    out = {"id": chat["id"], "project": chat["project"], "title": runs.GONE, "created": _number(chat.get("created"), 0),
           "updated": _number(chat.get("updated"), 0), "count": _number(chat.get("count"), 0), "messages": [], "sessions": {},
           "reported": {}, "busy": None, "first_back": 0, "keep": False, "cleared": time.time(),
           "replies": [_reply(r) for r in chat.get("replies", [])]}
    if calls := reviewed.trial_calls(chat):
        out["trial_calls"] = calls
    if chat.get("deleted"):
        out["deleted"] = {"at": _number(chat["deleted"].get("at"), 0)}
    if chat.get("from"):  # "Start a new chat" was used; the id of the chat it came from
        out["from"] = _name(chat["from"]) or "chat"
    return out


def _run_numbers(run):
    s = run.state
    status = overview.status_of(run)
    ran = [t for t in run.tests() if not t.get("blocked")]
    out = {
        "id": s["id"], "project": s["project"], "route": s["route"], "status": status if status in STATUSES else "error",
        "created": _number(s.get("created"), 0), "started": _stamp(s.get("started")), "updated": _stamp(s["updated"]),
        "counted": _number(s.get("counted")), "cleared": time.time(),
        "current": s.get("current") if s.get("current") in PLANS else "first",
        "attempts": [_attempt(a) for a in s["attempts"]],
        "limits": [{"tool": x.get("tool") if x.get("tool") in TOOLS else None} for x in s.get("limits", [])],
        "saved": {"looked": finding.before_first_edit(run), "area": bool(s.get("areas")),
                  "tests_failed": bool(ran[-1]["failed"]) if ran else None, "not_run": len(run.not_run())},
        # The rest is what readers expect to find. Nothing of the run is in it.
        "task": runs.GONE, "reason": "", "plan_text": "", "message": "", "decision": None, "sessions": {}, "out": [],
        "failed_checks": {}, "warnings": [], "areas": [],
    }
    if reviewed.all_of(s):
        out["reviews"] = [_review(r) for r in reviewed.all_of(s)]
    if calls := reviewed.trial_calls(s):
        out["trial_calls"] = calls
    if (s.get("balance") or {}).get("shifted"):
        out["balance"] = {"shifted": True, "off": "not kept", "line": ""}
    if s.get("dismissed"):
        out["dismissed"] = _stamp(s["dismissed"])
    if s.get("binned"):
        out["binned"] = True
    return out


def _attempt(a):
    out = {
        "n": _number(a.get("n"), 0), "plan": a.get("plan") if a.get("plan") in PLANS else "first",
        "tool": a.get("tool") if a.get("tool") in TOOLS else "claude",
        "model": _name(a.get("model")) or "?", "effort": _name(a.get("effort")) or "?", "model_id": _name(a.get("model_id")),
        "started": _stamp(a.get("started")), "ended": _stamp(a.get("ended")) or None,
        "outcome": a.get("outcome") if a.get("outcome") in OUTCOMES else None,
        "tokens": {k: _number((a.get("tokens") or {}).get(k), 0) for k in TOKENS},
        "extra": _extra(a.get("extra")), "counted": bool(a.get("counted")),
        "session": None, "detail": "", "files": [], "tests": [], "messages": [], "said_at": [], "errors": [], "blocked": [],
        "actions": [], "not_run": [],
    }
    if out["tool"] == "ollama":
        out["model"], out["model_id"] = "?", None
        out["effort"] = "default" if a.get("effort") == "default" else "?"
        for key in ("model", "model_id"):
            value = a.get(key)
            if isinstance(value, str) and len(value) <= 128 and config.OLLAMA_MODEL.fullmatch(value):
                out[key] = value
    if _number(a.get("finished")) is not None:
        out["finished"] = a["finished"]
    if a.get("fixes"):  # the turn after a review, which the stats name
        out["fixes"] = True
    seen = _plan_usage(a.get("plan_usage"))
    if seen:
        out["plan_usage"] = seen
    return out


def _review(r):
    """A review with its findings and the files it didn't see as numbers. Their text, file names and reasons go."""
    skip = r.get("skip")
    return {
        "state": r.get("state") if r.get("state") in REVIEWS else "cut off",  # one saved as running has nobody working on it
        "skip": skip if skip in SKIPS else "error" if skip else None,
        "tool": r.get("tool") if r.get("tool") in TOOLS else None, "model": _name(r.get("model")) or "?",
        "effort": _name(r.get("effort")) or "?", "model_id": _name(r.get("model_id")),
        "started": _stamp(r.get("started")), "ended": _stamp(r.get("ended")) or None,
        "tokens": {k: _number((r.get("tokens") or {}).get(k), 0) for k in TOKENS}, "extra": _extra(r.get("extra")),
        "counted": bool(r.get("counted")), "numbers": {k: _number(n, 0) for k, n in reviewed.counts(r).items()},
    }


def _plan_usage(seen):
    """Claude Code's usage report: when, and for each window how much was used and when it resets."""
    try:
        windows = {}
        for name in ("five_hour", "seven_day"):
            w = seen["info"]["unifiedWindows"].get(name) or {}
            if _number(w.get("utilization")) is not None and _number(w.get("resetsAt")) is not None:
                windows[name] = {"utilization": w["utilization"], "resetsAt": w["resetsAt"]}
        return {"at": seen["at"], "info": {"unifiedWindows": windows}} if _number(seen["at"]) is not None else None
    except (KeyError, TypeError, AttributeError):
        return None


def _reply(r):
    return {"at": _number(r.get("at"), 0), "model": _name(r.get("model")), "showing": bool(r.get("showing")), "used": bool(r.get("used")),
            **({"counted": False} if r.get("counted") is False else {}),
            "extra": _extra(r.get("extra")), **{k: _number(r.get(k)) for k in ("size", "minutes", *TOKENS)}}


def _extra(extra):
    return {kind: {k: _number((extra[kind] or {}).get(k), 0) for k in TOKENS}
            for kind in ("compaction", "helpers") if kind in (extra or {})}


def _forget_elsewhere(name):
    """Text about this run or chat outside its own files: the dashboard page, which `baton dashboard` makes again, and
    the wording of the limit messages."""
    _remove(runs.home() / "dashboard.html")
    path = runs.home() / "limits.jsonl"
    with runs.limits_lock():  # so a limit logged meanwhile isn't lost
        try:
            rows = path.read_text().splitlines()
        except OSError:
            return
        kept, changed = [], False
        for row in rows:
            try:
                entry = json.loads(row)
                if entry["run"] == name and ("raw" in entry or entry.get("resets") is not None):
                    entry.pop("raw", None)
                    entry["resets"] = None
                    row, changed = json.dumps(entry), True
            except (ValueError, KeyError, TypeError, AttributeError):
                pass  # not a row baton reads
            kept.append(row)
        if changed:
            fresh = path.with_name(path.name + ".tmp")
            with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write("".join(row + "\n" for row in kept))
            os.replace(fresh, path)


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _number(x, other=None):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else other


def _name(x):
    return x if isinstance(x, str) and NAME.fullmatch(x) else None


def _stamp(x):
    return x if isinstance(x, str) and STAMP.fullmatch(x) else ""
