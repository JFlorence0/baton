"""Whether baton's own code changed on this Mac since the app started, and whether the new code starts.

Only files here are looked at. Nothing is fetched, and nothing restarts by itself: a job may be halfway through
changing them.
"""
import hashlib
import http.client
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading

from . import config

TRIAL_SECONDS = 20
COMMAND = [sys.executable, str(config.BATON_DIR / "bin" / "baton")]


def files():
    here = config.BATON_DIR
    return sorted([*(p for kind in ("*.py", "*.html", "*.json") for p in (here / "baton").glob(kind)), here / "bin" / "baton", config.EXAMPLE,
                   *(here / "docs" / "logo").glob("baton-*")])


def fingerprint():
    """What the code is now. The same content gives the same one, so a change that's undone is no update."""
    whole = hashlib.sha256()
    for path in files():
        try:
            data = path.read_bytes()
        except OSError:
            data = b"gone"
        whole.update(f"{path.name} {len(data)}\n".encode() + data)
    return whole.hexdigest()[:16]


class Code:
    def __init__(self):
        self.running, self.now, self.seen = RUNNING, RUNNING, None

    def changed(self):
        """Asked with every look of the page, so the files are only read again when one was touched."""
        seen = []
        for path in files():
            try:
                s = path.stat()
                seen.append((path.name, s.st_mtime_ns, s.st_size))
            except OSError:
                seen.append((path.name, None, None))
        if seen != self.seen:
            self.now, self.seen = fingerprint(), seen
        return self.now != self.running


def trial():
    """Start the new code for real, with an empty home folder and a port of its own, and ask it for its page.
    Returns why it doesn't work, or None. It can't reach your chats, your jobs, your browser or a model."""
    for path in files():
        if path.suffix == ".py":
            try:
                compile(path.read_bytes(), str(path), "exec")
            except (SyntaxError, ValueError) as e:
                return f"{type(e).__name__} in {path.name}" + (f", line {e.lineno}: {e.msg}" if isinstance(e, SyntaxError) else f": {e}")
            except OSError as e:
                return f"{path.name} can't be read: {e.strerror}"
    with tempfile.TemporaryDirectory(prefix="baton-trial-") as tmp:
        env = {k: v for k, v in os.environ.items() if k not in ("BATON_LAUNCHCTL", "BATON_APP_LOCK")}
        env.update(HOME=tmp, BATON_HOME=os.path.join(tmp, "baton"), BATON_APP_PORT="0", BROWSER="true", BATON_GROK="/usr/bin/false")
        proc = subprocess.Popen([*COMMAND, *sys.argv[1:]], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", start_new_session=True)
        late = threading.Event()

        def end(how=signal.SIGKILL):
            try:
                os.killpg(proc.pid, how)
            except (ProcessLookupError, PermissionError):
                pass
        timer = threading.Timer(TRIAL_SECONDS, lambda: (late.set(), end()))
        timer.start()
        said = []
        try:
            for line in proc.stdout:
                said.append(line.strip())
                at = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
                if at:
                    c = http.client.HTTPConnection("127.0.0.1", int(at.group(1)), timeout=10)
                    c.request("GET", "/")
                    status = c.getresponse().status
                    c.close()
                    return None if status in (200, 403) else f"its page gave error {status}"
        except (OSError, http.client.HTTPException) as e:
            return f"its page didn't answer: {type(e).__name__}"
        finally:
            timer.cancel()
            end()
            proc.wait()
            proc.stdout.close()
        words = [x for x in said if x]
        return f"it didn't start within {TRIAL_SECONDS} seconds" if late.is_set() else (words or ["it ended without saying why"])[-1][:300]


RUNNING = fingerprint()  # taken while baton loads, so it's the code this process runs
