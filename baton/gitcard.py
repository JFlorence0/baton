"""Read the selected project's Git card from the local repository."""

import os
import stat
import threading
import time
from pathlib import Path

from .reader import GIT_BYTES, NO_GIT, WORDS, Git, No, plain

FILES, BRANCHES = 20, 10
REFRESH = 5
HEADS, REMOTES = "refs/heads/", "refs/remotes/"


def complete(repo, *args):
    output, cut = repo.run(*args)
    if cut:
        raise No("Git's answer was too long to read in full.")
    return output


def how(entry):
    if entry["kind"] == "?":
        return "untracked"
    if entry["kind"] == "u":
        return "conflict"
    return ", ".join(dict.fromkeys(WORDS.get(code, "changed") for code in entry["xy"] if code != "."))


def branches(repo, refs, current, result):
    target = refs.get(REMOTES + "origin/HEAD", "")
    if target.startswith(REMOTES + "origin/") and target in refs:
        main = target[len(REMOTES + "origin/"):]
    else:
        main = next((name for name in ("main", "master")
                     if HEADS + name in refs or REMOTES + "origin/" + name in refs), None)
        target = REMOTES + "origin/" + main if main else ""
    if main is None:
        result["why"] = "Git couldn't find a main branch to compare."
        return
    result.update(main=plain(main), more=0)
    bases = [ref for ref in (HEADS + main, target) if ref in refs]
    for ref in refs:
        if not ref.startswith(HEADS) or ref[len(HEADS):] in (main, current):
            continue
        try:
            count = int(complete(repo, "rev-list", "--count", ref, "--not", *bases))
        except No as error:
            result["why"] = str(error)
            count = None
        if count == 0:
            continue
        if len(result["branches"]) >= BRANCHES:
            result["more"] += 1
            continue
        changed = None
        if count is not None:
            try:
                base = complete(repo, "merge-base", ref, *bases).strip()
                raw = complete(repo, "diff-tree", "-r", "--name-only", "-z", "--no-commit-id",
                               "-M", "--no-ext-diff", "--no-textconv", base, ref, "--")
                changed = raw.count("\0")
            except No:
                result["why"] = "Git couldn't compare changed paths with main for every branch."
        result["branches"].append({"name": plain(ref[len(HEADS):]), "commits": count, "changed": changed})


def file_pushes(repo):
    """Read remote-tracking reflogs in the common directory, including from a linked worktree."""
    logs = repo.common / "logs"
    root = logs / "refs" / "remotes"
    if any(path.is_symlink() for path in (logs, logs / "refs", root)):
        raise No("Git's remote logs couldn't be read here.")

    def unreadable(error):
        raise error

    remaining = GIT_BYTES
    if not root.exists():
        return
    for folder, _, files in os.walk(root, onerror=unreadable):
        for name in files:
            path = Path(folder) / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise No("Git's remote logs couldn't all be read here.")
            with path.open("rb") as stream:
                for line in iter(lambda: stream.readline(remaining + 1), b""):
                    remaining -= len(line)
                    if remaining < 0:
                        raise No("Git's remote logs were too long to read in full.")
                    info, _, message = line.rstrip(b"\n").partition(b"\t")
                    if message == b"update by push":
                        stamp = info.rsplit(b" ", 2)[-2]
                        yield int(stamp), plain(path.relative_to(root).as_posix())


def table_pushes(repo):
    raw = complete(repo, "reflog", "show", "--remotes", "--date=unix", "--format=%gD%x00%gs")
    for line in raw.split("\n"):
        selector, _, message = line.partition("\0")
        if message == "update by push" and selector.startswith(REMOTES):
            ref, _, stamp = selector[len(REMOTES):].rpartition("@{")
            yield int(stamp.rstrip("}")), plain(ref)


def pushed(repo, result):
    try:
        code, raw, cut = repo.start(["config", "--get", "extensions.refstorage"])
        if code not in (0, 1) or cut:
            raise No("Git's remote log format couldn't be read.")
        entries = table_pushes(repo) if raw.strip().lower() == b"reftable" else file_pushes(repo)
        latest = max(entries, default=None)
    except No as error:
        result["why"] = str(error)
    except (OSError, ValueError, IndexError):
        result["why"] = "Git's remote logs couldn't all be read here."
    else:
        if latest is None:
            result["why"] = "No push is on record here."
        else:
            result["at"], result["what"] = latest


def unpushed(repo, refs, head, result):
    remotes = complete(repo, "remote").splitlines()
    if not remotes:
        result["why"] = "No Git remote is configured."
    elif not any(not target and any(ref.startswith(REMOTES + remote + "/") for remote in remotes)
                 for ref, target in refs.items()):
        result["why"] = "No remote branches are known locally."
    elif head is None:
        result["why"] = "Git couldn't read the current commit."
    else:
        result["count"] = int(complete(repo, "rev-list", "--count", head, "--not", "--remotes")) if head else 0


def read(project):
    data = {
        "project": project, "at": time.time(), "repo": None, "why": None,
        "branch": {"name": None, "detached": None, "commits": None},
        "uncommitted": {"count": None, "more": None, "files": [], "inner": None},
        "unpushed": {"count": None, "why": None},
        "others": {"main": None, "why": None, "branches": [], "more": None},
        "pushed": {"at": None, "what": None, "why": None},
    }
    try:
        repo = Git.of(Path(project).resolve())
        data["repo"] = repo is not None
        if repo is None:
            raise No(NO_GIT)
    except (No, OSError, RuntimeError) as error:
        why = str(error) if isinstance(error, No) else "The project folder couldn't be opened."
        data["why"] = why
        for key in ("unpushed", "others", "pushed"):
            data[key]["why"] = why
        return data

    work = data["uncommitted"]
    work["inner"] = bool(repo.prefix)
    branch = data["branch"]
    reasons = []
    head, current = None, None
    try:
        headers, entries, cut = repo.status()
        work["files"] = [{"path": plain(entry["path"]), "how": how(entry)} for entry in entries[:FILES]]
        if cut:
            reasons.append("Git's working changes were too long to count in full.")
        else:
            work.update(count=len(entries), more=max(0, len(entries) - FILES))
        current = headers.get("branch.head")
        if current:
            branch["detached"] = current == "(detached)"
            branch["name"] = None if branch["detached"] else plain(current)
        oid = headers.get("branch.oid")
        if oid == "(initial)":
            head, branch["commits"] = "", 0
        elif oid:
            head = oid
            branch["commits"] = int(complete(repo, "rev-list", "--count", head))
        else:
            reasons.append("Git couldn't read the current branch or commit.")
    except No as error:
        reasons.append(str(error))
    data["why"] = " ".join(reasons) or None

    try:
        raw = complete(repo, "for-each-ref", "--format=%(refname)%09%(symref)", HEADS, REMOTES)
        refs = dict(line.split("\t", 1) for line in raw.split("\n") if line)
    except No as error:
        for key in ("unpushed", "others"):
            data[key]["why"] = str(error)
    else:
        try:
            unpushed(repo, refs, head, data["unpushed"])
        except No as error:
            data["unpushed"]["why"] = str(error)
        branches(repo, refs, current, data["others"])
    pushed(repo, data["pushed"])
    return data


class Cache:
    """Only one Git card lookup at a time. Cool down longer after a slow lookup."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = None
        self.until = 0

    def get(self, project):
        with self.lock:
            started = time.monotonic()
            if self.data is None or self.data["project"] != project or started >= self.until:
                self.data = read(project)
                done = time.monotonic()
                self.until = done + max(REFRESH, 5 * (done - started))
            return self.data
