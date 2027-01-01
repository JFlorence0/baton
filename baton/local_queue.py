"""One FIFO for the loopback Ollama service shared by Baton's jobs and chats.

Only identities live here. The budget and history belong to the run or turn.
Never hold the file lock across a provider call, a sleep or a chat lock.
"""
import contextlib
import fcntl
import json
import os
import selectors
import signal
import threading
import time

from . import jobs, measurements, runs

POLL = .1
LIMIT = "The local time limit was reached"


def owner():
    pid = os.getpid()
    started = jobs.terminal_start(pid)
    if not started:
        raise OSError("Cannot identify the local scheduler process")
    return dict(pid=pid, started=started)


@contextlib.contextmanager
def locked(name):
    folder = runs.home() / "local"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(folder / (name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / (name + ".json")
        try:
            rows = json.loads(path.read_text())
        except FileNotFoundError:
            rows = []
        before = rows.copy()
        yield rows
        if rows != before:
            runs.save_private(path, rows)


def live(row):
    return jobs.alive(row["owner"]) or bool(row.get("runner") and jobs.alive(row["runner"]))


def foreground():
    """A shadow has no ticket. It yields even to the last waiter."""
    with locked("ollama") as rows:
        return any(map(live, rows))


def budget(record):
    seconds = (record.get("routing_policy") or {}).get("local_limit_seconds")
    return seconds if type(seconds) is int and 60 <= seconds <= 3600 and seconds % 60 == 0 else None


def local(record):
    return (record.get("timing") or {}).get("local") or {}


def interrupted(record, reason="interrupted"):
    """Close a saved wait on restart. Never infer a fresh attempt from a missing process."""
    info = local(record)
    if info and "ended" not in info:
        info.update(reason=reason, ended=measurements.now())
        info.pop("position", None)
        measurements.waiting(record["timing"], None, info["ended"])


def occupied(row):
    """After a supervisor crash, a surviving child still owns the files."""
    if live(row):
        return True
    try:
        attempts = runs.Run(runs.home() / "runs" / row["id"]).state["attempts"]
    except (OSError, ValueError):
        return False
    if not attempts:
        return False
    last = attempts[-1]
    if last.get("local_session"):
        return not jobs.local_gone(last)
    return jobs.alive(dict(pid=last.get("pid"), started=last.get("pid_started")))


@contextlib.contextmanager
def writer(run, uses_local):
    """Hold the declared scope through cancellation, grading and transfer.
    Preserve existing concurrency between unrelated hosted runs.
    """
    from .chats import overlap
    s = run.state
    if s.get("plan_only"):
        yield
        return
    project = os.stat(s["project"])
    name = f"writers-{project.st_dev}-{project.st_ino}"
    row = dict(id=run.id, owner=owner(), local=uses_local)
    waited = False
    try:
        while True:
            if (run.dir / "stop").exists():
                raise KeyboardInterrupt
            with locked(name) as rows:
                rows[:] = [r for r in rows if r["id"] != run.id and occupied(r)]
                for other in rows:
                    if uses_local or other["local"]:
                        saved = runs.Run(runs.home() / "runs" / other["id"])
                        if overlap(saved.state.get("touches") or [], s.get("touches") or []):
                            break
                else:
                    rows.append(row)
                    break
            if not waited:
                print(f"baton: waiting for run {other['id']} because the jobs may change the same files.", flush=True)
                measurements.waiting(s["timing"], "files", measurements.now())
                run.write_state()
                waited = True
            time.sleep(POLL)
        if waited:
            measurements.waiting(s["timing"], None, measurements.now())
        yield
    finally:
        with locked(name) as rows:
            if row in rows:
                last = (s["attempts"] or [{}])[-1]
                if last.get("local_session") and not last.get("exit_confirmed"):
                    rows[rows.index(row)] = dict(row, owner={})
                else:
                    rows.remove(row)


class Request:
    def __init__(self, identity, record, save, cancelled, *, clock=None, sleep=None, now=None, work=None, details=None):
        """work names the kind of request, never its text, so only like ones are used to estimate how long it takes.
        details is what else to keep in the saved record."""
        self.identity, self.record, self.work, self.details = identity, record, work, details
        self.save, self.cancelled = save, cancelled
        self.clock, self.sleep, self.now = clock or time.monotonic, sleep or time.sleep, now or measurements.now
        self.ticket = dict(id=identity, owner=owner())
        self.timing = record.setdefault("timing", {"version": 1})
        self.deadline = None
        self.correction_deadline = None  # a tighter limit for the same runner, never a new ticket
        self.reason = None
        self.enqueued = False

    def remaining(self):
        return None if self.deadline is None else max(0, self.deadline - self.clock())

    def acquire(self):
        start, at = self.clock(), self.now()
        prior = local(self.record)
        limit = prior.get("limit_seconds", budget(self.record))
        if limit is not None:
            # A restart loses the live monotonic origin. Charge elapsed wall time
            # conservatively and never increase the last recorded balance.
            elapsed = at - prior.get("queued", at)
            left = min(prior.get("remaining", limit), limit - elapsed) if elapsed >= 0 else 0
            self.deadline = start + max(0, left)
        self.info = self.timing.setdefault("local", dict(version=1, id=self.identity, queued=at, limit_seconds=limit))
        self.timing.setdefault("local_ready", at)
        if self.work:
            self.info.setdefault("work", self.work)
        self.info.setdefault("after", len(self.record.get("attempts", ())))
        if self.info.get("started") is not None or self.info.get("bypass"):
            self.reason = "already_used"
            return False
        if self.details and not self.info.get("fell_back"):
            self.info.update(self.details)
        self.info.pop("ended", None)
        self.info.pop("reason", None)
        while True:
            if self.cancelled():
                self.reason = "stopped"
                return False
            with locked("ollama") as rows:
                rows[:] = filter(live, rows)
                if not self.enqueued:
                    if any(row["id"] == self.identity for row in rows):
                        self.reason = "duplicate"
                        return False
                    rows.append(self.ticket)
                    self.enqueued = True
                position = rows.index(self.ticket) + 1
            left = self.remaining()
            if left == 0:
                self.reason = "queue_expired"
                self.info["bypass"] = True
                return False
            if position != self.info.get("position"):
                self.info.update(position=position, remaining=left)
                if position > 1:
                    measurements.waiting(self.timing, "local_queue", at)
                else:
                    measurements.waiting(self.timing, None, self.now())
                self.save()
            if position == 1:
                return True
            self.sleep(min(POLL, left) if left is not None else POLL)

    def launched(self, pid, at):
        self.info.update(started=at, remaining_at_start=self.remaining())
        self.info.pop("position", None)
        runner = dict(pid=pid, started=jobs.terminal_start(pid))
        with locked("ollama") as rows:
            i = rows.index(self.ticket)
            self.ticket = rows[i] = dict(self.ticket, runner=runner)
        return runner["started"]

    def leave(self):
        if self.reason in ("already_used", "duplicate"):
            return
        if not self.reason and self.cancelled():
            self.reason = "stopped"
        if self.enqueued:
            with locked("ollama") as rows:
                if self.ticket in rows:
                    rows.remove(self.ticket)
                    if self.ticket.get("runner") and jobs.alive(self.ticket["runner"]):
                        # A supervisor that could not confirm exit cannot free the slot.
                        rows.insert(0, dict(self.ticket, owner=self.ticket["runner"]))
        if hasattr(self, "info"):
            self.info.update(ended=self.now(), reason=self.reason or "interrupted", remaining=self.remaining())
            self.info.pop("position", None)
            measurements.waiting(self.timing, None, self.info["ended"])
            self.save()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.leave()


@contextlib.contextmanager
def supervise(run, work=None, details=None):
    """Stop via the stream loop so even a signal during spawn or an event
    write cannot skip child registration, pipe draining or reconciliation."""
    stopped = threading.Event()

    def cancelled():
        return stopped.is_set() or (run.dir / "stop").exists() or runs.gone(run.state)

    with Request("run:" + run.id, run.state, run.write_state, cancelled, work=work, details=details) as request:
        if request.acquire():
            with contextlib.ExitStack() as stack:
                if threading.current_thread() is threading.main_thread():
                    for sig in (signal.SIGTERM, signal.SIGINT):
                        previous = signal.signal(sig, lambda *_: stopped.set())
                        stack.callback(signal.signal, sig, previous)
                yield request
                if cancelled():
                    request.reason = "stopped" if (run.dir / "stop").exists() else "interrupted"
                    raise KeyboardInterrupt
        elif request.reason == "queue_expired":
            yield None
        else:
            raise KeyboardInterrupt


def stream(proc, prompt, request, att):
    """Drive both pipes without a blocking readline, write or wait. Once the
    child has exited, drain all remaining events, even on cancellation."""
    data = memoryview(prompt.encode(proc.stdin.encoding))
    pending = b""
    with selectors.DefaultSelector() as poll:
        for pipe in (proc.stdin, proc.stdout):
            os.set_blocking(pipe.fileno(), False)
        poll.register(proc.stdout, selectors.EVENT_READ)
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        while True:
            done = proc.poll() is not None
            left = request.remaining()
            if request.correction_deadline is not None:
                left = min(left, max(0, request.correction_deadline - request.clock()))
            if not done and (request.cancelled() or left == 0):
                request.reason = "stopped" if request.cancelled() else "runtime_expired"
                jobs.stop_worker(att)
                done = proc.poll() is not None
                if not done:
                    att["exit_confirmed"] = False
                    request.reason = "unconfirmed"
                    break
                if proc.returncode == 0 and not request.cancelled():
                    request.reason = None  # clean exit between the poll and the signal
            if done:
                if not jobs.local_gone(att):
                    jobs.stop_worker(att)
                else:
                    att["exit_confirmed"] = True
                if not att.get("exit_confirmed"):
                    request.reason = "unconfirmed"
                ready = [(poll.get_key(proc.stdout), selectors.EVENT_READ)] if not proc.stdout.closed else []
                if not ready:
                    break
            else:
                ready = poll.select(min(POLL, left) if left is not None else POLL)
            for key, _ in ready:
                pipe = key.fileobj
                try:
                    if pipe is proc.stdin:
                        try:
                            data = data[os.write(pipe.fileno(), data):]
                        except BrokenPipeError:
                            data = b""
                        if not data:
                            poll.unregister(pipe)
                            pipe.close()
                        continue
                    block = os.read(pipe.fileno(), 65536)
                except BlockingIOError:
                    if done:
                        request.reason = "unconfirmed"
                        return
                    continue
                if not block:
                    poll.unregister(pipe)
                    pipe.close()
                    if pending:
                        yield pending.decode(errors="replace")
                    continue
                *lines, pending = (pending + block).split(b"\n")
                for line in lines:
                    yield line.decode(errors="replace") + "\n"
