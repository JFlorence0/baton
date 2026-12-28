"""What the Mac's launchd starts: a copy of this file, ~/.baton/app/start.py, which then starts baton itself.

It's outside baton's own folder because macOS may not let a background program into that folder (Desktop, Documents and
Downloads are protected). Then nothing in there could say so. This can: it writes down what's wrong, and stops without
being started over and over. It also opens the log, so its size stays limited even if baton can't start at all.
"""
import json
import os
import sys
import time

LOG_MOST, LOG_KEPT = 1_000_000, 200_000  # bytes


def trim(path):
    """Keep only the end of a log that has grown too long. Whoever has it open to append carries on."""
    try:
        if os.path.getsize(path) <= LOG_MOST:
            return
        with open(path, "r+b") as f:
            f.seek(-LOG_KEPT, os.SEEK_END)
            end = f.read().partition(b"\n")[2]
            f.seek(0)
            f.truncate()
            f.write(b"(older lines were removed)\n" + end)
    except OSError:
        pass


def main(baton):
    here = os.path.dirname(os.path.abspath(__file__))
    log, trouble = os.path.join(here, "log.txt"), os.path.join(here, "trouble.json")
    trim(log)
    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(out, 1)
    os.dup2(out, 2)
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "starting", baton, flush=True)
    home = os.path.dirname(os.path.dirname(baton))
    try:
        os.listdir(home)  # macOS may ask you about this folder now, and waits here for your answer
        with open(os.path.join(home, "baton", "app.py")) as f:
            f.read(1)
    except OSError as e:
        print(f"can't start: {e}", flush=True)
        fd = os.open(trouble, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"errno": e.errno, "folder": home, "at": time.time()}, f)
        return 0  # not a crash: starting again wouldn't help
    try:
        os.unlink(trouble)
    except OSError:
        pass
    os.execv(sys.executable, [sys.executable, baton, "app", "--in-background"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
