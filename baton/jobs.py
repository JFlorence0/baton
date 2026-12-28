"""Background jobs: starting baton detached, and stopping a run with its worker.

Stopping only ever touches processes baton started itself. Each one's number is saved with the time it started,
and both have to match right before a signal is sent, so another program that was given the same number is safe.
"""
import json
import os
import signal
import subprocess
import sys
import time

from . import changes, config, runs

BATON_GRACE = 25   # seconds for baton to stop its worker, save and go
WORKER_GRACE = 5   # seconds for a worker to end by itself before it's killed


def folder():
    where = runs.home() / "jobs"
    where.mkdir(parents=True, exist_ok=True)
    return where


def spawn(argv, job, cwd=None):
    """Start this baton again with argv, detached: its own session, so nothing that ends the caller ends it."""
    where = folder()
    (where / f"{job}.exit").unlink(missing_ok=True)
    command = [sys.executable, str(config.BATON_DIR / "bin" / "baton")] + argv
    env = dict(os.environ, BATON_JOB=job, BATON_RUN_ID=job)
    with open(where / f"{job}.log", "w") as log:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 env=env, cwd=cwd, start_new_session=True)
    (where / f"{job}.pid").write_text(str(child.pid))
    who = {"pid": child.pid, "started": runs.started_at(child.pid), "project": str(config.find_project(cwd))}
    (where / f"{job}.who").write_text(json.dumps(who))
    return child


def who(job):
    """The process of a background job: {'pid', 'started', 'project'}, or {} when that isn't known."""
    try:
        found = json.loads((folder() / f"{job}.who").read_text())
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def alive(process):
    pid, started = process.get("pid"), process.get("started")
    return isinstance(pid, int) and bool(started) and runs.started_at(pid) == started


def outcome(job):
    """(whether the job's baton is still going, its exit code or None, what it printed)."""
    where = folder()
    try:
        code = int((where / f"{job}.exit").read_text())
    except (OSError, ValueError):
        code = None
    try:
        text = (where / f"{job}.log").read_text(errors="replace").strip()
    except OSError:
        text = ""
    return code is None and alive(who(job)), code, text


def listen_for_stop():
    """In a baton that runs a worker: end the way Ctrl-C does when asked to stop, saving everything first."""
    def stop(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # once is enough; don't cut the saving short
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)


def stop_worker(att):
    """Stop an attempt's worker and everything it started. True if it was there."""
    process = {"pid": att.get("pid"), "started": att.get("pid_started")}
    if not alive(process):
        return False
    below = _below(process["pid"])
    _end([process], WORKER_GRACE)
    _end([p for p in below if alive(p)], 2)  # what it left behind, like a test server
    return True


def _below(pid):
    """Every process this one started, and what those started, each with its start time."""
    listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    children = {}
    for row in listed.splitlines():
        parts = row.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, look = [], [pid]
    while look:
        for child in children.get(look.pop(), []):
            found.append({"pid": child, "started": runs.started_at(child)})
            look.append(child)
    return found


def _end(processes, grace):
    """Ask them to end, wait, then kill what's left."""
    for how, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        for p in processes:
            if alive(p):
                try:
                    os.kill(p["pid"], how)
                except OSError:
                    pass  # it ended in between
        until = time.time() + wait
        while time.time() < until and any(alive(p) for p in processes):
            time.sleep(0.1)


def stop(run):
    """Stop a run and its worker. Returns (whether it was stopped, what to say). `baton continue` resumes it."""
    s = run.state
    last = s["attempts"][-1] if s["attempts"] else {}
    if s["status"] != "running":
        return False, f"run {run.id} isn't running ({s['status']})."
    process = {"pid": s.get("pid"), "started": s.get("pid_started")}
    if runs.at_work(s) and not process["started"]:
        return False, (f"run {run.id} was started by an older baton that didn't note which process is its own, "
                       "so it can't be stopped safely from here. Press Ctrl-C where it runs, or let it finish.")
    (run.dir / "stop").write_text(runs.now())  # so it's saved as your doing, not a crash or a shutdown
    if alive(process):
        os.kill(process["pid"], signal.SIGTERM)
        until = time.time() + BATON_GRACE
        while time.time() < until and alive(process):
            time.sleep(0.1)
        if alive(process):  # it hangs, so do its work for it
            stop_worker(last)
            _end([process], 1)
    else:
        stop_worker(last)  # baton is gone already, but its worker may not be
    try:
        run = runs.Run(run.dir)
    except (OSError, ValueError):
        return True, f"stopped {run.id}."
    if run.state["status"] == "running":  # it couldn't save that itself
        if run.state["attempts"] and not run.state["attempts"][-1].get("outcome"):
            run.state["attempts"][-1].update(outcome="interrupted", detail="stopped by you", ended=runs.now())
        run.state["status"], run.state["message"] = stopped(run)
        run.save()
        changes.count(run)
    if run.state["status"] != "stopped":
        return False, f"run {run.id} had just ended by itself ({run.state['status']})."
    return True, f"stopped {run.id}. `baton continue {run.id}` picks it up where it left off."


def stopped(run):
    """(status, message) for a run that was cut short: 'stopped' if you asked for it with `baton stop`."""
    if (run.dir / "stop").exists():
        return "stopped", "You stopped it. `baton continue` picks it up where it left off."
    return "interrupted", "Stopped with Ctrl-C. `baton continue` picks it up."


def stop_starting(job):
    """Stop a background job that hasn't made its run yet: it's still choosing a route."""
    process = who(job)
    if not alive(process):
        return False
    _end([process], 5)
    ended = folder() / f"{job}.exit"
    if not ended.exists():  # stopped before it was listening, so it couldn't say so itself
        ended.write_text("130")
    return True
