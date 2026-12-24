"""Run folders. Each run gets its own folder outside the project (~/.baton/runs/<id>/):

  state.json     everything baton knows, rewritten as events arrive
  handoff.md     the same, as a note a backup model can read (written by baton, never by the worker)
  note.md        the worker's own short note: goal, done, decisions, next step, tests to run
  events.jsonl   every raw event from every attempt
  attempt-N.prompt.txt  exactly what each attempt was told
  attempt-N.stderr
"""
import json
import os
import re
import secrets
import shlex
import stat
import time
from datetime import datetime
from pathlib import Path

REQUIRED = ("id", "project", "task", "route", "status", "attempts", "updated")
SHELL_WRAP = re.compile(r"""^\s*(?:/\S*/)?(?:ba|z)?sh\s+-l?c\s+(['"])(.*)\1\s*$""", re.S)


def new_id():
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def home():
    return Path(os.environ.get("BATON_HOME") or Path.home() / ".baton")


def make_private():
    """~/.baton holds your tasks, prompts and the workers' output: folders 700, files 600, old ones too."""
    root = home()
    if not root.exists():
        return
    for folder, _, files in os.walk(root):
        _chmod(folder, 0o700)
        for name in files:
            _chmod(os.path.join(folder, name), 0o600)


def _chmod(path, mode):
    try:
        if stat.S_IMODE(os.lstat(path).st_mode) != mode and not os.path.islink(path):
            os.chmod(path, mode)
    except OSError:
        pass  # gone already, or not ours: nothing to protect


def plain(command):
    """Codex wraps commands as `/bin/zsh -lc '...'`; show the command a person would type."""
    try:
        words = shlex.split(command)
        if len(words) == 3 and re.fullmatch(r"(/\S*/)?(ba|z)?sh", words[0]) and re.fullmatch(r"-l?c", words[1]):
            return words[2].strip()
    except ValueError:
        pass  # quotes that don't close: fall back to taking off the outer ones
    m = SHELL_WRAP.match(command)
    return (m.group(2) if m else command).strip()


def now():
    return datetime.now().isoformat(timespec="seconds")


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


class Run:
    def __init__(self, folder):
        self.dir = Path(folder)
        self.state = json.loads((self.dir / "state.json").read_text())
        if not isinstance(self.state, dict) or any(k not in self.state for k in REQUIRED):
            raise ValueError(f"{self.dir} doesn't hold a baton run")

    @classmethod
    def create(cls, project, task, route, reason, plan_text=""):
        run_id = os.environ.get("BATON_RUN_ID") or new_id()  # set when started with --background
        folder = home() / "runs" / run_id
        folder.mkdir(parents=True)
        state = {
            "id": run_id, "project": str(project), "task": task, "route": route, "reason": reason,
            "plan_text": plan_text, "status": "running", "pid": os.getpid(),
            "started": now(), "updated": now(), "created": time.time(),
            "current": "first",          # which plan of the route is working: first, backup or escalate
            "sessions": {},              # plan -> session/thread id, for resuming
            "out": [],                   # tools whose plan ran out during this run
            "failed_checks": {},         # plan -> failed attempts in a row
            "attempts": [], "limits": [], "warnings": [],
            "decision": None, "message": "",
        }
        (folder / "state.json").write_text(json.dumps(state, indent=1))
        return cls(folder)

    @property
    def id(self):
        return self.state["id"]

    @property
    def note_path(self):
        return self.dir / "note.md"

    def log_event(self, attempt, line):
        with open(self.dir / "events.jsonl", "a") as f:
            f.write(json.dumps({"attempt": attempt, "event": line.rstrip("\n")}) + "\n")

    def write_state(self):
        """state.json only, leaving `updated` alone: for marks like dismissing, which aren't work on the run."""
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.dir / "state.json")

    def save(self):
        self.state["updated"] = now()
        self.write_state()
        (self.dir / "handoff.md").write_text(self.handoff())
        if self.note_path.exists():
            _chmod(self.note_path, 0o600)  # the worker writes it with its own umask

    # Things gathered from every attempt's own events.
    def files_touched(self):
        seen = []
        for a in self.state["attempts"]:
            seen += [f for f in a["files"] if f not in seen]
        return seen

    def tests(self):
        return [t for a in self.state["attempts"] for t in a["tests"]]

    def not_run(self):
        """Tests a worker couldn't run, until a later attempt runs the same command and it passes."""
        left = []
        for a in self.state["attempts"]:
            passed = {plain(t["command"]) for t in a["tests"] if not t.get("blocked") and not t["failed"]}
            left = [c for c in left if c not in passed]
            left += [c for c in a.get("not_run", []) if c not in left and c not in passed]
        return left

    def handoff(self):
        s = self.state
        sessions = ", ".join(f"{k}: {v}" for k, v in s["sessions"].items()) or "none yet"
        lines = [f"# Handoff for baton run {s['id']}", "",
                 f"Task: {s['task']}", f"Route: {s['route']} ({s['reason']})",
                 f"Status: {s['status']}", f"Sessions: {sessions}", "",
                 "## Files touched (from the workers' own events)"]
        lines += [f"- {f}" for f in self.files_touched()] or ["- none yet"]
        lines += ["", "## Test runs, oldest first"]
        lines += [f"- `{t['command']}` → {'NOT RUN (the sandbox stopped it)' if t.get('blocked') else 'FAILED' if t['failed'] else 'passed'}"
                  f"{' (before any edit)' if t['before_edits'] else ''}" for t in self.tests()[-12:]] or ["- none yet"]
        if self.not_run():
            lines += ["", "## Tests not run yet (the sandbox stopped them; run them if you can)"]
            lines += [f"- `{c}`" for c in self.not_run()]
        actions = [a for att in self.state["attempts"] for a in att.get("actions", [])]
        lines += ["", "## What the workers did last (from their events, newest last)"]
        for a in actions[-12:]:
            what = f"edited {a['edit']}" if "edit" in a else f"ran `{a['ran'].splitlines()[0][:110]}` → {'failed' if a['failed'] else 'ok'}"
            lines.append(f"- {clock(a['t'])} {what}")
        if not actions:
            lines.append("- nothing yet")
        answers = self.state.get("answers", [])
        if answers:
            lines += ["", "## What the user decided (follow this)"]
            for a in answers:
                lines += ["The worker said:", a["asked"], "", f"The user answered: {a['answer']}", ""]
        lines += ["", "## Last messages from the workers"]
        messages = [m for a in self.state["attempts"] for m in a["messages"]][-3:]
        lines += [f"> {m[:600]}".replace("\n", "\n> ") for m in messages] or ["(none yet)"]
        if self.note_path.exists():
            written = self.note_path.stat().st_mtime
            lines += ["", f"## The worker's own note (last written {clock(written)})", self.note_path.read_text().strip()]
            later = list(dict.fromkeys(a["edit"] for a in actions if "edit" in a and a["t"] > written))
            if later:
                lines += ["", "NOTE IS BEHIND: these files were edited after the note was last written, so the note",
                          "doesn't describe those changes: " + ", ".join(later)]
        else:
            lines += ["", "## The worker's own note", "(the worker hadn't written one; rely on the sections above)"]
        lines.append("")
        return "\n".join(lines)


def clock(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def all_runs():
    folder = home() / "runs"
    if not folder.exists():
        return []
    found = []
    for d in folder.iterdir():
        try:
            found.append(Run(d))
        except (OSError, ValueError):  # a damaged or foreign folder: not a run baton can use
            pass
    return sorted(found, key=lambda r: r.state.get("created", 0))


def active_in(project):
    return [r for r in all_runs() if r.state["project"] == str(project)
            and r.state["status"] == "running" and pid_alive(r.state.get("pid"))]


def log_check(entry):
    """Every usage check baton made (a tiny call to refresh Claude's numbers), so `baton usage` can count them."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "checks.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")


def checks():
    try:
        rows = (home() / "checks.jsonl").read_text().splitlines()
    except OSError:
        return []
    found = []
    for row in rows:
        try:
            entry = json.loads(row)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("at"), (int, float)):
            found.append(entry)
    return found


def log_limit(entry):
    """Every limit message ever seen, in one file, so the wording in limits.json is easy to check."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "limits.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")
