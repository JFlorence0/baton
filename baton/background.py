"""Baton in the background on a Mac: a LaunchAgent that starts the app when you log in and again if it crashes.

Off until you turn it on. What it needs to know about your Terminal, mainly your PATH, is saved when you do, and never
an API key. launchd starts starter.py's copy, which starts `baton app --in-background`.
"""
import errno
import json
import os
import plistlib
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config, runs, starter, tools

LABEL = "com.baton.app"
KEPT = ("LANG", "LC_ALL", "LC_CTYPE", "CODEX_HOME", "CLAUDE_CONFIG_DIR")  # and baton's own BATON_ settings
NOT_KEPT = ("BATON_WORKER", "BATON_JOB", "BATON_RUN_ID", "BATON_USER_UMASK", "BATON_APP_LOCK")  # about one process only
PROGRAMS = ("claude", "codex", "grok", "git")
PLACES = {"Desktop": "Desktop Folder", "Documents": "Documents Folder", "Downloads": "Downloads Folder"}  # as System Settings calls them
ASKING = 120  # seconds to wait where macOS may be asking you something
CHECK = """
import json, os, sys, tempfile
what = "read"
try:
    os.listdir(sys.argv[1])
    with open(os.path.join(sys.argv[1], ".baton.json")) as f:
        f.read(1)
    what = "write in"
    fd, path = tempfile.mkstemp(prefix=".baton-check-", dir=sys.argv[1])
    os.close(fd)
    os.unlink(path)
    what, number = None, None
except OSError as e:
    number = e.errno
print(json.dumps([what, number]))
"""


class Problem(Exception):
    """Why it can't be turned on or off, in words for you."""


def launchctl():
    """The program that talks to launchd, or None where there is none to talk to. Tests name a pretend one. The real one
    is only for the real home folder: with another HOME, it would start an agent that isn't yours."""
    pretend = os.environ.get("BATON_LAUNCHCTL")
    if pretend:
        return pretend
    try:
        yours = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return None
    return "/bin/launchctl" if sys.platform == "darwin" and Path.home() == yours else None


def _tell(*args):
    p = subprocess.run([launchctl(), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stderr + p.stdout).strip()


def _domain():
    return f"gui/{os.getuid()}"


def agent_file():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def folder():
    return runs.home() / "app"


def log_file():
    return folder() / "log.txt"


def is_on():
    return bool(launchctl()) and agent_file().is_file()


def loaded():
    return _tell("print", f"{_domain()}/{LABEL}")[0] == 0


def settings():
    """The environment the background baton gets. launchd itself gives almost none, not even your PATH."""
    path = [p for p in dict.fromkeys(os.environ.get("PATH", "").split(os.pathsep)) if os.path.isabs(p) and os.path.isdir(p)]
    path += [p for p in ("/usr/bin", "/bin", "/usr/sbin", "/sbin") if p not in path]
    kept = {k: v for k, v in os.environ.items() if k in KEPT or (k.startswith("BATON_") and k not in NOT_KEPT)}
    return dict(kept, PATH=os.pathsep.join(path))


def agent():
    return {"Label": LABEL, "ProgramArguments": [sys.executable, str(folder() / "start.py"), str(config.BATON_DIR / "bin" / "baton")],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},  # again after a crash, not after you stop it
            "ThrottleInterval": 10,
            "AbandonProcessGroup": True,  # whatever happens to the app, launchd leaves the jobs it started alone
            "ProcessType": "Interactive",  # otherwise macOS slows down the workers too
            "WorkingDirectory": str(Path.home()), "EnvironmentVariables": settings(),
            "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}  # the starter opens the log


def _put(path, data):
    """Swapped in whole, and yours alone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, fresh = tempfile.mkstemp(dir=path.parent, prefix=".baton-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(fresh, path)


def put_starter():
    """launchd's copy of starter.py, renewed when baton's own has changed."""
    wanted, here = Path(starter.__file__).read_bytes(), folder() / "start.py"
    if not here.is_file() or here.read_bytes() != wanted:
        _put(here, wanted)


def turn_on():
    """Write the agent and start it. Returns whether it takes effect now: one that's already loaded keeps what it
    started with, and isn't stopped for this."""
    if not launchctl():
        raise Problem("starting when you log in works on a Mac only. Elsewhere, leave `baton app` running in a terminal.")
    before = agent_file().read_bytes() if agent_file().is_file() else None
    wanted = plistlib.dumps(agent())
    put_starter()
    if loaded():
        if before != wanted:
            _put(agent_file(), wanted)
        return before in (None, wanted)
    (folder() / "trouble.json").unlink(missing_ok=True)
    _put(agent_file(), wanted)
    _tell("enable", f"{_domain()}/{LABEL}")  # in case it was turned off with launchctl once
    code, said = _tell("bootstrap", _domain(), str(agent_file()))
    if code:
        agent_file().unlink(missing_ok=True)
        raise Problem(f"macOS didn't accept it, so nothing was turned on: {said or f'launchctl gave {code}'}")
    return True


def forget():
    """Don't start at the next login. What runs now is left alone."""
    agent_file().unlink(missing_ok=True)


def turn_off():
    """Stop it and take everything away again. Jobs go on: each has a session of its own."""
    if not launchctl():
        raise Problem("there's no background start on this system.")
    was = agent_file().is_file()
    forget()
    if loaded():
        was = True
        code, said = _tell("bootout", f"{_domain()}/{LABEL}")
        until = time.time() + 30
        while loaded():
            if time.time() > until:
                raise Problem(f"it won't start at login any more, but macOS didn't stop the one that's running: {said or code}")
            time.sleep(0.2)
    for name in ("start.py", "trouble.json"):
        (folder() / name).unlink(missing_ok=True)
    return was


def wake():
    """Start it now, if launchd isn't already running it."""
    (folder() / "trouble.json").unlink(missing_ok=True)
    if not loaded():
        code, said = _tell("bootstrap", _domain(), str(agent_file()))
    else:
        code, said = _tell("kickstart", f"{_domain()}/{LABEL}")
    if code:
        raise Problem(f"macOS didn't start it: {said or f'launchctl gave {code}'}. Look in System Settings > General > Login Items & "
                      "Extensions, under “Allow in the Background”. If it's on there, run `baton app --background off`, then `on`.")


# What macOS lets it do
def program():
    """The name System Settings lists the background baton under: that of the Python that runs it."""
    return os.path.basename(os.path.realpath(sys.executable))


def how_to_allow(where, what="read"):
    """What to do about a folder that can't be read or written, by who is in the way."""
    try:
        place = PLACES.get(Path(where).resolve().relative_to(Path.home().resolve()).parts[0])
    except (ValueError, IndexError):
        place = None
    return (f"macOS doesn't let Baton {what} {where} in the background. To allow it: System Settings > Privacy & Security > "
            f"Files and Folders > {program()}, and turn on {place or 'the place this folder is in'}. If {program()} isn't in that list, "
            "run `baton app --background off`, then `on`, and choose Allow when macOS asks.")


def trouble():
    """Why the background baton couldn't even start, or None."""
    try:
        found = json.loads((folder() / "trouble.json").read_text())
        number, where = found["errno"], found["folder"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if number == errno.EPERM:
        return how_to_allow(where)
    if number == errno.ENOENT:
        return f"Baton isn't in {where} any more. From where it is now, run `baton app --background off`, then `on`."
    return f"Baton's own files in {where} can't be read: {os.strerror(number)}."


def access(project):
    """Try, from this process, what a worker needs: read this project and write in it. Returns what's wrong, or None.
    It's a program of its own, like a worker, so macOS judges it the same way."""
    try:
        p = subprocess.run([sys.executable, "-I", "-c", CHECK, project], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=ASKING, start_new_session=True)
        what, number = json.loads(p.stdout)
    except subprocess.TimeoutExpired:
        return f"macOS may be asking whether {program()} may use the files in {project}. Choose Allow."
    except (OSError, ValueError, TypeError) as e:
        return f"Baton couldn't check whether it can use {project}: {type(e).__name__}."
    if not what:
        return None
    if number == errno.EPERM:
        return how_to_allow(project, what)
    return f"Baton can't {what} {project}: {os.strerror(number)}."


def found(name, path):
    """Where a program is for the background baton, or None."""
    if name == "git":
        return shutil.which("git", path=path)
    try:
        return tools.binary(name, path)
    except tools.ToolMissing:
        return None


def saved_path():
    try:
        return plistlib.loads(agent_file().read_bytes())["EnvironmentVariables"]["PATH"]
    except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
        return settings()["PATH"]


def programs():
    """Lines saying where it finds each program it needs."""
    path, lines = saved_path(), []
    for name in PROGRAMS:
        lines.append(f"  {name + ':':8}{found(name, path) or 'not found'}")
    if any(line.endswith("not found") for line in lines):
        lines.append("  To look again, run `baton app --background off`, then `on`, in a Terminal where the missing one works.")
    return lines
