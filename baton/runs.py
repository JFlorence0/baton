"""Run folders. Each run gets its own folder outside the project (~/.baton/runs/<id>/):

  state.json     everything baton knows, rewritten as events arrive
  handoff.md     the same, as a note a backup model can read (written by baton, never by the worker)
  pictures/      the pictures that came with the task or an answer, if any
  note.md        the worker's own short note: goal, done, decisions, next step, tests to run
  plan.md        the whole plan, for a job that only planned
  tasks.md       the worker's title and task list for you; what it said last is in state.json too
  start/, changes.json, changes.diff.json  how the project was when the job started, and what the job changed since (changes.py)
  events.jsonl   every raw event from every attempt
  attempt-N.prompt.txt  exactly what each attempt was told
  attempt-N.stderr

A run of a deleted chat has `binned` in state.json while it can still be restored. After that it is `cleared`: only
state.json is left, with numbers (cleared.py).
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import pictures, tools

COUNTED = 2  # 2: compaction, helper agents and sorter calls too. Runs without it were made before that
REQUIRED = ("id", "project", "task", "route", "status", "attempts", "updated")
TASK = re.compile(r"^\s*(?:[-*]|\d+[.)])?\s*\[(.)\]\s*(.*\S)\s*$")
TASKS_MOST, TASKS_BYTES = 12, 20000  # it's asked for 7 at most
SHELL_WRAP = re.compile(r"""^\s*(?:/\S*/)?(?:ba|z)?sh\s+-l?c\s+(['"])(.*)\1\s*$""", re.S)


GONE = "(deleted chat)"  # what stands where a deleted chat's text was
OUTSIDE = " (run by baton, outside Codex's sandbox)"  # after a test that Codex's sandbox stopped


def gone(state):
    """Whether a run belongs to a deleted chat: it still counts, but it isn't listed and its text isn't shown."""
    return bool(state.get("binned") or state.get("cleared"))


def task_of(state):
    return GONE if gone(state) else state["task"]


def new_id():
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


_next = None


def this_id():
    """The id of the run this baton is about to make. Known before there is one, so the sorter's calls can be noted with it."""
    global _next
    _next = os.environ.get("BATON_RUN_ID") or _next or new_id()  # set when started with --background
    return _next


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


def save_private(path, data):
    """JSON that only you can read, swapped in whole, so a crash never leaves half a file."""
    fresh = path.with_name(path.name + ".tmp")
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(fresh, path)


def now():
    return datetime.now().isoformat(timespec="seconds")


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def at_work(state):
    """Whether the baton that saved this is still going. Its start time has to match too, once it's noted, so
    another program that was given the same number later isn't taken for it."""
    pid, started = state.get("pid"), state.get("pid_started")
    return pid_alive(pid) and (not started or started_at(pid) == started)


class Run:
    def __init__(self, folder):
        self.dir = Path(folder)
        self.state = json.loads((self.dir / "state.json").read_text())
        if not isinstance(self.state, dict) or any(k not in self.state for k in REQUIRED):
            raise ValueError(f"{self.dir} doesn't hold a baton run")
        self._hidden = gone(self.state)

    @contextlib.contextmanager
    def claim(self):
        """Exclude a concurrent continuation, including a reader of an older pause."""
        with (self.dir / "writer.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            saved = Run(self.dir).state
            if gone(saved) or any(saved.get(k) != self.state.get(k) for k in ("writer_epoch", "status", "updated")):
                yield False
                return
            self.state["writer_epoch"] = secrets.token_hex(12)
            yield True

    @classmethod
    def create(cls, project, task, route, reason, plan_text="", *, timing=None):
        global _next
        run_id, _next = this_id(), None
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
            "counted": COUNTED,          # what its token numbers cover; see counting.py
        }
        if timing is not None:
            state["timing"] = timing
        (folder / "state.json").write_text(json.dumps(state, indent=1))
        return cls(folder)

    @property
    def id(self):
        return self.state["id"]

    @property
    def note_path(self):
        return self.dir / "note.md"

    @property
    def plan_path(self):
        """The plan a job that only plans ended with."""
        return self.dir / "plan.md"

    @property
    def tasks_path(self):
        return self.dir / "tasks.md"

    def read_tasks(self):
        """Take over the worker's task list when its file changed. A file that's gone or unreadable changes nothing, so a
        list, once written, stays with the run."""
        try:
            found = os.lstat(self.tasks_path)
            mark = [found.st_mtime_ns, found.st_size]
            if mark == getattr(self, "_tasks_read", None) or not stat.S_ISREG(found.st_mode):
                return
            with open(self.tasks_path, errors="replace") as f:
                got = tasks_in(f.read(TASKS_BYTES))
            self._tasks_read = mark
        except OSError:
            return
        old = self.state.get("tasks") or {}
        if got["list"]:
            self.state["tasks"] = dict(got, title=got["title"] or old.get("title", ""))

    def keep_tasks(self):
        """Before a worker starts: if the file is gone but the list is known, put it back."""
        if self.state.get("tasks") and not self.tasks_path.exists():
            self.tasks_path.write_text(tasks_text(self.state["tasks"]) + "\n")

    def add_pictures(self, loaded):
        """Copy pictures (from pictures.load) into the run's folder, where every model that works on it finds them."""
        have = self.state.setdefault("pictures", [])
        for name, data in loaded:
            if not self.picture(name).exists():
                pictures.private_folder(self.dir / "pictures")
                pictures.save(self.picture(name), data)
            if name not in have:
                have.append(name)

    def picture(self, name):
        return self.dir / "pictures" / name

    # Grok's sandbox lets it write only in the project and the temp folders, so its note lives in a private
    # temp folder while it works. Baton copies it here as it changes, so a crash never loses it.
    def note_for(self, tool):
        """Where this tool should write the handoff note."""
        if tool != "grok":
            return self.note_path
        if not self.state.get("grok_note_dir"):
            self.state["grok_note_dir"] = f"/tmp/baton-note-{secrets.token_hex(8)}"  # made when Grok starts
        return Path(self.state["grok_note_dir"], "note.md")

    def tasks_for(self, tool):
        """Where this tool should write its task list: next to the note."""
        return self.note_for(tool).with_name("tasks.md")

    def lend_note(self):
        """Before Grok starts: the same folder every time, because a resumed session remembers its path."""
        folder = self.note_for("grok").parent
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            found = os.lstat(folder)
            if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
                raise tools.ToolMissing(f"{folder} isn't baton's own folder any more, so Grok can't write its note there")
        for ours in (self.note_path, self.tasks_path):
            if ours.exists():
                shutil.copy2(ours, folder / ours.name)

    def collect_note(self, done=False):
        """Copy Grok's note and task list back if they're newer; with done, remove the temp folder."""
        folder = self.note_for("grok").parent
        for ours in (self.note_path, self.tasks_path):
            theirs = folder / ours.name
            try:
                found = os.lstat(theirs)
                if stat.S_ISREG(found.st_mode) and (not ours.exists() or found.st_mtime > ours.stat().st_mtime):
                    shutil.copy2(theirs, ours)
            except OSError:
                pass  # not written yet
        if done:
            shutil.rmtree(folder, ignore_errors=True)

    def log_event(self, attempt, line):
        with open(self.dir / "events.jsonl", "a") as f:
            f.write(json.dumps({"attempt": attempt, "t": round(time.time(), 2), "event": line.rstrip("\n")}) + "\n")

    def write_state(self):
        """state.json only, leaving `updated` alone: for marks like dismissing, which aren't work on the run."""
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.dir / "state.json")
        if gone(self.state) != self._hidden:
            from . import qwen_log
            self._hidden = gone(self.state)
            qwen_log.refresh(self.state["project"])

    def save(self):
        self.read_tasks()
        self.state["updated"] = now()
        self.write_state()
        (self.dir / "handoff.md").write_text(self.handoff())
        for theirs in (self.note_path, self.tasks_path):
            if theirs.exists():
                _chmod(theirs, 0o600)  # the worker writes it with its own umask

    # Things gathered from every attempt's own events.
    def files_touched(self):
        seen = []
        for a in self.state["attempts"]:
            seen += [f for f in a["files"] if f not in seen]
        return seen

    def tests(self):
        return [t for a in self.state["attempts"] for t in a["tests"]]

    def test_pattern(self):
        """Use the shipped pattern if the saved job's project settings are no longer usable."""
        from . import config
        try:
            cfg = config.load(self.state["project"])
        except (KeyError, config.ConfigError):
            cfg = config.load(config.BATON_DIR / "baton")
        return cfg["test_command_pattern"]

    def not_run(self, pattern=None):
        """Tests a worker couldn't run, until a later attempt runs the same command and it passes, or baton runs it itself."""
        from . import testruns
        left = []
        for a in self.state["attempts"]:
            passed = {plain(t["command"]) for t in a["tests"] if not t.get("blocked") and (not t["failed"] or t.get("outside"))}
            left = [c for c in left if c not in passed]
            left += [c for c in a.get("not_run", []) if c not in left and c not in passed]
        # Older attempts included blocked inspections. Filter on read without rewriting history.
        if not left:
            return []
        return testruns.suggestions(left, pattern if pattern is not None else self.test_pattern())

    def handoff(self):
        s = self.state
        sessions = ", ".join(f"{k}: {v}" for k, v in s["sessions"].items()) or "none yet"
        lines = [f"# Handoff for baton run {s['id']}", "",
                 f"Task: {s['task']}", f"Route: {s['route']} ({s['reason']})",
                 f"Status: {s['status']}", f"Sessions: {sessions}", ""]
        if s.get("pictures"):
            lines += ["## Pictures that came with the task", *(f"- {self.picture(name)}" for name in s["pictures"]), ""]
        lines += ["## Files touched (from the workers' own events)"]
        lines += [f"- {f}" for f in self.files_touched()] or ["- none yet"]
        lines += ["", "## Test runs, oldest first"]
        lines += [f"- `{t['command']}` → {'NOT RUN (the sandbox stopped it)' if t.get('blocked') else 'FAILED' if t['failed'] else 'passed'}"
                  f"{' (before any edit)' if t['before_edits'] else ''}{OUTSIDE if t.get('outside') else ''}" for t in self.tests()[-12:]] or ["- none yet"]
        failing = [t for t in (self.state["attempts"][-1]["tests"] if self.state["attempts"] else []) if t.get("outside") and t["failed"]]
        for t in failing[:3]:
            lines += ["", f"What `{t['command']}` said when baton ran it:", *(f"> {row}" for row in t["output_tail"][-1500:].splitlines())]
        for att in s["attempts"]:
            for command in att.get("interrupted_checks", []):
                lines.append(f"- `{command}` was interrupted before reporting a result.")
        left = self.not_run()
        if left:
            lines += ["", "## Tests not run yet (the sandbox stopped them; run them if you can)"]
            lines += [f"- `{c}`" for c in left]
        actions = [a for att in self.state["attempts"] for a in att.get("actions", [])]
        lines += ["", "## What the workers did last (from their events, newest last)"]
        for a in actions[-12:]:
            what = f"edited {a['edit']}" if "edit" in a else f"ran `{a['ran'].splitlines()[0][:110]}` → {'failed' if a['failed'] else 'ok'}"
            lines.append(f"- {clock(a['t'])} {what}")
        if not actions:
            lines.append("- nothing yet")
        from . import reviewed  # here, because reviewed imports this module
        still = reviewed.open_findings(reviewed.latest(s))
        if still:
            lines += ["", "## Findings of the independent review still open (check them; they can be wrong)"]
            lines += [f"- {f['file']}:{f['line']}: {f['problem']} How it fails: {f['fails']}" for f in still]
        for event in (a["trial"] for a in s["attempts"] if a.get("trial")):
            grade, status = event.get("judgment"), (event.get("reviewer") or {}).get("status")
            if not grade and status in (None, "pending"):
                continue
            lines += ["", "## Codex's grade of Qwen's attempt"]
            if status == "unsampled":
                check = (event.get("pilot") or {}).get("verification") or {}
                if check.get("outcome") == "passed" and event["outcome"] == "done":
                    lines.append("- Not graded on purpose. Baton verified the exact replacement itself.")
                else:
                    lines.append("- Grading was skipped. Baton withdrew acceptance of the replacement.")
            elif grade:
                lines.append(f"- {grade['total']:g}/10, {'usable as is' if grade['usable_as_is'] else 'not usable as is'}, "
                             f"problem: {grade.get('problem', 'not named')}")
                lines.append(f"- Reason: {grade['reason']}")
                if grade.get("correction"):
                    lines.append(f"- Needed correction: {grade['correction']}")
            else:
                lines.append("- Codex could not grade it")
            if event.get("stopped"):
                lines.append(f"- Baton ended the attempt: {event['stopped']}")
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
        if self.state.get("tasks"):
            lines += ["", "## The task list so far (keep its title and tasks)", tasks_text(self.state["tasks"])]
        lines.append("")
        return "\n".join(lines)


def tasks_in(text):
    """{'title', 'list': [{'text', 'is': 'done', 'failed' or 'open', 'why'}]} from a worker's task file. It's only ever text."""
    title, out = "", []
    for line in text.replace("\0", "").splitlines():
        m = re.match(r"\s*#*\s*TITLE:\s*(.*\S)", line, re.I)
        if m and not title:
            title = m.group(1).strip("*_` ")[:120]
            continue
        m = TASK.match(line)
        if not m or len(out) >= TASKS_MOST:
            continue
        how, words, why = {"x": "done", "X": "done", "✓": "done", "!": "failed", "✕": "failed", "✗": "failed"}.get(m.group(1), "open"), m.group(2), ""
        if how == "failed":
            words, _, why = re.sub(r"\s+(?:--|\u2014|\u2013)\s+|:\s+", "\0", words, count=1).partition("\0")
        out.append({"text": words[:200], "is": how, **({"why": why[:200]} if why else {})})
    return {"title": title, "list": out}


def tasks_text(tasks):
    marks = {"done": "x", "failed": "!"}
    return "\n".join([f"TITLE: {tasks['title']}"] * bool(tasks["title"]) +
                     [f"- [{marks.get(t['is'], ' ')}] {t['text']}" + (f" -- {t['why']}" if t.get("why") else "") for t in tasks["list"]])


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


class GrokTurn:
    """One Grok worker at a time, across every project: Grok allows few requests a minute, for all of them
    together. The system holds the lock (flock) for this process, so it goes when baton does, crash or not."""

    def __init__(self):
        self.file = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()

    def take(self, run):
        """Wait for Grok to be free, saying so once. Does nothing if this run already has it."""
        if self.file:
            return
        home().mkdir(parents=True, exist_ok=True)
        file, told = open(home() / "grok.lock", "a+"), False
        try:
            while True:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not told:
                        from . import measurements
                        measurements.waiting(run.state.setdefault("timing", {"version": 1}), "grok", measurements.now())
                        run.write_state()
                        who = self._read(file)
                        named = f" (run {who['run']} in {Path(who['project']).name})" if "run" in who else ""
                        print(f"baton: another Grok worker is running{named}, and only one runs at a time. Waiting for it.", flush=True)
                        told = True
                    time.sleep(0.5)
            if told:
                measurements.waiting(run.state["timing"], None, measurements.now())
            left = self._read(file)
            self._stop_leftover(left)
            self._rescue_note(left)
        except BaseException:
            file.close()
            raise
        self.file, self.who = file, {"run": run.id, "project": run.state["project"]}
        self._write()
        if told:
            print("baton: it's this run's turn on Grok.", flush=True)

    def worker(self, pid):
        """Note which process the worker is, so a later run can tell if a crashed baton left it running."""
        self.who.update(worker=pid, started=started_at(pid))
        self._write()

    def release(self):
        if self.file:
            self.who = {}
            self._write()
            self.file.close()  # which also gives up the lock
            self.file = None

    def _write(self):
        self.file.seek(0)
        self.file.truncate()
        self.file.write(json.dumps(self.who))
        self.file.flush()

    @staticmethod
    def _read(file):
        try:
            file.seek(0)
            who = json.loads(file.read() or "{}")
            return who if isinstance(who, dict) else {}
        except ValueError:
            return {}

    @staticmethod
    def _stop_leftover(who):
        """The lock was free, so the baton that wrote this is gone. If its worker isn't, nobody reads what it
        does any more: stop it. Its start time must match, so another program with the same number is safe."""
        pid, started = who.get("worker"), who.get("started")
        if not (isinstance(pid, int) and started and started_at(pid) == started):
            return
        print(f"baton: stopping a Grok worker that a crashed run left behind (run {who.get('run')}, pid {pid}).", flush=True)
        for how in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, how)
            except OSError:
                return
            for _ in range(50):
                if started_at(pid) != started:
                    return
                time.sleep(0.1)

    @staticmethod
    def _rescue_note(who):
        """Keep the last note of the run that crashed, and remove its temp folder."""
        try:
            crashed = Run(home() / "runs" / str(who["run"]))
            if crashed.state.get("grok_note_dir"):
                crashed.collect_note(done=True)
        except (KeyError, OSError, ValueError):
            pass  # nobody crashed, or that run's folder is gone


def started_at(pid):
    """When this process started, in ps's words; '' if it isn't running (or has ended and is only listed). With the
    number it names one process for good: a later program that gets the same number started at another time."""
    p = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    state, _, when = p.stdout.strip().partition(" ")
    return "" if state.startswith("Z") else when.strip()


def log_check(entry):
    """Every usage check baton made (a tiny call to refresh Claude's numbers), so `baton usage` can count them."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "checks.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")


def checks():
    return _rows("checks.jsonl")


def _rows(name):
    try:
        rows = (home() / name).read_text().splitlines()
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


def log_sorter(cfg, plan, what, tokens, problem, *, timing=None, outcome=None, starts_at=None):
    """Every call to the sorter, answered or not, with what it used. tokens is None when the tool didn't say.
    starts_at is the start of the Qwen trial that pays for it, kept here because a refused job never becomes a run."""
    entry = {"at": time.time(), "project": cfg.get("project"), "run": this_id(), "what": what, "tool": plan["tool"], "model": plan["model"],
             "effort": plan["effort"], "tokens": tokens, "outcome": "ok" if not problem else "usage limit" if "limit" in problem else "error"}
    entry["call_id"] = secrets.token_hex(12)
    if timing:
        entry["timing"] = timing
    if outcome:
        entry["outcome"] = outcome
    if starts_at:
        entry["starts_at"] = starts_at
    try:
        home().mkdir(parents=True, exist_ok=True)
        with open(home() / "sorter.jsonl", "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass  # counting must never stop a job


def sorter_calls():
    return _rows("sorter.jsonl")


def last_limit(tool):
    """The newest usage limit this tool hit in a baton run: {'at', 'resets': its own words or None}, or None."""
    try:
        rows = (home() / "limits.jsonl").read_text().splitlines()
    except OSError:
        return None
    for row in reversed(rows):
        try:
            entry = json.loads(row)
            if entry["tool"] == tool:
                at = entry.get("at") or datetime.fromisoformat(entry["time"]).timestamp()  # 'at' is to the moment (Grok only)
                return {"at": at, "resets": entry.get("resets")}
        except (ValueError, KeyError, TypeError):
            continue
    return None


@contextlib.contextmanager
def limits_lock():
    """Held to add to limits.jsonl or to rewrite it, so neither loses what the other wrote."""
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "limits.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def log_limit(entry):
    """Every limit message ever seen, in one file, so the wording in limits.json is easy to check."""
    with limits_lock(), open(home() / "limits.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")
