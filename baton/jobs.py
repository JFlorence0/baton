"""Background jobs: starting baton detached, and stopping a run with its worker.

Stopping only ever touches processes baton started itself. Each one's number is saved with the time it started,
and both have to match right before a signal is sent, so another program that was given the same number is safe.
"""
import ctypes
import json
import os
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

from . import changes, config, footprint, measurements, runs

BATON_GRACE = 25   # seconds for baton to stop its worker, save and go
WORKER_GRACE = 5   # seconds for a worker to end by itself before it's killed


def folder():
    where = runs.home() / "jobs"
    where.mkdir(parents=True, exist_ok=True)
    return where


def spawn(argv, job, cwd=None, *, timing=None):
    """Start this baton again with argv, detached: its own session, so nothing that ends the caller ends it."""
    where = folder()
    (where / f"{job}.exit").unlink(missing_ok=True)
    command = [sys.executable, str(config.BATON_DIR / "bin" / "baton")] + argv
    env = dict(os.environ, BATON_JOB=job, BATON_RUN_ID=job)
    env["BATON_TIMING"] = json.dumps(dict(timing or measurements.submission(), dispatched=measurements.now()))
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
    if isinstance(pid, int) and isinstance(started, str) and started.startswith(("mac:", "linux:")):
        return terminal_start(pid) == started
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
    if att.get("local_session"):
        if att.get("exit_confirmed"):
            return False
        found = False
        for how, grace in ((signal.SIGTERM, WORKER_GRACE), (signal.SIGKILL, 5)):
            until = time.monotonic() + grace
            sent = set()
            while True:
                try:
                    remaining = local_tree(att)
                except OSError:
                    att["exit_confirmed"] = False
                    return found
                if not remaining:
                    att["exit_confirmed"] = True
                    return found
                found = True
                for pid, started in remaining.items():
                    if (pid, started) not in sent and signal_process(pid, started, how):
                        sent.add((pid, started))
                if time.monotonic() >= until:
                    break
                time.sleep(.05)
        att["exit_confirmed"] = False
        return found
    process = {"pid": att.get("pid"), "started": att.get("pid_started")}
    if not alive(process):
        return False
    below = _below(process["pid"])
    _end([process], WORKER_GRACE)
    _end([p for p in below if alive(p)], 2)  # what it left behind, like a test server
    return True


def local_tree(att):
    """A local runner is always a new session leader. Follow descendants
    across group changes and rescan its private group after the leader exits.
    Never signal a recycled PID or its new group.
    """
    pid = att["pid"]
    table = processes()
    if pid in table and table[pid]["started"] != att["local_session"]:
        raise OSError("The local runner's process number was reused")
    known = {p["pid"]: p["started"] for p in att.get("descendants", [])}
    found = {n: p["started"] for n, p in table.items()
             if p["group"] == pid or known.get(n) == p["started"] or n == pid}
    while True:
        children = {n: p["started"] for n, p in table.items() if p["parent"] in found and n not in found}
        if not children:
            break
        found.update(children)
    known.update(found)
    known.pop(pid, None)
    if known:
        att["descendants"] = [dict(pid=n, started=start) for n, start in known.items()]
    return found


def local_gone(att):
    if att.get("exit_confirmed"):
        return True
    try:
        return not local_tree(att)
    except OSError:
        return False


def stop_reviewer(state):
    """Stop the reviewer of a run, or a test baton runs for it itself, if one is going. True if it was."""
    reviews = [*(state.get("reviews") or []), state.get("trial_review") or {}, state.get("shadow_process") or {}, state.get("check_process") or {}]
    return any([stop_worker(r) for r in reviews if r.get("state") == "running"])


def _table():
    """[(number, its parent's, its group's)] of every process there is."""
    listed = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, check=True).stdout
    rows = [row.split() for row in listed.splitlines()]
    return [tuple(map(int, row)) for row in rows if len(row) == 3]


# Terminal helpers need finer identities than ps lstart (whole seconds). Keep ordinary job records unchanged.
if sys.platform == "darwin":
    _proc = ctypes.CDLL("/usr/lib/libproc.dylib")
    _proc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    # proc_bsdinfo (136 bytes) followed by proc_uniqidentifierinfo (56 bytes).
    # Skip flags, exit status, credentials, names, tty, executable UUID and reserved fields.
    _bsd_unique = struct.Struct("=4xI4xII80xI16xQQ 16xQQI20x")


def _linux_boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _mac_process(pid):
    # PROC_PIDT_BSDINFOWITHUNIQID (18) returns proc_bsdinfo followed by proc_uniqidentifierinfo.
    # The unique IDs survive exec and reparenting. The version for signalling changes on exec.
    data = ctypes.create_string_buffer(_bsd_unique.size)
    if _proc.proc_pidinfo(pid, 18, 0, data, len(data)) != len(data):
        return {}
    status, number, parent, group, seconds, micros, unique, original_parent, version = _bsd_unique.unpack(data)
    if number != pid or status == 5 or not unique or not version:
        return {}
    return {"parent": parent, "group": group, "started": f"mac:{seconds}.{micros:06d}:{unique}",
            "unique": unique, "original_parent": original_parent, "version": version}


def _process(pid, boot=None):
    if sys.platform == "darwin":
        return _mac_process(pid)
    # /proc/<pid>/stat fields 3 onwards (the name can contain spaces and parentheses).
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return {}
    if not fields or fields[0] in (b"Z", b"X"):
        return {}
    return {"parent": int(fields[1]), "group": int(fields[2]), "started": f"linux:{boot or _linux_boot()}:{int(fields[19])}"}


def terminal_start(pid):
    return _process(pid).get("started", "")


def processes():
    """One process list for all terminal cards. Leave out zombies and refuse a truncated list."""
    boot = None
    if sys.platform == "darwin":
        size = _proc.proc_listallpids(None, 0) + 128
        pids = (ctypes.c_int * size)()
        count = _proc.proc_listallpids(pids, ctypes.sizeof(pids))
        if not 0 < count < size:
            raise OSError("Incomplete process list")
        numbers = pids[:count]
    else:
        boot = _linux_boot()
        numbers = (int(name) for name in os.listdir("/proc") if name.isdigit())
    found = {pid: p for pid in numbers if pid > 0 and (p := _process(pid, boot))}
    if os.getpid() not in found:
        raise OSError("Couldn't identify running programs")
    return found


def signal_process(pid, started, how):
    """Check again, then have the kernel check at delivery too. Never fall back to kill on a bare number."""
    if not started or pid <= 1:
        return False
    try:
        if sys.platform == "darwin":
            current = _mac_process(pid)
            if current.get("started") != started or not hasattr(_proc, "proc_signal_with_audittoken"):
                return False
            # proc_signal_with_audittoken checks the PID and PID version (audit_token_t words 5 and 7).
            token = (ctypes.c_uint32 * 8)(0, 0, 0, 0, 0, pid, 0, current["version"])
            return _proc.proc_signal_with_audittoken(token, how) == 0
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            fd = os.pidfd_open(pid)
            try:
                if terminal_start(pid) == started:
                    signal.pidfd_send_signal(fd, how)
                    return True
            finally:
                os.close(fd)
    except OSError:
        pass  # it ended in between, or the kernel can't confirm the target
    return False


def _below(pid):
    """Every process this one started, and what those started, each with its start time."""
    children = {}
    for child, parent, _ in _table():
        children.setdefault(parent, []).append(child)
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
        until = time.monotonic() + wait
        while time.monotonic() < until and any(alive(p) for p in processes):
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
    going = alive(process)
    worker_stopped = False
    if going:
        os.kill(process["pid"], signal.SIGTERM)
        until = time.monotonic() + BATON_GRACE
        while time.monotonic() < until and alive(process):
            time.sleep(0.1)
        if alive(process):  # it hangs, so do its work for it
            worker_stopped = stop_worker(last)
            stop_reviewer(s)
            _end([process], 1)
    else:
        going = worker_stopped = stop_worker(last)  # baton is gone already, but its worker may not be
        stop_reviewer(s)
    try:
        run = runs.Run(run.dir)
    except (OSError, ValueError):
        return True, f"stopped {run.id}."
    if run.state["status"] == "running":  # it couldn't save that itself
        from . import local_log, local_queue
        local_queue.interrupted(run.state, "stopped")
        stop_reviewer(run.state)  # one it started after the run was read above
        cut = [r for r in run.state.get("reviews") or [] if r.get("state") == "running"]
        for r in cut:
            r.update(state="cut off", ended=runs.now())
        if run.state["attempts"]:
            last = run.state["attempts"][-1]
            if last.get("local_session"):
                stop_worker(last)
                if not local_gone(last):
                    return False, f"Could not confirm that run {run.id}'s local worker stopped."
            if going:  # else it ended who knows when, and a change since then could be anyone's
                footprint.cut_off(run, run.state["attempts"][-1])
            elif last.get("under_way") and last.get("local_session"):
                last["uncertain_edits"] = list(last["under_way"])
            last.pop("under_way", None)
            if not run.state["attempts"][-1].get("outcome"):
                if worker_stopped:
                    measurements.end(run.state["attempts"][-1])
                run.state["attempts"][-1].update(outcome="interrupted", detail="stopped by you", ended=runs.now())
        from . import qwen_log, trial
        trial.interrupt_shadow(run)
        trial.interrupt_worker(run)
        if run.state["attempts"]:
            local_log.finish(run.state["attempts"][-1])
        run.state["status"], run.state["message"] = stopped(run)
        measurements.terminal(run.state, run.state["status"])
        trial.record_takeovers(run.state, run.state["status"])
        run.save()
        qwen_log.capture(run.state)
        if not cut:  # a review noted how the project was when its worker had ended, and that still holds
            footprint.end(run)
        changes.count(run)
        run.write_state()  # the count can find a file that held a secret, and its hash goes then
    if run.state["status"] != "stopped":
        return False, f"run {run.id} had just ended by itself ({run.state['status']})."
    return True, f"stopped {run.id}. `baton continue {run.id}` picks it up where it left off."


def left(run):
    """Every process of a run that is going now: its baton, its workers and reviewers, what those started, and what is still in the group of one
    that has ended. A program that left its group before the one that started it ended can't be found any more, so note first, stop
    then. "ours" is False for one that may only share the group, like the other end of a pipe in a terminal."""
    s, background = run.state, who(run.id)
    reviews = [*(s.get("reviews") or []), s.get("trial_review") or {}, s.get("shadow_process") or {}, s.get("check_process") or {}]
    own = {r.get("pid") for r in reviews} | {background.get("pid")}  # who had a process group of their own
    leaders = [{"pid": x.get("pid"), "started": x.get("pid_started")} for x in [s, *s["attempts"], *reviews]] + [background]
    leaders = {p["pid"]: p for p in leaders if isinstance(p.get("pid"), int) and p.get("started")}
    found, groups = {}, set()
    for pid, p in leaders.items():
        now = runs.started_at(pid)
        if now == p["started"]:
            found[pid] = dict(p, ours=True)
            found.update({c["pid"]: dict(c, ours=True) for c in _below(pid)})
        if now in ("", p["started"]):  # else another program has its number now, and the group is that one's
            groups.add(pid)
    for pid, _, group in _table():
        if group in groups and pid not in found:
            found[pid] = {"pid": pid, "started": runs.started_at(pid), "ours": group in own}
    return [p for pid, p in found.items() if pid != os.getpid() and p["started"]]


def stop_fully(run):
    """Stop a run, and make sure of it: (whether nothing of it is going any more, what to say). For a run that has ended too, which
    can have left something behind. Its files may only be put back after a True."""
    noted, said = left(run), f"run {run.id} isn't running."
    if run.state["status"] == "running":
        _, said = stop(run)
        try:
            if runs.Run(run.dir).state["status"] == "running":
                return False, said
        except (OSError, ValueError):
            return False, f"run {run.id} can't be read any more, so it isn't sure that it has stopped."
    else:
        until = time.monotonic() + WORKER_GRACE  # it saves that it has ended a moment before it goes
        while time.monotonic() < until and any(alive(p) for p in noted):
            time.sleep(0.1)
    noted = {(p["pid"], p["started"]): p for p in [*noted, *left(run)]}.values()
    _end([p for p in noted if p["ours"] and alive(p)], WORKER_GRACE)
    going = {p["pid"] for p in [*noted, *left(run)] if alive(p)}
    if going:
        return False, f"something that run {run.id} started is still going (process {', '.join(map(str, sorted(going)))}), so its files are left as they are."
    return True, said


def confirm_stopped(run):
    """Fail closed before the page lets dependent work proceed."""
    state = run.state
    records = [state, *state["attempts"], *(state.get("reviews") or []),
               state.get("trial_review") or {}, state.get("shadow_process") or {}, state.get("check_process") or {}]
    for record in records:
        if record.get("local_session") and not local_gone(record):
            raise ValueError("The local worker or a subprocess may still be running.")
        if record.get("pid") and not record.get("pid_started") and runs.started_at(record["pid"]):
            raise ValueError("A recorded process is still present and Baton has no saved identity for it.")
    if left(run):
        raise ValueError("A process belonging to this job is still running.")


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
