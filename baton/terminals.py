"""The terminal cards: starting a saved command by its name, and seeing, stopping and closing the ones you started.
Baton's own code can also start one program from separate arguments (start_program). Nothing the page sends gets there.

Each command has a helper of its own (keeper.py) and a folder of its own in ~/.baton/terminals/. This only starts helpers and reads
what they wrote, so it doesn't matter whether baton was open in between.
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import commands, compose, config, jobs, keeper, runs
from .chats import No

ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
SHOWN = 64 * 1024  # bytes of output on the page
TAIL, TAIL_WIDTH = 8, 500  # lines of a failed one on its card, and characters of each
STARTING = 15      # seconds for a helper to say it's there
DOCKER_REMINDER = 60 * 60  # seconds since this card started
CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*(?:[@-~]|\Z)|\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|[PX^_][^\x1b\n]*(?:\x1b\\)?|[ -/]*[0-~])")  # colors, titles, moving about
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but tabs and new lines
_changing = threading.RLock()  # the app answers several requests at once
_ending = set()  # the ones the app itself is stopping, because their helper is gone


def foreground_docker(command):
    """A direct docker run with a literal image and familiar options. Never guess where an unknown option's value ends."""
    command = command.strip()
    if not command.startswith("docker") or re.search(r"[\\\n\r|&;<>()[\]*?{}$\x60#!]", command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if words[:3] == ["docker", "container", "run"]:
        args = iter(words[3:])
    elif words[:2] == ["docker", "run"]:
        args = iter(words[2:])
    else:
        return False
    for word in args:
        if word == "--":
            word = next(args, "")
            break
        if not word.startswith("-"):
            break
        if word in ("--rm", "--interactive", "--tty", "--init", "--read-only", "--privileged", "--publish-all") or re.fullmatch(r"-[itP]+", word):
            continue
        option, equal, value = word.partition("=")
        if option not in ("--name", "-p", "--publish", "-e", "--env", "--env-file", "-v", "--volume", "--mount", "--network",
                          "--platform", "--entrypoint", "-w", "--workdir", "-u", "--user", "--hostname", "--pull", "--restart",
                          "--add-host", "-l", "--label", "--memory", "--cpus"):
            return False  # includes -d, -dit, --detach and options that can disable signal forwarding
        if not equal:
            value = next(args, "")
        if not value or value.startswith("-"):
            return False
    else:
        return False  # no image
    return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]*", word))  # later flags belong to the image


class Terminal:
    def __init__(self, folder):
        self.folder, self.id = folder, folder.name
        self.about = json.loads((folder / "about.json").read_text(encoding="utf-8"))
        self.name, self.command, self.began = (self.about[k] for k in ("name", "command", "began"))
        self.key = commands.key(self.name)
        self.program = "argv" in self.about  # started by start_program(). Its command is only there to be shown
        self.read()

    def read(self):
        try:
            state = json.loads((self.folder / "state.json").read_text())
        except (OSError, ValueError):
            state = None
        self.state = state if isinstance(state, dict) else {}

    def look(self, table):
        """Whether the helper is there, and whether anything of the command is."""
        helper = self.state.get("helper") or {}
        self.helper_start = _helper_start(helper, table, self.id)
        self.helped = bool(self.helper_start)
        if self.state and not self.helped and not self.state["ended"]:
            self.read()  # it may have noted the ending and gone since the first read
        processes = self.state.get("processes") or []
        self.family = keeper.Family(self.state.get("group"), processes)
        self.family.look(table=table)
        # An older helper only wrote whole seconds. That can keep a card open, but can't authorize a signal.
        self.alive = bool(self.family.known) or any(_legacy_alive(p, table) for p in processes)
        self.docker = self.state.get("docker") or {}
        self.watched = self.helped and bool(self.docker.get("on"))  # its containers are, also after `up -d` has ended
        if self.state.get("ended"):
            self.going = self.alive or self.watched
        elif self.state:
            self.going = self.helped or self.alive
        else:
            self.going = time.time() - self.began < STARTING

    def docker_running(self):
        if self.program:
            return False
        if self.watched:
            # Helpers already running at update time only reported whether Compose confirmed readiness.
            active = self.docker.get("active", self.docker.get("ready"))
            return bool(active and compose.recognize(self.command))
        # A helper alone or a stray descendant after the launch process exited isn't a foreground run.
        return not self.state.get("ended") and self.family.group in self.family.known and foreground_docker(self.command)

    def card(self):
        s, going, docker = self.state, self.going, self.docker
        stopping = going and (self.id in _ending or bool(self.helped and s.get("stopping")))
        failed, note = False, docker.get("note", "")
        if not s.get("ended") or self.watched:
            if stopping:
                line, dot, note = "Stopping", "live", ""
            elif self.watched:
                line, dot = docker["ready"] and self.about.get("ready") or docker["line"], "asks" if docker["failed"] else "live"
                failed = docker["failed"] and not docker["detached"]  # after `up -d` the containers' own words aren't in the output
            elif going:
                line, dot = "Running" if s else "Starting", "live"
                if s and not self.helped:
                    note = "Its helper is gone, so what it prints and how it ends isn't noted any more. You can still stop it."
            elif s:
                line, dot = "Ended, but it isn't known how", "asks"
                note = "The Mac restarted or the command's helper was ended, so nobody saw how it went."
            else:
                line, dot, note = "Couldn't start", "asks", "Its helper didn't start."
        else:
            code = s["code"]
            if s["problem"]:
                line, dot, note = "Couldn't start", "asks", s["problem"]
            elif s["stopped"]:
                line, dot = "Stopped", "off"
            elif code == 0 and docker:
                lost = docker["on"]  # the helper was ended while it watched them
                line = compose.UNCHECKED if lost else docker["line"] or docker["detached"] and self.about.get("ready") or "Finished"
                dot = "asks" if docker["failed"] and not lost else "seen"
            elif code == 0:
                line, dot = self.about.get("ready") or "Finished", "seen"
            else:
                line, dot, failed = f"Failed with exit code {code}" if code > 0 else f"Ended from outside ({_signal(-code)})", "asks", True
            if going:
                dot, note = "live" if dot != "asks" else dot, "Stopping what it left running." if stopping else "Something it started is still running."
        if going and not stopping and s.get("stuck"):
            note = f"It couldn't be stopped completely. Still running: process {', '.join(map(str, s['stuck']))}."
        can = (["close"] if self.program else ["again", "close"]) if not going else ["stop"] if s and not stopping else []
        ask = ("stop" in can and not s.get("stopped") and not s.get("stopping") and time.time() - self.began >= DOCKER_REMINDER
               and self.docker_running() and not (self.folder / "keep-running").exists())
        return {"id": self.id, "name": self.name, "folder": self.about.get("folder"), "line": line, "dot": "asks" if ask else dot,
                "began": self.began, "ended": None if self.watched else s.get("ended"), "can": can, "ask_docker": ask,
                "tail": self.tail() if failed else "", "note": note}

    def output(self):
        """The last of what it printed: (text, a mark that changes when there's more, whether there was more before it)."""
        now, mark, whole = _end_of(self.folder / "output.log")
        old, _, old_whole = _end_of(self.folder / "output.old.log", SHOWN - len(now)) if whole else (b"", "", False)
        cut = not (whole and old_whole)
        data = old + now
        if cut:
            whole_lines = data[data.find(b"\n") + 1:]  # not half a line, or half a color code
            data = whole_lines if clean(whole_lines.decode("utf-8", "replace")).strip() else data  # unless that's all there is to see
        return clean(data.decode("utf-8", "replace")), mark, cut

    def tail(self):
        lines = self.output()[0].rstrip().split("\n")[-TAIL:]
        return "\n".join(x if len(x) <= TAIL_WIDTH else x[:TAIL_WIDTH] + "…" for x in lines)


def clean(text):
    """Output as plain text: no color codes or control characters, and of a line that was written over, what stood there last."""
    lines = CODES.sub("", text).split("\n")
    return CONTROL.sub("", "\n".join(x.rstrip("\r").rpartition("\r")[2] for x in lines))


def _end_of(path, most=SHOWN):
    """(the last bytes of a file, a mark for how it is now, whether that's all of it)."""
    try:
        with open(path, "rb") as f:
            s = os.fstat(f.fileno())
            f.seek(max(0, s.st_size - most))
            return f.read(most), f"{s.st_ino}.{s.st_size}", s.st_size <= most
    except OSError:
        return b"", "", True


def _signal(number):
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def _legacy_alive(process, table):
    return (process.get("pid") in table and not process.get("started", "").startswith(("mac:", "linux:"))
            and jobs.alive(process))


def _helper_start(helper, table, terminal):
    pid = helper.get("pid")
    if pid not in table:
        return None
    started = table[pid]["started"]
    if started == helper.get("started"):
        return started
    if _legacy_alive(helper, table):
        # On an update, also require the old helper's exact invocation for this card.
        # The kernel identity from before both checks is the one used at signal delivery.
        args = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, errors="replace")
        if args.returncode == 0 and args.stdout.strip() == f"{sys.executable} -m baton.keeper {terminal}":
            return started
    return None


def _all():
    """Every terminal, newest first, each with how it's going now."""
    found = []
    try:
        folders = list((runs.home() / "terminals").iterdir())
    except FileNotFoundError:
        folders = []
    except OSError:
        raise No("Baton can't check which terminals are open. Try again in a moment.")
    for folder in folders:
        if ID.fullmatch(folder.name):
            try:
                found.append(Terminal(folder))
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                pass  # being closed right now, or not one of baton's
            except OSError:
                raise No("Baton can't read an open terminal. Try again in a moment.")
    table = {}
    if any(not t.state.get("ended") or t.state.get("processes") or (t.state.get("docker") or {}).get("on") for t in found):  # after they were read: a helper that is noted there had started
        try:
            table = jobs.processes()
        except OSError:
            raise No("Baton can't see which programs are running right now. Try again in a moment.")
    for t in found:
        t.look(table)
    return sorted(found, key=lambda t: (t.began, t.id), reverse=True)


def _one(terminal):
    found = next((t for t in _all() if t.id == terminal), None)
    if not found:
        raise No("That terminal was closed.")
    return found


def only(body, field):
    """Only a start by name can include argument values. Never accept shell source."""
    allowed = {"project", "name", "values"} if field == "name" else {"project", field}
    if set(body) - allowed or not isinstance(body.get(field), str):
        raise No("Only a saved command can be started, by its name." if field == "name" else "That isn't what this page sends.")
    if "values" in body and not isinstance(body["values"], dict):
        raise No("Give each argument's value by name.")
    return body[field]


def listed():
    """The cards. began and ended are in seconds since 1970, dot is one of the kinds in dots.py, and tail is one text of up to 8 lines."""
    return {"terminals": [t.card() for t in _all()]}


def output(terminal, since=None):
    """{"command", "output", "mark", "cut"}, or {"same": True} when since is still the mark. cut: there was more before it."""
    t = _one(terminal)
    text, mark, cut = t.output()
    return {"same": True} if since and since == mark else {"command": t.command, "output": text, "mark": mark, "cut": cut}


def start(name, values=None, *, reuse=False):
    if os.environ.get("BATON_WORKER"):
        raise No("A worker can't start your saved commands.")
    if not commands.key(name):
        raise No("Give the name of a saved command.")
    with _changing:
        if values is None:
            saved, values = commands.invocation(name)
        else:
            saved = commands.find(name)  # a picker selection or old card can never become a shorter command
        if not saved:
            return {"undefined": name}
        values = commands.argument_values(saved, values, reuse)
        key = commands.key(saved["name"])
        same = [t for t in _all() if t.key == key and not t.program]
        for t in same:
            if t.going or _came_late(t):
                return {"running": t.id}
        if values is None:
            return {"name": saved["name"], "required": saved["arguments"]}
        if not os.path.isdir(os.path.expanduser(saved["folder"])):
            raise No(f"There's no folder {saved['folder']} any more. Change it in the dictionary.")
        new = _start(dict(saved, values=values) if values else saved)
        for t in same:
            shutil.rmtree(t.folder, ignore_errors=True)
        return {"started": new}


def start_program(name, argv, folder, terminal=None):
    """Start one program from separate arguments, set up by your own shell's files, and return the terminal's id. Only baton's own
    code calls this: no request from the page may reach it. terminal: an id from runs.new_id() that the caller has noted already."""
    if os.environ.get("BATON_WORKER"):
        raise No("A worker can't start programs in a terminal.")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise No("Give the program and its arguments as a list of text.")
    if argv[0].startswith("-"):
        raise No("A program's name can't start with a dash.")  # the shell's exec would take it as an option of its own
    folder = os.path.abspath(os.path.expanduser(folder))  # the helper runs in another folder than this
    if not os.path.isdir(folder):
        raise No(f"There's no folder {folder} any more.")
    with _changing:
        return _start({"name": name, "folder": folder, "argv": argv, "command": shlex.join(argv), "ready": ""}, terminal)


def ending(terminal):
    """How a program ended: {"code", "stopped", "problem", "output"}, or None while it runs. Something it left running doesn't count.
    Without a code nobody saw how it went, or it never started, and problem says so. No is raised when its folder is gone."""
    t = _one(terminal)
    if not t.state.get("ended"):
        # Without its helper only the program itself counts, not what it left running. One being stopped is noted in a moment.
        if t.going and (not t.state or t.helped or t.id in _ending or t.family.group in t.family.known):
            return None
        if t.state:
            t.read()  # the app may have noted just now that it stopped it
        else:
            with _changing:
                if _came_late(t):  # and if it hasn't, it can't start any more after this
                    return None
                t.read()
    code, problem = t.state.get("code"), t.state.get("problem")
    if code is None and not problem:
        problem = "The Mac restarted or the program's helper was ended, so nobody saw how it went."
    return {"code": code, "stopped": bool(t.state.get("stopped")), "problem": problem or "", "output": t.output()[0]}


def _give_up(folder):
    """Make sure that a helper which hasn't said it's there can't start its command any more. False if it has said so by now.
    With an OSError neither is sure: what stops the app from writing, like too many open files, needn't stop the helper."""
    return keeper.claim(folder, keeper.beginning(ended=time.time(), problem="Its helper didn't start."))


def _came_late(t):
    """Whether the helper of a card that says "Couldn't start" has started its command since. If not, it can't any more."""
    try:
        if t.state or _give_up(t.folder):
            return False
        t.state = json.loads((t.folder / "state.json").read_text())
        return True
    except ValueError:
        return False  # the file is damaged. That mustn't keep the card from being closed
    except OSError as e:
        raise No(f"Baton can't make sure that {t.name} isn't starting after all: {e.strerror}. Try again in a moment.")


def _start(saved, terminal=None):
    """Returns the terminal's id: the given one, or a new one. One that's there already is never started again."""
    if terminal is not None and not (isinstance(terminal, str) and ID.fullmatch(terminal)):
        raise No("That isn't a terminal's id.")
    every = runs.home() / "terminals"
    every.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = every / (terminal or runs.new_id())
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        raise No("That was started already.")
    runs.save_private(folder / "about.json", dict(saved, began=time.time()))
    with tempfile.TemporaryFile() as said:
        try:
            helper = subprocess.Popen([sys.executable, "-m", "baton.keeper", folder.name], cwd=config.BATON_DIR, stdin=subprocess.DEVNULL,
                                      env=dict(os.environ, BATON_HOME=os.path.abspath(runs.home())),  # it may be relative to this folder
                                      stdout=subprocess.DEVNULL, stderr=said, start_new_session=True)
        except OSError as e:
            shutil.rmtree(folder, ignore_errors=True)
            raise No(f"Baton couldn't start its helper: {e.strerror}.")
        until = time.monotonic() + STARTING
        while not (folder / "state.json").exists():
            if helper.poll() is not None and not (folder / "state.json").exists():
                said.seek(0)
                why = said.read().decode("utf-8", "replace").strip().splitlines()
                shutil.rmtree(folder, ignore_errors=True)
                raise No(f"Baton's helper couldn't start: {why[-1][:300] if why else 'it ended without saying why'}")
            if time.monotonic() > until:
                try:
                    if not _give_up(folder):
                        break  # it's there after all
                except OSError:
                    break  # it may still start, so it's left alone. The card shows what becomes of it
                helper.kill()  # no other thread can reap it yet, and the claim prevents a late start
                try:
                    helper.wait(5)
                except subprocess.TimeoutExpired:
                    threading.Thread(target=helper.wait, daemon=True).start()
                shutil.rmtree(folder, ignore_errors=True)
                raise No("Baton's helper took too long to start, so your command wasn't run. Try again.")
            time.sleep(0.02)
        threading.Thread(target=helper.wait, daemon=True).start()  # sees it off once it ends
    return folder.name


def keep_running(terminal):
    """The marker belongs to this run and survives helper writes, app restarts and browser reloads."""
    with _changing:
        t = _one(terminal)
        # Docker may have stopped answering between the prompt and the click.
        try:
            (t.folder / "keep-running").touch(mode=0o600)
        except OSError:
            raise No("Baton couldn't save your choice. Try again in a moment.")


def stop(terminal):
    with _changing:
        t = _one(terminal)
        if not t.going or not t.state:
            raise No("It isn't running." if t.state else "It's only just starting. Try again in a moment.")
        if t.id in _ending:
            return
        if not t.helped:
            if not t.family.known:
                raise No("This older command lost its helper. Baton can't safely identify what to stop.")
            _ending.add(t.id)
            threading.Thread(target=_stop_alone, args=(t,), daemon=True).start()
            return
        helper = t.state["helper"]
        if not jobs.signal_process(helper["pid"], t.helper_start, signal.SIGTERM):
            raise No("Baton couldn't confirm the helper's identity. Try again in a moment.")
    until = time.monotonic() + 2
    while time.monotonic() < until and not (t.state.get("stopping") or t.state.get("ended")):  # so the next look says so
        time.sleep(0.05)
        t.read()


def _stop_alone(t):
    """Stop a command whose helper is gone, with the helper's own checks, and note it in its place."""
    try:
        gone = t.family.stop(keeper.WAIT if t.program else keeper.wait_for(t.command))
        t.state.update(processes=[] if gone else t.family.listed(), stuck=[] if gone else sorted(t.family.known))
        if gone and not t.state["ended"]:
            t.state.update(ended=time.time(), stopped=True)
        runs.save_private(t.folder / "state.json", t.state)
    except OSError:
        pass  # it can be pressed again
    finally:
        _ending.discard(t.id)


def again(terminal):
    """Run it again, as the dictionary has it now."""
    t = _one(terminal)
    if t.program:
        raise No("This isn't a saved command. Use the upload card in the chat to try again.")
    return start(t.name, t.about.get("values", {}), reuse=True)


def close(terminal):
    with _changing:
        t = _one(terminal)
        if t.going:
            raise No("It's still running. Stop it first.")
        if _came_late(t):
            raise No("It started just now. Stop it first.")
        shutil.rmtree(t.folder)
