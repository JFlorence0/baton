"""Later test results. A private, atomic file per observation, independent of worker state and reports."""
import hashlib
import json
import os
import re
import secrets
import shlex
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import reader, runs, testruns

_checkouts = ContextVar("posttest_checkouts", default=None)


@contextmanager
def page_read():
    """Share one checkout per project across a request's jobs, cards and checklist."""
    token = _checkouts.set({})
    try:
        yield
    finally:
        _checkouts.reset(token)


def checkout(project):
    """Include changes to already dirty and untracked files. Unknown means informational only."""
    try:
        root = Path(project).resolve(strict=True)
        identity = root.stat()
        state = [identity.st_dev, identity.st_ino]
        repo = reader.Git.of(root)
        if repo:
            head, changes, cut = repo.status()
            if cut or not head.get("branch.oid"):
                return None
            paths = [item["path"] for item in changes]
            state.extend([head.get("branch.head"), head["branch.oid"], changes])
        else:
            paths = []

            def failed(error):
                raise error

            for base, folders, files in os.walk(root, onerror=failed):
                folders[:] = sorted(f for f in folders if f not in ("__pycache__", ".pytest_cache"))
                if ".git" in files or any(f == ".git" or Path(base, f).is_symlink() for f in folders):
                    return None
                paths.extend(str(Path(base, f).relative_to(root)) for f in sorted(files))
                if len(paths) > 20000:
                    return None
        for path in paths:
            file = root / path
            try:
                st = file.lstat()
            except FileNotFoundError:
                state.append([path, None])
                continue
            if file.is_symlink() or not file.is_file():
                return None
            state.append([path, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino])
        return hashlib.sha256(json.dumps(state).encode()).hexdigest()
    except (OSError, ValueError, reader.No):
        return None


def revision(run):
    s = run.state
    return [s.get("created"), s.get("writer_epoch"), s.get("updated"), len(s["attempts"])]


def finish_revision(run):
    """Identify the worker attempt shown in the confirmation, independent of live updates."""
    created, writer, _, attempts = revision(run)
    return [created, writer, attempts]


def save_result(run, data):
    folder = run.dir / "test-results"
    folder.mkdir(mode=0o700, exist_ok=True)
    prefix = "finish-" if data.get("finish") else ""
    runs.save_private(folder / (prefix + secrets.token_hex(16) + ".json"), data)


def finished_by_person(run):
    paths = tuple((run.dir / "test-results").glob("finish-*.json"))
    return any(r.get("finish") and not r.get("reason") for r in history(run, (paths, None)))


def report_finish(run):
    """The person's unscoped report. It supplies no evidence about a particular check or checkout."""
    if finished_by_person(run):
        return
    save_result(run, dict(job=run.id, project=run.state["project"], revision=revision(run),
                          command="", targets=[], completed=time.time(), exit=None, result={},
                          source="user", outcome="passed", finish=True))


def mark(run):
    """Old runs without observations need no checkout scan."""
    folder = run.dir / "test-results"
    paths = tuple(sorted(folder.glob("*.json")))
    if all(path.name.startswith("finish-") for path in paths):
        return paths, None
    project = run.state["project"]
    cache = _checkouts.get()
    if cache is None:
        cache = {}
    if project not in cache:
        cache[project] = checkout(project)
    return paths, cache[project]


def history(run, stamp):
    paths, current = stamp
    out = []
    for path in paths:
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict) or row.get("job") != run.id or row.get("project") != run.state["project"]:
                continue
            if (not isinstance(row.get("completed"), (int, float)) or not isinstance(row.get("command"), str)
                    or not isinstance(row.get("targets"), list) or not all(isinstance(t, str) for t in row["targets"])
                    or row.get("source") not in ("user", "baton") or row.get("outcome") not in ("passed", "failed", "unknown", "cancelled")):
                continue
            if row.get("finish"):
                if row["source"] != "user" or row["outcome"] != "passed" or row["command"] or row["targets"]:
                    continue
                if row.get("revision") != revision(run):
                    row["reason"] = "Job changed"
                out.append(row)
                continue
            if not (row["command"] or row["targets"]):
                continue
            if row.get("revision") != revision(run):
                row["reason"] = "Job changed"
            elif not current or not row.get("checkout"):
                row["reason"] = "Checkout unknown"
            elif row["checkout"] != current:
                row["reason"] = "Checkout changed"
            elif row["source"] == "baton" and row["outcome"] == "passed":
                counts = row.get("result")
                if (row.get("exit") != 0 or not isinstance(counts, dict) or type(counts.get("passed")) is not int
                        or counts["passed"] <= 0 or counts.get("broken") or counts.get("failed")):
                    row["reason"] = "Incomplete result"
            out.append(row)
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r["completed"])


def discover(args):
    """Preserve the start directory. Only a literal pattern identifies a single file."""
    start, name = ".", ""
    it = iter(args)
    for arg in it:
        if arg in ("-s", "--start-directory"):
            start = next(it, "")
        elif arg in ("-p", "--pattern"):
            name = next(it, "")
        elif arg.startswith("--pattern="):
            name = arg.split("=", 1)[1]
        elif arg not in ("-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-b", "--buffer"):
            return []
    if not start or not re.fullmatch(r"[\w-]+\.py", name):
        return []
    return [str(Path(start) / name)]


def scope(command, pattern):
    """Only a single direct runner. A shell's final exit code can hide an earlier failure."""
    if re.search(r"[;&|<>$\x60\\(){}!\n\r#]", command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if words[:1] == ["PYTHONDONTWRITEBYTECODE=1"]:
        words = words[1:]
    if words[:1] == ["npx"] and words[1:2] and words[1] in ("jest", "vitest", "mocha", "playwright"):
        words = words[1:]
    if not words or "=" in words[0] or words[0] in testruns.BEFORE or words[0].startswith("-"):
        return None
    if any(Path(w).is_absolute() or ".." in Path(w).parts for w in words[1:]):
        return None
    runner = testruns.runner(words, re.compile(pattern, re.I) if isinstance(pattern, str) else pattern)
    filters = r"(-k.+|-m.+|-t.+|--(ignore|deselect|grep|skip|collect|cwd|prefix|rootdir|testNamePattern|testPathPattern)|-C)"
    if not runner or testruns.narrowed(words) or any(re.match(filters, w) for w in words[1:]):
        return None
    kind, targets = runner
    if words[1:4] == ["-m", "unittest", "discover"]:
        kind = "unittest"
        targets = discover(words[4:])
    elif kind == "py":
        if words[1:2] == ["-m"]:
            kind, args = words[2], words[3:]
        elif Path(words[0]).name in ("pytest", "py.test"):
            kind, args = "pytest", words[1:]
        else:
            kind, args = "script", words[1:]
        if any(w.startswith("-") and w not in ("-v", "-vv", "-q", "-s", "-f", "-b", "--verbose", "--quiet") for w in args):
            return None
        targets = [str(Path(w)) for w in args if not w.startswith("-")]
        if kind == "unittest":
            targets = [t.replace(".", "/") + ".py" if re.fullmatch(r"(?:\w+\.)*test_\w+", t) else t for t in targets]
    elif kind == "js":
        kind = Path(words[0]).name
    if any(Path(t).is_absolute() or ".." in Path(t).parts or re.search(r"[*?\[\]]", t) for t in targets):
        return None
    return kind, targets


def file_of(name):
    """A unittest module.case, a pytest node, or a literal path from a worker failure."""
    file = re.split(r"::| > ", name)[0]
    if re.fullmatch(r"(?:tests\.)?test_\w+(\.\w+)+", file) and not file.endswith(".py"):
        file = file.removeprefix("tests.").split(".")[0] + ".py"
    return file.removeprefix("./")


def options(run, tests, pattern):
    """Keep the original choices available for reruns. Never merge two locations of a bare file."""
    left = run.not_run(pattern)
    checks = {item["name"]: item for item in tests["claimed"]}
    if run.state["status"] == "done":
        for name in run.state.get("check", []):
            checks.setdefault(name, {"name": name, "note": ""})
    scopes = {cmd: scope(cmd, pattern) for cmd in left + tests["commands"]}
    files = {file_of(n) for n in checks}
    # A suggestion in a different directory doesn't establish where a worker's bare failure was.
    files.update(t for cmd, item in scopes.items() if cmd in tests["commands"] and item for t in item[1])
    paths = {}
    for name in checks:
        file = file_of(name)
        matches = {p for p in files if "/" in p and Path(p).name == file}
        if "/" not in file and file.endswith(".py") and run.state.get("project"):
            root = Path(run.state["project"])
            matches.update(p for p in (file, "tests/" + file) if (root / p).is_file())
        if len(matches) > 1:
            continue
        if matches:
            file = matches.pop()
        paths[name] = file
        if re.fullmatch(r"(?:[\w-]+/)*test_[\w-]+\.py", file) and not any(s and s[1] == [file] for s in scopes.values()):
            path = Path(file)
            cmd = f"python3 -m unittest discover -s {path.parent} -p {path.name}"
            scopes[cmd] = scope(cmd, pattern)
    return checks, paths, left, scopes


def matching(command, item, paths, left, scopes):
    """Never infer coverage from prefixes, empty targets, or a count shared by several files."""
    if not item:
        return [], []
    kind, targets = item
    checks = []
    suggestions = [command] if command in left else []
    if len(targets) == 1:
        target = targets[0]
        if not target.endswith(".py") or kind in ("pytest", "unittest", "script"):
            checks = [n for n, path in paths.items() if path == target or ("::" in n and n == target)]
        for other in left:
            earlier = scopes[other]
            if other == command or not earlier or earlier[0] != kind or not testruns.covers(targets, earlier[1]):
                continue
            # covers() also treats prefixes and equal basenames as equivalent. Require a full path boundary.
            if all(t == target or (kind == "pytest" and t.startswith(target + "::")) for t in earlier[1]):
                suggestions.append(other)
    return checks, suggestions


def all_passed(found, output, some_skipped=False):
    """For a command that ended with exit code 0: whether its own words say that tests ran and passed. found is testruns.read().
    some_skipped also takes a run that skipped some of its tests, but not one that skipped them all."""
    skipped = re.search(r"^OK \([^)]*skipped=(\d+)", output, re.M)
    if skipped and not (some_skipped and int(skipped[1]) < found.get("passed", 0)):
        return False
    return bool(found.get("passed")) and not any(found.get(k) for k in ("failed", "broken", "names", "failed_files", "files")) \
        and not re.search(r"^Ran 0 tests|^FAILED\b", output, re.M)


class Observation:
    """The PTY and CLI feed this same bounded parser. No output is written to disk."""
    def __init__(self, run, command, pattern, *, cli=False, target=None):
        if runs.gone(run.state) or run.state["status"] in ("running", "needs_decision"):
            raise ValueError("Choose a job that has ended.")
        tests = testruns.result(run, pattern)
        _, paths, left, scopes = options(run, tests, pattern)
        item = scope(command, pattern)
        checks, suggestions = matching(command, item, paths, left, scopes)
        if target is not None:
            if command or not isinstance(target, str) or target not in paths:
                raise ValueError("Choose a named check from this job.")
            checks = [target]
        elif not (command in left or (checks and command in scopes) or (cli and (checks or suggestions))):
            raise ValueError("Choose a test from this job.")
        self.run, self.output, self.cut, self.cancelled = run, "", False, False
        self.data = dict(job=run.id, project=run.state["project"], revision=revision(run), command=command,
                         targets=[target] if target else item[1] if item else [], checkout=checkout(run.state["project"]))
        self.matched = bool(checks or suggestions)

    def feed(self, text):
        self.output += text
        if len(self.output) > 256000:
            self.cut = True
            self.output = self.output[-256000:]

    def finish(self, code=None, *, reported=None):
        data = self.data
        found = testruns.read(self.output.replace("\r\n", "\n")) if reported is None else {}
        result = {k: found[k] for k in ("passed", "failed", "broken", "absent", "failed_files") if k in found}
        if reported is not None:
            if reported not in ("passed", "failed") or not self.matched:
                raise ValueError("Choose a specific test and its outcome.")
            outcome = reported
        elif self.cancelled or code is None or code < 0 or code in (129, 130, 137, 143):
            outcome = "cancelled"
        elif code or any(found.get(k) for k in ("failed", "broken", "names", "failed_files", "files")):
            outcome = "failed"
        elif self.matched and not self.cut and all_passed(found, self.output):
            outcome = "passed"
        else:
            outcome = "unknown"
        data.update(completed=time.time(), exit=code, result=result, outcome=outcome, source="user" if reported else "baton")
        if not data["checkout"]:
            data["reason"] = "Checkout unknown"
        elif outcome != "cancelled" and data["checkout"] != checkout(data["project"]):
            data["reason"] = "Checkout changed during test"
        elif not self.matched:
            data["reason"] = "Coverage unclear"
        saved = runs.Run(self.run.dir)
        if runs.gone(saved.state) or saved.id != self.run.id or saved.state["project"] != data["project"]:
            raise ValueError("This job is no longer available.")
        save_result(self.run, data)
        return outcome


def view(run, tests, pattern, stamp=None):
    """Fold current, specific outcomes into a copy of the worker assessment, latest per target wins."""
    checks, paths, left, scopes = options(run, tests, pattern)
    rows = history(run, stamp if stamp is not None else mark(run))
    checked, tried = {}, {}
    for row in rows:
        if row.get("finish") or row.get("reason") or row["outcome"] not in ("passed", "failed"):
            continue
        command = row["command"]
        if not command and row["source"] == "user":  # An old job may only have the name of the check.
            names = [n for n in paths if row.get("targets") == [n]]
            suggestions = []
        else:
            item = scope(command, pattern)
            names, suggestions = matching(command, item, paths, left, scopes)
            if item and row.get("targets") != item[1]:
                names, suggestions = [], []
        if not (names or suggestions):
            row["reason"] = "Coverage unclear"
            continue
        checked.update(dict.fromkeys(names, row))
        tried.update(dict.fromkeys(suggestions, row))

    def passed(row):
        return row and row["outcome"] == "passed"

    pending = [c for c in left if not passed(tried.get(c))]
    remaining = [t for name, t in checks.items() if not passed(checked.get(name))]
    latest = [*checked.values(), *tried.values()]
    failed = list(dict.fromkeys(r["command"] or r["targets"][0] for r in latest if not passed(r)))
    actions, offered = [], set()
    for command, item in scopes.items():
        names, suggestions = matching(command, item, paths, left, scopes)
        if command not in left and not names:
            continue
        offered.update(names)
        actions.append({"command": command, "targets": item[1] if item else [], "report": bool(names or suggestions)})
    actions.extend({"command": "", "targets": [n], "report": True} for n in paths if n not in offered)
    tests = dict(tests, not_run=len(pending))
    if checks and (checked or not tests["claimed"]):
        tests.update(claimed=remaining, names=[c["name"] for c in remaining], count=len(remaining) or None,
                     state="failed" if remaining else "passed")
    if failed:
        tests.update(state="failed", commands=failed, count=None, names=[])
    elif tried and not pending and tests["state"] in ("none", "before"):
        tests["state"] = "passed"
    for row in rows:
        if not row.get("finish") and row["outcome"] in ("passed", "failed") and not row.get("reason") and row not in latest:
            row["reason"] = "Superseded"
    tests["reported"] = any(passed(r) and r["source"] == "user" for r in latest)
    return tests, pending, actions, rows, failed
