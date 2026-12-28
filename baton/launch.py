"""Starting `baton app` so that there's only ever one, opening its page, and turning the background start on and off.

The running app holds a lock on ~/.baton/app/lock and writes in that file who and where it is. Another `baton app` finds
it there and only opens the page.
"""
import fcntl
import json
import os
import shutil
import subprocess
import threading
import time
import webbrowser

from . import app, background, jobs, runs, signin

STARTING = 15  # seconds another baton may take to start
WRITING = threading.Lock()


def read_lock(lock):
    """What the running app wrote about itself, or {} while it's just starting."""
    try:
        lock.seek(0)
        info = json.loads(lock.read())
        return info if isinstance(info, dict) and jobs.alive(info) else {}
    except (OSError, ValueError):
        return {}


def running():
    """The same, or None when no app is running."""
    try:
        with open(signin.folder() / "lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                return read_lock(lock)
    except FileNotFoundError:
        return None


def take_lock(patient, told):
    """(the lock, None), or (None, what the app that has it says). A patient one waits its turn, until told to end."""
    kept = os.environ.pop("BATON_APP_LOCK", None)
    if kept:  # this is a restart, which never let go of it
        os.set_inheritable(int(kept), False)
        return os.fdopen(int(kept), "r+"), None
    lock, until = open(signin.folder() / "lock", "a+"), time.time() + STARTING
    while not told["end"]:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock, None
        except BlockingIOError:
            info = {} if patient else read_lock(lock)
            if info or (not patient and time.time() > until):
                lock.close()
                return None, info
        time.sleep(0.5 if patient else 0.1)
    lock.close()
    return None, {}


def write_lock(lock, **info):
    with WRITING:
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps(dict(info, pid=os.getpid(), started=runs.started_at(os.getpid()))))
        lock.flush()


def open_page(port):
    """Open the page signed in, with a code that's good for once. True if a browser took it."""
    address = f"http://127.0.0.1:{port}/?code={signin.new_code()}"
    if webbrowser.open(address):
        return True
    print(f"baton: couldn't open a browser. Open this yourself within a minute; it works once:\n{address}", flush=True)
    return False


def join(info):
    """Another one is running: open its page, or say why there's none."""
    if info.get("waiting"):
        print(f"baton: {info['waiting']}")
        return 1
    if info and "port" not in info:
        print("baton: an older version of the app is still running in another window. Press Ctrl-C there, then run `baton app` again.\n"
              "Jobs keep running meanwhile.")
        return 1
    if not info:
        print("baton: the app is just starting in another window. Try again in a moment.")
        return 1
    if open_page(info["port"]):
        print("baton: the app is already running, so its page was opened.")
    return 0


def start(project):
    """`baton app`: open the running one, wake the background one, or be the one."""
    if "BATON_APP_LOCK" in os.environ:
        return app.serve(project)  # it is the running one, restarted with new code
    info = running()
    if not info and background.is_on():
        try:
            if info is None:
                background.wake()
        except background.Problem as e:
            print(f"baton: {e}")
            return 1
        info = wait_for(lambda i: i and ("port" in i or i.get("waiting")))
        if isinstance(info, str):
            print(f"baton: the app couldn't start in the background. {info}")
            return 1
    return join(info) if info else app.serve(project)


def wait_for(ready):
    """What the background app says, once that's ready. A text is why it isn't."""
    until, asked = time.time() + background.ASKING, False
    began = time.time()
    while time.time() < until:
        info, trouble = running(), background.trouble()
        if trouble:
            return trouble
        if ready(info):
            return info
        if not asked and time.time() - began > 4:
            asked = True
            print(f"Waiting for it to start. If macOS asks whether “{background.program()}” may use a folder, choose Allow.", flush=True)
        time.sleep(0.2)
    return f"It didn't start within {background.ASKING} seconds. The end of its log, {background.log_file()}:\n{log_end()}"


def log_end():
    try:
        return "\n".join("  " + line for line in background.log_file().read_text(errors="replace").splitlines()[-8:]) or "  (empty)"
    except OSError:
        return "  (there's no log yet)"


def switch(what):
    try:
        return {"on": turn_on, "off": turn_off, "status": status}[what]()
    except background.Problem as e:
        print(f"baton: {e}")
        return 1


def turn_on():
    already, now = background.is_on(), background.turn_on()
    print("baton: it " + ("already starts" if already else "now starts") + " when you log in, and again if it crashes.")
    if not now:
        print("Your new settings count from the next time you log in. For right now: `baton app --background off`, then `on`.")
    print("It uses these programs, with the logins they already have:\n" + "\n".join(background.programs()))
    seen = running()
    if seen and not seen.get("background"):
        print("The app still runs in a Terminal window. Press Ctrl-C there, and the background one takes over by itself.")
        return 0
    if already and seen is None:
        background.wake()
    info = wait_for(lambda i: i and (i.get("waiting") or not i.get("background") or "access" in i))
    if isinstance(info, str):
        print(info)
        return 1
    return said(info)


def said(info):
    if info.get("waiting"):
        print(f"It's waiting: {info['waiting']}")
        return 1
    print(f"Running now{' in the background' if info.get('background') else ' in a Terminal window'} (process {info.get('pid')})"
          + (f": http://127.0.0.1:{info['port']}/" if "port" in info else "") + ". `baton app` opens it.")
    access = info.get("access")
    if "access" in info and not access:
        print("There's no project yet, so nothing was checked. Once you've picked one, the page says so if macOS keeps baton out of it.")
    if access:
        print(access["problem"] or f"Checked from there: workers can read and write {access['project']}.")
    return 1 if access and access["problem"] else 0


def turn_off():
    was = background.turn_off()
    print("baton: it no longer starts when you log in, and the background one is stopped. Jobs keep running." if was else
          "baton: it was off already.")
    return 0


def status():
    if not background.launchctl():
        print("baton: starting when you log in works on a Mac only. Elsewhere, leave `baton app` running in a terminal.")
        return 0
    on, info = background.is_on(), running()
    print(f"baton: start when you log in is {'on' if on else 'off'}.")
    if on:
        print("It uses these programs:\n" + "\n".join(background.programs()) + f"\nIts log: {background.log_file()}")
    trouble = background.trouble() if on else None
    if trouble:
        print(trouble)
    elif on and not background.loaded():
        print("macOS hasn't loaded it. Look in System Settings > General > Login Items & Extensions, under “Allow in the Background”.")
    if info is None:
        print("Not running now. `baton app` starts it.")
    else:
        said(info) if info else print("It's just starting.")
    return 0


def sign_out():
    signin.sign_out()
    print("baton: signed out in every browser. Run `baton app` to sign in again.")
    return 0


def port_user(port):
    """Who has a port, as 'node (process 123)', as far as this Mac says."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    said = {line[0]: line[1:] for line in reversed(out.splitlines()) if line}
    return f"{said['c']} (process {said['p']})" if "c" in said and "p" in said else "another program"
