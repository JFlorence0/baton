"""Interactive shells owned by the open page. No command files, output logs or chat records.

The app holds its project lock for each operation. The PTY is nonblocking so even a command
that never reads its input can't hold up Close or a project change.
"""
import codecs
import errno
import fcntl
import os
import secrets
import signal
import struct
import subprocess
import sys
import termios
import time

from . import jobs, keeper
from .chats import No

CONTACT = 180  # seconds without a poll, even allowing for background tab throttling
CHUNK = 32768

# Acquire the controlling terminal in a fresh process. preexec_fn isn't safe in a threaded server.
# A leading dash asks for a login shell. Both stdin and stderr are the terminal.
LOGIN = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
shell = os.environ["SHELL"]
args = sys.argv[1:]
os.execv(shell, [os.path.basename(shell), "-c", args[0]] if args else ["-" + os.path.basename(shell)])
"""


def size(body):
    rows, cols = body.get("rows"), body.get("cols")
    if any(type(n) is not int or not 2 <= n <= 500 for n in (rows, cols)):
        raise No("Give the terminal's rows and columns.")
    return struct.pack("HHHH", rows, cols, 0, 0)


class Shell:
    def __init__(self, project, dimensions, command=None, observation=None):
        self.project = project
        self.observation = observation
        self.contact = time.monotonic()
        self.pending = bytearray()
        self.decode = codecs.getincrementaldecoder("utf-8")("replace")
        self.fd, slave = os.openpty()
        try:
            os.set_blocking(self.fd, False)
            self.resize(dimensions)
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", LOGIN, *([command] if command is not None else [])],
                cwd=project, start_new_session=True,
                stdin=slave, stdout=slave, stderr=slave, env=dict(keeper.environment(), TERM="vt100"),
                umask=int(os.environ.get("BATON_USER_UMASK") or "0o22", 8))
        except Exception:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)

    def resize(self, dimensions):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, dimensions)

    def exchange(self, body):
        data = body.get("input", "")
        if not isinstance(data, str):
            raise No("Send text to the terminal.")
        data = data.encode("utf-8", "replace")
        if len(data) + len(self.pending) > 65536:
            raise No("Too much input waiting. Paste less at a time.")
        self.contact = time.monotonic()
        if "rows" in body or "cols" in body:
            self.resize(size(body))
        # Check before reading so a last burst of output written just before exit isn't lost.
        exited = self.proc.poll() is not None
        self.pending.extend(data)
        if self.pending and not exited:
            try:
                written = os.write(self.fd, self.pending)
                del self.pending[:written]
            except BlockingIOError:
                pass
        out = bytearray()
        ended = False
        while len(out) < CHUNK:  # PTYs often return only a small part of what's ready
            try:
                part = os.read(self.fd, CHUNK - len(out))
            except BlockingIOError:
                ended = exited
                break
            except OSError as e:
                if e.errno != errno.EIO:  # Linux reports the other end closing this way
                    raise
                part = b""
            if not part:
                ended = True
                break
            out.extend(part)
        # The PTY may have closed just before waitpid can see the real process status.
        if self.observation and ended and self.proc.poll() is None:
            ended = False
        output = self.decode.decode(out, final=ended)
        if self.observation:
            self.observation.feed(output)
            if data:  # echoed text can look like a runner summary
                self.observation.cancelled |= b"\x03" in data
                self.observation.data["reason"] = "Interactive input"
        return {"output": output, "ended": ended, "more": len(out) == CHUNK}

    def close(self, completed=False):
        # Job control gives foreground commands their own group. Remember them before hanging up.
        family = keeper.Family(self.proc.pid, child=self.proc)
        if self.proc.returncode is None:
            family.look()
        os.close(self.fd)
        self.proc.send_signal(signal.SIGHUP)
        try:
            self.proc.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        family.forget(self.proc.pid)
        # The shell may have exited while a job was still handling the hangup.
        stopping = [(pid, started) for pid, started in family.known.items()
                    if jobs.signal_process(pid, started, signal.SIGTERM)]
        if stopping:
            time.sleep(0.2)
        for pid, started in stopping:
            jobs.signal_process(pid, started, signal.SIGKILL)
        if self.observation:
            self.observation.cancelled |= not completed
            try:
                outcome = self.observation.finish(self.proc.returncode)
                return {"outcome": outcome, "reason": self.observation.data.get("reason")}
            except (OSError, ValueError):
                return {"reason": "Couldn't save the test result."}
        return {}


class Sessions:
    def __init__(self):
        self.active = {}

    def open(self, project, body, test=False, observe=None):
        if os.environ.get("BATON_WORKER"):
            raise No("A worker can't open a terminal.")
        fields = {"project", "rows", "cols"}
        if test and observe:
            fields.add("job")
        if set(body) != (fields | {"command"} if test else fields):
            raise No("Open the terminal before sending input.")
        command = body.get("command")
        if test and (not isinstance(command, str) or not command.strip()
                     or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xd800 <= ord(c) <= 0xdfff or c in "\u2028\u2029" for c in command)
                     or len(command.encode("utf-8")) > 16000):
            raise No("Give one line of text for the test command.")
        if len(self.active) >= 8:
            raise No("Close another terminal first.")
        key = secrets.token_urlsafe(24)
        try:
            self.active[key] = Shell(project, size(body), command, observe(command) if observe else None)
        except (OSError, ValueError) as e:
            raise No(f"Couldn't open the terminal. {e}")
        return {"id": key}

    def use(self, project, body, close=False):
        key = body.get("id")
        shell = self.active.get(key) if isinstance(key, str) else None
        if not shell or shell.project != project:
            raise No("This terminal has closed.")
        if close:
            self.active.pop(key).close()
            return {}
        try:
            result = shell.exchange(body)
        except OSError:
            self.active.pop(key).close()
            raise No("Lost contact with the shell.")
        if result["ended"]:
            result.update(self.active.pop(key).close(completed=True))
        return result

    def clean(self, all_sessions=False):
        cutoff = time.monotonic() - CONTACT
        for key, shell in list(self.active.items()):
            if all_sessions or shell.contact < cutoff:
                self.active.pop(key).close()
