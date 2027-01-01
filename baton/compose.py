"""`docker compose ... up` in a terminal card: recognizing it, telling its containers from older ones, and stopping them gently.

Only a small part of shell syntax is recognized, and only Docker says what's running. The command's own login shell expands
the arguments and sets up the environment. A short pause in it, right before docker, hands both to the helper and waits while
that notes the containers there are. Neither the environment nor the Compose configuration, which can hold secrets, is written
to a file.
"""
import json
import math
import re
import shlex
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

GLOBAL = {"-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile",
          "--ansi", "--progress", "--parallel"}
SWITCHES = {"--compatibility", "--all-resources"}
UP = {"--scale", "--pull", "--timeout", "-t", "--wait-timeout", "--attach", "--no-attach", "--exit-code-from"}
FLAGS = {"-d", "--detach", "--wait", "--build", "--no-build", "--no-deps", "--force-recreate", "--no-recreate",
         "--always-recreate-deps", "--renew-anon-volumes", "-V", "--remove-orphans", "--abort-on-container-exit",
         "--abort-on-container-failure", "--no-color", "--no-log-prefix", "--quiet-pull", "--quiet-build",
         "--attach-dependencies", "--timestamps", "--watch", "--no-attach-dependencies"}
SERVICE = re.compile(r"[a-zA-Z0-9_.][a-zA-Z0-9_.-]*")
ASSIGN = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*=.*")
BUILDING, STARTING, UP_LINE = "Building", "Starting containers", "Docker is running"
UNCHECKED = "Finished. Baton couldn't check the containers."
MISSES = 3  # looks without an answer before it gives up on an `up -d` that has ended
ERRORS = (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError, OverflowError, RecursionError)


@dataclass
class Up:
    base: list
    services: list
    scale: dict
    detached: bool
    dependencies: bool
    build: bool


def parse(args):
    """The options that apply to checks and stop, and what up is meant to start."""
    if args[:2] == ["docker", "compose"]:
        base = args[:2]
    elif args[:1] == ["docker-compose"]:
        base = args[:1]
    else:
        return None
    services, flags, scale = [], set(), {}
    words = iter(args[len(base):])
    up = False
    for word in words:
        if not up and word == "up":
            up = True
            continue
        if up and SERVICE.fullmatch(word):
            services.append(word)
            continue
        if word in SWITCHES:
            base.append(word)
            continue
        if up and word in FLAGS:
            flags.add(word)
            continue
        option, equal, value = word.partition("=")
        if not equal and word[:2] in ("-f", "-p", "-t") and len(word) > 2:
            option, value = word[:2], word[2:]
        elif not equal:
            value = next(words, "")
        if not value or value.startswith("-"):
            return None
        if option in GLOBAL:
            base.extend([option, value])
        elif not up or option not in UP:
            return None
        elif option == "--scale":
            name, _, count = value.partition("=")
            if not SERVICE.fullmatch(name) or not re.fullmatch(r"\d{1,9}", count):
                return None
            scale[name] = int(count)
    if up:
        return Up(base, services, scale, bool(flags & {"-d", "--detach", "--wait"}), "--no-deps" not in flags, "--no-build" not in flags)


def recognize(command):
    """(the command on whole lines, where its last part begins, where docker does, its Up), or None. General shell code is never interpreted."""
    if re.search(r"'[^']*\\\n|\\\\\n", command):
        return None  # these may not be line continuations
    command = command.replace("\\\n", "").strip()
    if re.search(r"[|;<>()[\]*?{}\x60#!]|\$(?!HOME\b)|(?<!&)&(?!&)|&&&", command):
        return None
    parts = re.split(r"\s*&&\s*|[ \t]*\n\s*", command)
    try:
        for part in parts[:-1]:
            words = shlex.split(part)
            if words[:1] == ["cd"] and len(words) == 2 and not words[1].startswith("-"):
                continue
            if words[:1] == ["export"]:
                words = words[1:]
            if not words or not all(ASSIGN.fullmatch(w) for w in words):
                return None
        last = parts[-1]
        for match in re.finditer(r"(?<!\S)docker(?:-compose)?(?=\s)", last):
            if all(ASSIGN.fullmatch(w) for w in shlex.split(last[:match.start()])):
                up = parse(shlex.split(last[match.start():]))
                if up:
                    start = len(command) - len(last)
                    return command, start, start + match.start(), up
    except ValueError:
        pass
    return None


# What the login shell runs right before docker, with what `type docker` says, "--" and docker's own arguments. A private socket
# keeps the environment apart from anything the shell prints.
PAUSE = """
import json, os, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as pipe:
    end = sys.argv.index("--")
    pipe.sendall(json.dumps([os.getcwd(), dict(os.environ), sys.argv[2:end], sys.argv[end + 1:]]).encode())
    pipe.shutdown(socket.SHUT_WR)
    sys.exit(pipe.recv(1) != b"y")
"""
TYPE = {**dict.fromkeys(("zsh", "bash", "sh", "dash", "ksh"), '"$(type %s 2>&1)"'), "fish": "(type %s 2>&1)"}  # by shell. Another one gets no pause
PROGRAM = re.compile(r"docker(-compose)? is (hashed \()?/[^\n]*")  # and not an alias or a function


class Pause:
    """The command with a pause in it, and the helper's end of that. Whatever goes wrong in between, go() lets the command run."""

    def __init__(self, shell, command, start, docker, up):
        self.up = up
        self.mine, self.shells = socket.socketpair()
        wait = shlex.join([sys.executable, "-I", "-S", "-c", PAUSE, str(self.shells.fileno())])
        # The same NAME=value in front of both. Docker's own part stays as it was typed, so an alias of yours still applies
        self.command = f"{command[:docker]}{wait} {TYPE[shell] % command[docker:].split()[0]} -- {command[docker:]} && {command[start:]}"

    def before(self):
        """A Watch that knows which containers there were before, or None. Call it once the shell has started."""
        self.shells.close()
        try:
            with self.mine.makefile("rb") as data:
                cwd, env, kind, args = json.load(data)
            if not PROGRAM.fullmatch("\n".join(kind)):
                return None  # an alias or function of yours may use another Docker than the checks and Stop would
            up = parse(args)
            return up and Watch(up, cwd, env)
        except ERRORS:
            return None

    def go(self):
        try:
            self.mine.sendall(b"y")
        except OSError:
            pass  # the shell has ended, because cd failed for example
        self.mine.close()

    def give_up(self):
        """The shell has ended: don't wait for it, even if something it started still has the socket."""
        try:
            self.mine.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # it went on long ago


def pause(command, shell):
    """A Pause for a recognized up in this shell, such as "zsh", or None."""
    found = recognize(command) if shell in TYPE else None
    return Pause(shell, *found) if found else None


def seconds(duration):
    """Compose durations such as 1m30s or 500ms."""
    units = {"h": 3600, "m": 60, "s": 1, "ms": .001, "us": .000001, "µs": .000001, "ns": .000000001}
    if isinstance(duration, (int, float)):
        return duration / 1e9  # Go's time.Duration in nanoseconds
    return sum(float(n) * units[unit] for n, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|us|µs|ns|h|m|s)", duration))


def expected(up, services):
    """Include dependencies of named services, but not unrelated services in the same project."""
    todo, counts = list(up.services or services), {}
    while todo:
        name = todo.pop()
        if name in counts:
            continue
        if not SERVICE.fullmatch(name):
            raise ValueError
        service = services[name]
        replicas = service.get("deploy", {}).get("replicas", 1)
        counts[name] = int(up.scale.get(name, service.get("scale", replicas)))
        if up.dependencies:
            todo.extend(d for d in service.get("depends_on", {}) if d in services)
    return {name: n for name, n in counts.items() if n > 0}


def lasting(services):
    """The ones that are meant to keep running, so ending without an error isn't their job done. Docker has no word for a
    one-time container. These signs are what there is, and a service that others wait on to complete is always one."""
    once = {d for s in services.values() for d, how in (s.get("depends_on") or {}).items()
            if (how or {}).get("condition") == "service_completed_successfully"}
    return {name for name, s in services.items() if name not in once and (
        s.get("ports") or s.get("restart") in ("always", "unless-stopped") or s.get("healthcheck") and not s["healthcheck"].get("disable"))}


@dataclass
class Container:
    id: str
    started: str
    service: str
    name: str
    status: str
    health: str
    code: int

    @property
    def live(self):
        return self.status in ("running", "restarting", "paused")

    @property
    def coming(self):
        return self.status in ("created", "removing") or self.status == "running" and self.health == "starting"

    def failure(self):
        if self.status in ("dead", "exited", "restarting"):
            return f"{self.name} stopped with exit code {self.code}"
        if self.status != "running":
            return f"{self.name} is {self.status}"
        if self.health and self.health != "healthy":
            return f"{self.name} is {self.health}"
        return ""


class Watch:
    def __init__(self, up, cwd, env):
        self.up, self.cwd, self.env = up, cwd, env
        # With the services by name, as `up` has them: naming one turns its profile on
        services = json.loads(self.run([*up.base, "config", "--format", "json", *up.services]))["services"]
        self.counts = expected(up, services)
        if not self.counts:
            raise ValueError
        self.lasting = lasting(services)
        self.grace = {s: seconds(services[s].get("stop_grace_period", "10s")) for s in self.counts}
        self.build = up.build and any("build" in services[s] for s in self.counts)
        self.line = BUILDING if self.build else STARTING
        self.failed = self.ready = self.attached = self.active = False
        self.running, self.partial = set(), ""
        self.misses = 0        # looks in a row that Docker didn't answer
        self.confirmed = None  # the containers there were once all were ready, with the kept ones
        self.owned = None      # the numbers of those this run started, from then on. A restart doesn't make one another's
        self.kept = []         # names of the ones the last stop() left running, because this run didn't start them
        self.old = {c.id: c.started for c in self.containers().values()}

    def run(self, args, timeout=10):
        return subprocess.run(args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=True).stdout

    def containers(self):
        ids = self.run([*self.up.base, "ps", "--all", "--quiet"]).decode().split()
        if not ids:
            return {}
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", i) for i in ids):
            raise ValueError
        rows = json.loads(self.run(["docker", "inspect", "--type", "container", *ids]))
        if len(rows) != len(ids):
            raise ValueError
        found = {}
        for row in rows:
            labels, state = row["Config"]["Labels"], row["State"]
            service = labels.get("com.docker.compose.service")
            if service not in self.counts or labels.get("com.docker.compose.oneoff", "").lower() == "true":
                continue
            c = Container(row["Id"], state["StartedAt"], service, row["Name"].lstrip("/"), state["Status"],
                          (state.get("Health") or {}).get("Status", "").replace("none", ""), state["ExitCode"])
            if not c.id or not c.started or not c.name:
                raise ValueError
            found[c.id] = c
        return found

    def answers(self):
        try:
            self.containers()
        except ERRORS:
            return False
        return True

    def output(self, data):
        """Compose's own progress before attachment. Ignore later messages from the services."""
        if self.attached:
            return
        lines = (self.partial + data.decode("utf-8", "replace")).replace("\r", "\n").split("\n")
        self.partial = lines.pop()[-1024:]
        for line in lines:
            line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line).strip()
            if re.match(r"Attaching to\b", line):
                self.attached = True
                return
            match = re.fullmatch(r"(?:[✔✓]\s*)?(?:Container\s+)?([\w.-]+)\s+Running(?:\s+[\d.]+s)?", line)
            if match:
                self.running.add(match[1])

    def new(self, c):
        return self.old.get(c.id) != c.started

    def ours(self, c):
        return self.new(c) if self.owned is None else c.id in self.owned

    def done(self, c):
        """Whether it was a one-time container that ended well."""
        return c.status == "exited" and c.code == 0 and c.service not in self.lasting

    def check(self, exited=False):
        """Bring line, failed and ready up to date, and return whether to look again. exited: `up -d` ended well."""
        try:
            now = self.containers()
        except ERRORS:
            self.misses += 1
            self.active = False
            self.line, self.failed, self.ready = UNCHECKED if exited and self.confirmed is None else "Running", False, False
            return not exited or self.owned is not None or self.misses < MISSES
        self.misses = 0
        self.line, self.failed, self.ready = self._look(now, exited)
        # A watch can outlive everything Stop could act on, e.g. when only an older service remains.
        self.active = any(c.live and self.ours(c) for c in now.values())
        if not exited or any(c.live for c in now.values()):
            return True  # also when some are missing: Stop is still needed for the others
        if self.line == STARTING:  # nothing runs and nothing will start it any more
            self.line = UNCHECKED
        return False

    def _look(self, now, exited):
        if self.confirmed is not None:
            for was in self.confirmed.values():
                # by its name when another up has replaced it since
                c = now.get(was.id) or next((c for c in now.values() if c.name == was.name), None)
                problem = "" if self.done(was) else c.failure() if c else f"{was.name} is gone"
                if problem:
                    return (STARTING, False, False) if c and c.coming else (problem, True, False)
            return UP_LINE, False, True

        if any(self.new(c) for c in now.values()) or self.attached or exited:
            self.build = False
        waiting = BUILDING if self.build else STARTING, False, False
        if self.up.detached and not exited:
            return waiting
        if exited and self.owned is None:
            self.owned = {c.id for c in now.values() if self.new(c)}
        if any(sum(c.service == s for c in now.values()) != count for s, count in self.counts.items()):
            return (UNCHECKED, False, False) if exited else waiting
        if not exited and any(not self.new(c) and not (self.attached and c.name in self.running) for c in now.values()):
            return waiting
        for c in now.values():
            if c.failure() and not self.done(c) and not c.coming:
                return c.failure(), True, False
        if any(c.coming for c in now.values()):
            return waiting
        self.confirmed = now
        if self.owned is None:
            self.owned = {c.id for c in now.values() if self.new(c)}
        if not any(c.live for c in now.values()):
            return "", False, False  # one-time containers only, and all have ended well
        return UP_LINE, False, True

    def stop(self):
        """Stop the running containers this run started, and no others. Nothing is removed. False when Docker didn't do it."""
        try:
            current = [c for c in self.containers().values() if c.live]
            ours = [c for c in current if self.ours(c)]
            self.kept = sorted(c.name for c in current if c not in ours)
            if not ours:
                return True
            services = {c.service for c in ours}
            timeout = min(600, 60 + math.ceil(max(self.grace[s] for s in services)))
            # Compose stop acts on a whole service. If it has even one kept
            # replica, stop individual containers instead.
            mixed = {c.service for c in current if c not in ours}
            until = time.monotonic() + timeout
            if services - mixed:
                self.run([*self.up.base, "stop", *sorted(services - mixed)], timeout)
            if services & mixed:
                self.run(["docker", "stop", *(c.id for c in ours if c.service in mixed)], max(.1, until - time.monotonic()))
            return True
        except ERRORS:
            self.kept = []
            return False
