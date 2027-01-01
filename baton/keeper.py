"""The helper beside one command you started in a terminal card: `python3 -m baton.keeper <id>`, started by terminals.py.

It's the command's parent, in a session of its own, so the command goes on and its ending is noted while baton is closed.
All its code is loaded at the start, so an update of baton can't disturb it. In ~/.baton/terminals/<id>/:

  about.json      what was started: the name, command, folder and any argument values. Written by the app. With argv it's a
                  program that baton itself starts from separate arguments, and its command is only there to be shown
  state.json      how it's going. Only the helper writes it, or the app once the helper is gone
  output.log      what it printed, and output.old.log what it printed before that
  command         for shells that need a named script

SIGTERM asks the helper to stop its command.

For a `docker compose ... up` that compose.py recognizes, a second thread asks Docker how its containers are. After `up -d` the
helper stays for as long as they run. state.json then has "docker": what the card says of them (line, note), whether one failed,
whether all are up (ready), whether it was `up -d` (detached), whether they're being watched (on), and
whether Stop has a live container of this run to stop (active).
"""
import json
import os
import pwd
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import compose, jobs, runs

LOG_MAX = 1_000_000  # bytes in output.log. There are two such files at most
LOOK = 2             # seconds between looks at the command's processes
ASK, ASK_READY = 2, 10  # seconds between questions to Docker, until its containers are up and after that
WAIT, WAIT_DOCKER = 15, 90  # seconds to end after Ctrl+C
POLITE, FORCE = 5, 5        # then after being asked, and after being killed
STALE = 5                   # seconds for which a look at the processes is good enough to send a signal
KEPT = ("HOME", "TMPDIR", "SSH_AUTH_SOCK", "LANG", "LC_ALL", "LC_CTYPE", "__CF_USER_TEXT_ENCODING")
# What a shell is told, so that it reads the command from an open file. By shell, like compose.TYPE
READ = {**dict.fromkeys(("zsh", "bash", "sh", "dash", "ksh"), 'eval "$(/bin/cat /dev/fd/%d || echo exit 126)"'),
        "fish": "eval (begin; /bin/cat /dev/fd/%d; or echo exit 126; end | string collect)"}


class Ending:
    """Tells whether a child has ended, without taking its ending as poll() does. Until that's taken, neither its number nor
    its group's can be given to another program. (os.waitid can do this too, but on a Mac only from Python 3.13 on.)"""

    def __init__(self, pid):
        self.pid, self.seen, self.queue = pid, False, None
        if hasattr(select, "kqueue"):
            self.queue = select.kqueue()
            try:
                self.queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
            except ProcessLookupError:
                self.seen = True  # it has ended already

    def __call__(self):
        if not self.seen:
            self.seen = bool(self.queue.control(None, 1, 0) if self.queue else os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
        return self.seen


class Family:
    """A command's processes: its group, and all that was seen below it, each known by its number and start time.
    Whatever only has the number of one of them, or of the group, is another program and is left alone."""

    def __init__(self, group, known=(), child=None):
        self.group = group
        self.child = child  # only its parent can keep the group's number reserved
        self.known = {p["pid"]: p["started"] for p in known}
        self.parents = set()  # original parent IDs from our own previous look, even if reparented since
        self.inside = set()  # the ones in the group
        self.fresh = False   # whether the last look worked. Without one, nothing is sent a signal
        self.at = 0          # when that look began

    def reserved(self):
        return self.child is not None and self.child.pid == self.group and self.child.returncode is None

    def look(self, sure=False, table=None):
        """Bring it up to date and return {number: start time}. sure: the group's number can't be another's yet."""
        self.fresh, self.at = False, time.monotonic()
        if table is None:
            try:
                table = jobs.processes()
            except OSError:
                return self.known  # not seen isn't gone
        self.fresh = True
        alive = {pid for pid, started in self.known.items() if pid in table and table[pid]["started"] == started}
        if sure or self.reserved() or any(table[pid]["group"] == self.group and jobs.terminal_start(pid) == self.known[pid] for pid in alive):
            alive |= {pid for pid, p in table.items() if p["group"] == self.group}
        children = {}
        for pid, p in table.items():
            if "original_parent" in p:
                if p["original_parent"] in self.parents:
                    alive.add(pid)  # its parent ended before this look
                children.setdefault(p["original_parent"], []).append(pid)
            else:
                children.setdefault(p["parent"], []).append(pid)
        look = list(alive)
        while look:
            parent = look.pop()
            for child in children.get(table[parent].get("unique", parent), []):
                if child not in alive:
                    alive.add(child)
                    look.append(child)
        self.parents = {table[pid]["unique"] for pid in alive if "unique" in table[pid]}
        self.known = {pid: table[pid]["started"] for pid in alive}
        self.inside = {pid for pid in alive if table[pid]["group"] == self.group}
        return self.known

    def listed(self):
        return [{"pid": pid, "started": started} for pid, started in sorted(self.known.items())]

    def forget(self, pid):
        """One whose ending was taken. From now on its number can be another's."""
        self.known.pop(pid, None)
        self.inside.discard(pid)

    def stop(self, wait, before=lambda: None):
        """One Ctrl+C to the group and to each that left it, then ask each to end, then force it. Each has its own time for that, from
        when it was told or first seen. before runs ahead of every look. True once all are gone."""
        due, most = None, 3 * (wait + POLITE)  # {one: (its next signal, when)}. Bound retries without shortening anyone's grace.
        last = time.monotonic() + most
        while True:
            before()
            if not self.look() and self.fresh:
                return True
            now = time.monotonic()
            if due is None and self.fresh and now - self.at <= STALE:
                # Only an unreaped session leader pins the group number across a suspension.
                # After wait(), and in the app, interrupt each verified member individually.
                sent = set()
                if self.reserved() and self.group in self.inside:
                    try:
                        os.killpg(self.group, signal.SIGINT)
                        sent = self.inside
                    except OSError:
                        pass
                now = time.monotonic()
                due = {one: (signal.SIGTERM, now + wait) if one[0] in sent else (signal.SIGINT, now) for one in self.known.items()}
                last = now + most
            for one in self.known.items() if due is not None and self.fresh else ():
                how, when = due.setdefault(one, (signal.SIGTERM, now + wait))  # a new one may be cleaning up, so it's left to that first
                if how and now >= when and time.monotonic() - self.at <= STALE and jobs.signal_process(*one, how):
                    now = time.monotonic()
                    due[one] = {signal.SIGINT: (signal.SIGTERM, now + wait), signal.SIGTERM: (signal.SIGKILL, now + POLITE),
                                signal.SIGKILL: (None, now + FORCE)}[how]
            forced = [due[one] for one in self.known.items() if due and one in due and due[one][0] is None]
            if now >= last + FORCE or forced and len(forced) == len(self.known) and all(now >= when for _, when in forced):
                return False
            time.sleep(0.2)


class Log:
    """The end of what a command printed: 2 MB at most, in two files."""

    def __init__(self, folder):
        self.now, self.old = folder / "output.log", folder / "output.old.log"
        self.file, self.size = self._open(), 0

    def _open(self):
        return os.open(self.now, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)

    def write(self, data):
        while data:
            if self.size >= LOG_MAX:
                os.replace(self.now, self.old)
                full, self.file, self.size = self.file, self._open(), 0
                os.close(full)
            wrote = os.write(self.file, data[:LOG_MAX - self.size])
            self.size += wrote
            data = data[wrote:]


def wait_for(command):
    """How many seconds it gets to end after Ctrl+C."""
    return WAIT_DOCKER if re.search("docker", command, re.I) else WAIT


def shell(command):
    """How to run it: with your account's own shell, set up as in Terminal, which reads .zshrc too."""
    own = pwd.getpwuid(os.getuid()).pw_shell
    if not own or not os.access(own, os.X_OK):
        own = "/bin/zsh"
    # tcsh and csh refuse -l together with -c
    return [own, {"zsh": "-ilc", "tcsh": "-c", "csh": "-c"}.get(os.path.basename(own), "-lc"), command]


def quietly(command, file, folder):
    """The same, with the command in this open file instead of the shell's arguments, which every account on this Mac can see.
    tcsh and csh close such a file, so they get one in the card's own folder. What the command itself starts has its arguments
    there as always. Other shells get a script path too, never the saved text."""
    if "\0" in command:
        raise ValueError("The command holds a character that no shell can be given.")
    run = shell("")
    read = READ.get(os.path.basename(run[0]))
    if read:
        file.write(command.encode() + b"\n")
        file.seek(0)
        run[-1] = read % file.fileno()
    else:
        with open(os.open(folder / "command", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as own:
            own.write(command.encode() + b"\n")
        if os.path.basename(run[0]) in ("tcsh", "csh"):
            run[-1] = f"source {shlex.quote(str(folder / 'command'))}"
        else:
            run[1:] = ["-l", str(folder / "command")]
    return run


def program(argv):
    """How to run a program from separate arguments, set up by the same shell files as a command. The shell is only given constant
    text, and the arguments beside it, so it never reads one of them as code."""
    run = shell("")
    name = os.path.basename(run[0])
    if name == "fish":
        return [*run[:-1], "exec $argv", *argv]
    if name not in READ:  # tcsh, csh and any that may not know "$@"
        run = ["/bin/zsh", "-ilc", ""]
    return [*run[:-1], 'exec "$@"', "baton", *argv]  # baton is $0


def holders(fd):
    """The numbers of your programs that have the other end of this pipe open."""
    if sys.platform.startswith("linux"):
        pipe = os.readlink(f"/proc/self/fd/{fd}")
        found = set()
        for pid in os.listdir("/proc"):
            if pid.isdigit() and int(pid) != os.getpid():
                try:
                    with os.scandir(f"/proc/{pid}/fd") as files:
                        if any(os.readlink(f.path) == pipe for f in files):
                            found.add(int(pid))
                except OSError:
                    continue
        return found
    said = subprocess.run(["/usr/sbin/lsof", "-nPwb", "-u", str(os.getuid()), "-F", "pftdn"], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, errors="replace", timeout=10).stdout
    pid = file = device = mine = kind_of_file = None
    ends = []
    for line in said.splitlines():
        kind, value = line[:1], line[1:]
        if kind == "p":
            pid = int(value)
        elif kind == "f":
            file, device, kind_of_file = value, None, None
        elif kind == "t":
            kind_of_file = value
        elif kind == "d":
            device = value
        elif kind == "n" and kind_of_file == "PIPE" and device and value.startswith("->"):
            if (pid, file) == (os.getpid(), str(fd)):
                mine = (device, value[2:])
            ends.append((pid, device, value[2:]))
    return {pid for pid, device, to in ends if (to, device) == mine and pid != os.getpid()}


def environment():
    """A small clean one, like a new Terminal window's: your shell's own files add the rest."""
    me = pwd.getpwuid(os.getuid())
    return {"HOME": me.pw_dir, "LANG": "en_US.UTF-8", **{k: os.environ[k] for k in KEPT if os.environ.get(k)},
            "USER": me.pw_name, "LOGNAME": me.pw_name, "SHELL": shell("")[0], "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb"}


def beginning(**known):
    """What state.json holds before anything has happened."""
    return {"helper": {}, "group": None, "processes": [], "ended": None, "code": None, "stopping": False, "stopped": False, "stuck": [],
            "problem": "", "docker": None, **known}


def claim(folder, state):
    """Write the first state.json. False when there is one. So either the helper starts the command, or the app has given up on
    the helper (terminals.py), however slow it is, and never both."""
    fresh = folder / f"claim.{os.getpid()}"
    runs.save_private(fresh, state)
    try:
        os.link(fresh, folder / "state.json")
        return True
    except FileExistsError:
        return False
    finally:
        fresh.unlink()


class Keeper:
    def __init__(self, folder):
        self.folder = folder
        self.about = json.loads((folder / "about.json").read_text())
        self.asked = False  # to stop. Set by a signal, which must not take a lock
        self.stop_requested = False  # also applies to orphans discovered after the first Stop
        self.over = False   # whether the command's own process has ended
        self.docker = None  # the compose.Watch, once it knows which containers there were before
        self.lock = threading.RLock()  # around state, which two threads change
        self.wake = threading.Event()  # to ask Docker now
        me = os.getpid()
        self.state = beginning(helper={"pid": me, "started": jobs.terminal_start(me)})

    def save(self, **changed):
        with self.lock:
            if any(self.state[k] != v for k, v in changed.items()):
                self.state.update(changed)
                self._write()

    def _write(self):
        try:
            runs.save_private(self.folder / "state.json", self.state)
        except OSError:
            pass  # a full disk, say. The command goes on

    def run(self):
        if not self.state["helper"]["started"]:
            raise OSError("Couldn't identify the command's helper")
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "asked", True))
        for other in (signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):  # a handler, so the command itself starts with the usual ones
            signal.signal(other, lambda *_: None)
        if not claim(self.folder, self.state):  # from here on it can be asked to stop
            print("baton: this was started or given up already.", file=sys.stderr)
            return 2
        command, argv, pause = self.about["command"], self.about.get("argv"), None
        try:
            log = Log(self.folder)
            env = environment()
            for name in self.about.get("arguments", []):
                env["BATON_ARG_" + name.upper()] = self.about["values"][name]
            if argv is None:
                pause = compose.pause(command, os.path.basename(shell("")[0]))
            with tempfile.TemporaryFile(dir=self.folder) as file:  # without a name, so it's gone once nothing has it open
                run = quietly(pause.command if pause else command, file, self.folder) if argv is None else program(argv)
                self.proc = subprocess.Popen(run, cwd=os.path.expanduser(self.about["folder"]), env=env,
                                             umask=int(os.environ.get("BATON_USER_UMASK") or "0o22", 8), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, bufsize=0, start_new_session=True,
                                             pass_fds=() if argv is not None else (file.fileno(), *([pause.shells.fileno()] if pause else [])))
        except (OSError, ValueError) as e:
            self.save(ended=time.time(), problem=f"{e.strerror}: {e.filename}" if getattr(e, "filename", None) else str(e))
            return 1
        self.family = Family(self.proc.pid, child=self.proc)
        self.ending = Ending(self.proc.pid)
        self.family.look(sure=True)
        self.save(group=self.proc.pid, processes=self.family.listed(), docker=pause and {
            "line": "Running", "note": "", "failed": False, "ready": False, "detached": pause.up.detached, "on": False, "active": False})
        reader = threading.Thread(target=self.read, args=(log,), daemon=True)
        reader.start()
        if pause:
            threading.Thread(target=self.follow, args=(pause,), daemon=True).start()
        self.mind(lambda: not self.has_ended())
        ended = time.time()
        if pause:
            pause.give_up()
        reader.join(1)  # its last words first, unless something it started holds on to the output
        lost = reader.is_alive() and self.find_lost()
        self.note_ending(ended)
        while True:
            if lost and self.stop_requested:
                self.asked = True  # Stop was meant for these too
            self.mind(lambda: self.family.known or self.following())  # also what left the group: Stop has to reach that too
            reader.join(1)
            lost = reader.is_alive() and self.find_lost()
            if not lost:
                break
            self.save(processes=self.family.listed())
        self.save(processes=[])
        reader.join()  # one that can't be found may still print, and would be ended by a closed pipe
        return 0

    def find_lost(self):
        """Something still holds the command's output, which only what it started can. Add the ones that left the group and lost their
        parent before any look saw them. True if there were any."""
        try:
            before = jobs.processes()
            pids = holders(self.proc.stdout.fileno())
            now = jobs.processes()
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        # the same one before and after, so the number wasn't given to another program in between
        lost = {pid: now[pid]["started"] for pid in pids if pid in now and before.get(pid, {}).get("started") == now[pid]["started"]
                and self.family.known.get(pid) != now[pid]["started"]}
        self.family.known.update(lost)
        self.family.look(table=now)
        return bool(lost)

    def note_ending(self, ended):
        code = self.proc.returncode
        with self.lock:
            docker = self.state["docker"]
            if docker:
                background = docker["detached"] and code == 0  # its containers go on without it
                if not (background and docker["on"] and not self.state["stopped"]):
                    if docker["failed"] and not self.state["stopped"]:
                        docker = dict(docker, note=f"{docker['line']}.")  # the card's line is about the command now
                    docker = dict(docker, on=False, failed=False, ready=False, line=compose.UNCHECKED if background else "")
            self.save(ended=ended, code=code, stopping=False, processes=self.family.listed(), docker=docker)
        self.wake.set()

    def following(self):
        return bool(self.state["docker"] and self.state["docker"]["on"])

    def follow(self, pause):
        """In a thread of its own, since Docker can be slow to answer: say how the containers are, for as long as that matters."""
        watch = self.docker = pause.before()
        with self.lock:
            if watch and not self.state["ended"] and not self.state["stopped"]:
                self.save(docker=dict(self.state["docker"], on=True, line=watch.line))
        pause.go()  # only now, so that neither its first words nor a quick ending is missed
        while self.following():
            if not self.state["stopping"]:
                exited = bool(self.state["ended"])
                on = watch.check(exited)
                with self.lock:
                    if exited != bool(self.state["ended"]):
                        continue  # it ended just now, so look again with that in mind
                    if self.following() and not self.state["stopping"]:
                        self.save(docker=dict(self.state["docker"], line=watch.line, failed=watch.failed, ready=watch.ready, on=on,
                                              active=watch.active),
                                  ended=self.state["ended"] if on else time.time())
            self.wake.wait(ASK if watch.confirmed is None else ASK_READY)
            self.wake.clear()

    def mind(self, going):
        """Until it's no longer going: stop it when asked, and note its processes now and then."""
        look = time.monotonic() + LOOK
        while going():
            if self.asked:
                self.stop()
            elif time.monotonic() >= look:
                self.family.look(sure=not self.over)  # until its ending is taken, the number stays the command's
                self.save(processes=self.family.listed())
                look = time.monotonic() + LOOK
            time.sleep(0.1)

    def has_ended(self):
        """Whether the command's own process has. What it leaves in its group is noted first, while the number is still the group's."""
        if not self.over and self.ending():
            for _ in range(5):
                self.family.look(sure=True)
                if self.family.fresh:
                    break
                time.sleep(0.2)
            self.family.child = None
            self.proc.wait()  # takes its ending, and lets go of the number
            self.family.forget(self.proc.pid)
            self.over = True
        return self.over

    def stop(self):
        self.stop_requested = True
        self.save(stopping=True, stopped=self.state["stopped"] or not self.has_ended(), stuck=[])  # one that had ended by itself wasn't stopped
        if self.docker:
            self.docker.stop()  # before the Ctrl+C, which Docker may read as "force" when it gets two
        gone = self.family.stop(WAIT if "argv" in self.about else wait_for(self.about["command"]), self.has_ended)
        changed = self.stop_containers() if self.docker else {}
        self.asked = False  # only now, so a second press doesn't send a second Ctrl+C
        self.save(stopping=self.over and not self.state["ended"],  # its ending is noted in a moment
                  processes=self.family.listed(), stuck=[] if gone else sorted(self.family.known), **changed)

    def stop_containers(self):
        """The containers that are still there once the command is gone. Returns what that changes in state."""
        stopped, docker = self.docker.stop(), dict(self.state["docker"], note="")
        if not stopped:
            docker["note"] = "Docker didn't confirm that the containers stopped. Some may still be running."
        elif self.docker.kept:
            docker["note"] = f"Still running, because this command didn't start them: {', '.join(self.docker.kept)}."
        if not (self.state["ended"] and docker["on"]):
            return {"docker": docker}
        if stopped:
            return {"docker": dict(docker, on=False), "stopped": True, "ended": time.time()}
        if not self.docker.answers():  # so that the card can be closed
            docker.update(on=False, line=compose.UNCHECKED, failed=False, ready=False)
        return {"docker": docker}

    def read(self, log):
        while True:
            try:
                data = self.proc.stdout.read(65536)
            except OSError:
                return
            if not data:
                return
            try:
                log.write(data)
            except OSError:
                pass  # the card was closed, or the disk is full: the command must not wait for it
            if self.docker:
                self.docker.output(data)


def main(terminal):
    if os.environ.get("BATON_WORKER"):
        print("baton: a worker can't start your saved commands.", file=sys.stderr)
        return 2
    os.umask(0o077)
    folder = runs.home() / "terminals" / terminal
    if (folder / "state.json").exists():
        print("baton: this was started already.", file=sys.stderr)
        return 2
    return Keeper(folder).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
