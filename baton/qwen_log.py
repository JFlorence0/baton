"""Private Qwen failure history. The only lock taken here is the project store's.

Read atomic history snapshots *after* acquiring it. A callback delayed behind
deletion or a newer grade never writes its own stale copy of a run or chat.
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

from . import runs

VERSION = 1
CASES = "cases.json"
MARKDOWN = "QWEN_FAILURES.md"
REPRODUCTIONS = "reproductions.json"
LESSONS = "lessons.json"
EXCLUDED = "excluded.json"
FILES = (CASES, MARKDOWN, REPRODUCTIONS, LESSONS, EXCLUDED, "store.lock")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
ID = re.compile(r"[0-9a-f]{64}")


def directory(project):
    from . import benchmark
    return runs.home() / "qwen" / benchmark.digest(str(Path(project).resolve()))


def _regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ValueError("Unsafe private file")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate private field")
    return data


class Store:
    """A pinned directory descriptor, usable only inside locked()."""

    def __init__(self, fd):
        self.fd = fd

    def check(self, name):
        if name not in FILES:
            raise ValueError("Unknown private file")
        try:
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        _regular(info)
        return True

    @contextlib.contextmanager
    def _open(self, name, create=False):
        self.check(name)
        flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_RDWR if create else os.O_RDONLY)
        fd = os.open(name, flags, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as file:
            _regular(os.fstat(fd))
            os.fchmod(fd, 0o600)
            yield file

    def read(self, name):
        if not self.check(name):
            return None
        with self._open(name) as file:
            return file.read()

    def load(self, name):
        raw = self.read(name)
        if raw is None:
            return None
        data = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
            raise ValueError("Unrecognized private record version")
        return data

    def save(self, name, data):
        if name == MARKDOWN:
            raw = data.encode("utf-8")
        elif name in (CASES, LESSONS, REPRODUCTIONS, EXCLUDED):
            raw = (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
        else:
            raise ValueError("Unknown private record")
        if self.read(name) == raw:
            return
        temp = ".writing-" + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as file:
                os.fchmod(fd, 0o600)
                file.write(raw)
                file.flush()
                os.fsync(fd)
            self.check(name)
            os.replace(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=self.fd)

    def records(self, name):
        """Reproductions by occurrence ID, lessons by lesson ID with occurrence_ids."""
        if name not in (LESSONS, REPRODUCTIONS):
            raise ValueError("Unknown records")
        data = self.load(name)
        if data is None:
            return {}
        records = data["records"]
        if not isinstance(records, dict) or not all(ID.fullmatch(k) and isinstance(v, dict) for k, v in records.items()):
            raise ValueError("Invalid private records")
        return records

    def save_records(self, name, records):
        if name not in (LESSONS, REPRODUCTIONS):
            raise ValueError("Unknown records")
        # Keep the opaque source mapping with authored work, even while a bin
        # or an unreadable history file makes the case itself unavailable.
        prior = (self.load(name) or {}).get("sources", {})
        rows = self.load(CASES)["occurrences"]
        ids = records if name == REPRODUCTIONS else {i for r in records.values() for i in r["occurrence_ids"]}
        sources = {i: rows[i]["source_id"] if i in rows else prior[i] for i in ids}
        if not all(ID.fullmatch(i) and ID.fullmatch(source) for i, source in sources.items()):
            raise ValueError("Invalid evidence reference")
        self.save(name, dict(version=VERSION, records=records, sources=sources))

    def visible_records(self, name, data):
        """Only fully supported selections, using the current reconciled snapshot."""
        rows = data["occurrences"]
        records = self.records(name)
        if name == REPRODUCTIONS:
            return {key: r for key, r in records.items() if key in rows}
        return {key: r for key, r in records.items() if r["occurrence_ids"] and
                all(i in rows for i in r["occurrence_ids"])}

    def prune(self, cleared):
        """Only positive evidence of permanent clearing can destroy authored work."""
        if not cleared:
            return
        for name in (REPRODUCTIONS, LESSONS):
            sources = (self.load(name) or {}).get("sources", {})
            removed = {i for i, source in sources.items() if source in cleared}
            if not removed:
                continue
            records = self.records(name)
            keep = {}
            for key, record in records.items():
                if name == REPRODUCTIONS:
                    if key not in removed:
                        keep[key] = record
                    continue
                support = [i for i in record["occurrence_ids"] if i not in removed]
                if support == record["occurrence_ids"]:
                    keep[key] = record
                elif support:
                    # Only the stable definition survives a change of evidence.
                    definition = {k: record[k] for k in ("lesson_id", "pattern_id", "task", "model", "action",
                                                         "version", "template_version") if k in record}
                    keep[key] = dict(definition, occurrence_ids=support, status="candidate")
            if keep != records:
                self.save_records(name, keep)


@contextlib.contextmanager
def locked(project, *, create=False, timeout=5):
    """Share this transaction with authored records. An absent log stays absent."""
    folder = directory(project)
    with contextlib.ExitStack() as stack:
        if create:
            runs.home().mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(runs.home(), DIRECTORY)
            stack.callback(os.close, fd)
            for name in ("qwen", folder.name):
                if create:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                fd = os.open(name, DIRECTORY, dir_fd=fd)
                stack.callback(os.close, fd)
                if os.fstat(fd).st_uid != os.geteuid():
                    raise ValueError("Unsafe private directory")
                os.fchmod(fd, 0o700)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        store = Store(fd)
        with store._open("store.lock", create=True) as lock:
            end = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise TimeoutError("Private log busy") from None
                    time.sleep(0.01)
            # A killed writer may have left an unpublished private copy.
            for name in os.listdir(fd):
                if re.fullmatch(r"\.writing-[0-9a-f]{32}", name):
                    _regular(os.stat(name, dir_fd=fd, follow_symlinks=False))
                    os.unlink(name, dir_fd=fd)
            # Check initialization after waiting for a concurrent first capture.
            yield store if create or store.check(CASES) else None


def _read_history(path):
    """Read atomic snapshots without following links or blocking on a pipe."""
    if path.parent.is_symlink():
        raise ValueError("Unsafe history folder")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        _regular(os.fstat(fd))
        return json.load(file)


def _snapshot(path):
    try:
        value = _read_history(path)
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _history(project, cleared):
    """Yield sources and their visibility. A chat is authoritative before mark_runs."""
    from . import deleting
    home = runs.home()
    if (home / "runs").is_symlink() or (home / "chats").is_symlink():
        raise ValueError("Unsafe history folder")
    try:
        clearing = _read_history(home / "app" / "clearing.json")
    except FileNotFoundError:
        clearing = {}
    hidden = {job for jobs in clearing.values() for job in jobs}
    cleared.update(_source(project, "worker", job) for job in hidden)
    cleared.update(_source(project, "chat", chat) for chat in clearing)
    for path in (home / "chats").glob("*.json"):
        chat = _snapshot(path)
        if chat.get("project") != project:
            continue
        key = _source(project, "chat", chat["id"])
        if chat.get("cleared"):
            cleared.add(key)
        elif chat.get("deleted") or key in cleared:
            hidden.update(deleting.owned(chat))
        else:
            yield "chat", chat, key
    for path in (home / "runs").glob("*/state.json"):
        state = _snapshot(path)
        if state.get("project") != project:
            continue
        key = _source(project, "worker", state["id"])
        if state.get("cleared"):
            cleared.add(key)
        elif key not in cleared and state["id"] not in hidden and not state.get("binned"):
            yield "worker", state, key


def _observations(project, cleared):
    from . import qwen_failures
    rows = {}
    for kind, source, key in _history(project, cleared):
        observations = (qwen_failures.observe([], [source]) if kind == "chat"
                        else qwen_failures.observe([source], []))
        for row in observations:
            rows[row["occurrence_id"]] = dict(row, source_id=key)
    return rows


def _patterns(rows):
    groups = {}
    for key, row in sorted(rows.items()):
        groups.setdefault(row["pattern_id"], []).append(key)
    return {key: dict(count=len(ids), occurrence_ids=ids) for key, ids in sorted(groups.items())}


def _show(value):
    if value is None:
        return "unknown"
    if type(value) is bool:
        return "yes" if value else "no"
    return str(value)


def render(data):
    """Render only validated observations, never arbitrary stored strings."""
    rows = data["occurrences"]
    lines = ["# Qwen failures", "", "Generated by Baton from visible history. Use `baton qwen-failures sync` to refresh.",
             "", f"{len(rows)} occurrences in {len(data['patterns'])} patterns."]
    for pattern, group in sorted(data["patterns"].items()):
        first = rows[group["occurrence_ids"][0]]
        lines.extend(["", f"## {first['task']} · {first['category']} ({group['count']})", "", f"Pattern `{pattern}`"])
        for key in group["occurrence_ids"]:
            row = rows[key]
            grade = row["grade"]
            lines.extend(["", f"### Case `{key}`", "",
                          f"- {_show(row['date'])} · {row['kind']} · {row['stop']} · check {_show(row['check'])}",
                          f"- Other signals {', '.join(row['signals']) or 'none'}",
                          f"- Grade {grade['status']} · score {_show(grade['total'])} · accepted {_show(grade['accepted'])}"
                          f" · problem {_show(grade['problem'])} · citations {_show(row['citation_check'])}",
                          f"- Local result {_show(row['local_result'])} · repair {_show(row['repair_outcome'])}"
                          f" · handoff requested {_show(row['handoff_requested'])} · hosted takeover {row['takeover']}"
                          f" · final result {_show(row['final_result'])}",
                          f"- Requested {row['requested_model']} · confirmed {_show(row['confirmed_model'])}"
                          f" · Baton {_show(row['baton_fingerprint'])} · runner {_show(row['runner_version'])}"
                          f" · verifier {_show(row['verifier_version'])} · Ollama {_show(row['ollama_version'])}"])
    return "\n".join(lines) + "\n"


def reconcile(store, project, *, repair=False, write=True):
    """Merge by occurrence ID against a complete snapshot under the project lock.

    Older supported history is included by decision. The stored policy and start
    time survive every refresh. Unknown formats must never be downgraded.
    """
    project = str(Path(project).resolve())
    try:
        saved = store.load(CASES)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        if not repair:
            raise
        saved = None
    identity = directory(project).name
    if saved is None:
        started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    else:
        if saved.get("project_id") != identity or saved.get("history") != "visible":
            raise ValueError("Incompatible private history")
        started = datetime.fromisoformat(saved["initialized_at"]).isoformat(timespec="seconds")
    cleared = set((store.load(EXCLUDED) or {}).get("jobs", []))
    rows = _observations(project, cleared)
    if not write:
        # A read can remove stale or hidden selections, never import new ones.
        rows = {k: row for k, row in rows.items() if saved["occurrences"].get(k) == row}
    data = dict(version=VERSION, project_id=identity, initialized_at=started, history="visible",
                occurrences=rows, patterns=_patterns(rows))
    if write:
        store.save(CASES, data)
        try:
            store.save(MARKDOWN, render(data))
        except Exception:
            # A previous rendering can still be useful after an interrupted
            # addition. Never leave it on display after withdrawing a case.
            if saved is None or any(key not in rows for key in saved.get("occurrences", {})):
                if store.check(MARKDOWN):
                    os.unlink(MARKDOWN, dir_fd=store.fd)
                    os.fsync(store.fd)
            raise
        finally:
            store.prune(cleared)
        if store.check(LESSONS):
            # Withdraw lessons whose visible evidence changed. The log itself is already saved.
            try:
                from . import qwen_lessons
                qwen_lessons.derive(store, project, data)
            except Exception:
                pass
    return data


def sync(project, *, initialize=False, repair=True, timeout=5):
    with locked(project, create=initialize, timeout=timeout) as store:
        if store:
            return reconcile(store, project, repair=repair)
    # If the first write failed, an explicit sync can retry initialization.
    # An old failure by itself is never the trigger. Re-read all history under
    # the lock before publishing, including any intervening deletions.
    if repair and _started_capture(str(Path(project).resolve())):
        with locked(project, create=True, timeout=timeout) as store:
            return reconcile(store, project, repair=True)


def read(project):
    with locked(project) as store:
        if store:
            return reconcile(store, project, write=False)


def _source(project, kind, source_id):
    from . import benchmark
    return benchmark.digest([VERSION, project, kind, source_id])


def before_clear_chat(chat):
    """Direct clear_chat can discard ownership before a job itself is cleared.

    Normal deletion reduces jobs first. For an orphan, keep only a one-way
    exclusion so a later import cannot rediscover it through the runs folder.
    """
    try:
        from . import deleting
        project = chat["project"]
        owned = deleting.owned(chat)
        if not owned:
            return
        orphaned = set()
        for job in owned:
            if not isinstance(job, str) or not deleting.JOB_ID.fullmatch(job):
                continue
            state = _snapshot(runs.home() / "runs" / job / "state.json")
            # An owned job may still be starting, or recovering from a
            # damaged save. Only a durable reduction can replace this marker.
            if not (state.get("id") == job and state.get("project") == project and state.get("cleared")):
                orphaned.add(_source(project, "worker", job))
        if orphaned:
            with locked(project, create=True) as store:
                prior = (store.load(EXCLUDED) or {}).get("jobs", [])
                store.save(EXCLUDED, dict(version=VERSION, jobs=sorted(orphaned.union(prior))))
    except Exception:
        pass


def refresh(project):
    """Deletion, recovery and restore never initialize a log."""
    try:
        with locked(project) as store:
            if store:
                # A truncated snapshot must not block removal of evidence.
                # Unknown versions and incompatible policies still fail closed.
                reconcile(store, project, repair=True)
    except Exception:
        pass


def launched(attempt):
    """Stamp a new local process. Selection, queueing and old saves never call this."""
    try:
        from . import qwen_failures, update
        if qwen_failures.attempt_model(attempt):
            attempt.update(qwen_log_version=VERSION, baton_fingerprint=qwen_failures._hex(update.RUNNING, 16),
                           runner_version=None, ollama_version=None)
    except Exception:
        pass  # Metadata is optional, including when this process is being updated.


def response(attempt, event):
    """Only use metadata already reported by the native runner. No version probe."""
    if not attempt.get("qwen_log_version"):
        return
    try:
        from . import qwen_failures
        model = qwen_failures.attempt_model(attempt)
        if model and qwen_failures.model_tag(event.get("model")) == model:
            attempt["model_id"] = model
            if version := qwen_failures._version(event.get("ollama_version")):
                attempt["ollama_version"] = version
            if version := qwen_failures._number(event.get("runner_version")):
                attempt["runner_version"] = version
    except Exception:
        pass  # Optional metadata must never interrupt a running answer.


def _local(record, kind):
    from . import qwen_failures
    return [a for a in qwen_failures._rows(record.get("attempts"))
            if qwen_failures.attempt_model(a) and qwen_failures._launched(a, kind)]


def _completed(local, owner):
    return any(type(a.get("qwen_log_version")) is int and a["qwen_log_version"] == VERSION and
               (a.get("outcome") not in (None, "pending") or owner.get("status") in ("interrupted", "stopped"))
               for a in local)


def _started_capture(project):
    from . import qwen_failures
    for kind, owner, _ in _history(project, set()):
        if kind == "worker":
            if not owner.get("plan_only") and _completed(_local(owner, kind), owner):
                return True
        elif any(_completed(_local(turn, kind), owner) for turn in qwen_failures._rows(owner.get("messages"))
                 if turn.get("kind") == "you"):
            return True
    return False


def capture(owner, turn=None):
    """Best effort only, after a durable save. The next save or sync can retry."""
    try:
        if owner.get("plan_only") or owner.get("deleted") or runs.gone(owner):
            return
        record = owner if turn is None else turn
        local = _local(record, "worker" if turn is None else "chat")
        if not local and not record.get("qwen_trial"):
            return
        sync(owner["project"], initialize=_completed(local, owner), repair=False, timeout=0.25)
    except Exception:
        pass


def show(args, project):
    try:
        action = args.failure_action
        data = read(project) if action == "list" else sync(project, initialize=action == "init", repair=action == "sync")
        if data is None:
            print("No private log yet. Run baton qwen-failures init or complete a Qwen attempt.")
            return 0
        print(render(data), end="")
        return 0
    except Exception:
        import sys
        print("baton: Could not read or update the private Qwen log. Check permissions and run baton qwen-failures sync.",
              file=sys.stderr)
        return 2
