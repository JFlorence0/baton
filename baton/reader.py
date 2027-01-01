"""The chat's only tool: a small server (MCP, over stdin and stdout) that can list, read and search the files of
one project, and look at its git without changing it. Nothing here can write a file or run a program the model
names (the only program is git, with commands fixed here), and every path is checked after links are followed, so
the chat can't read outside the project. It runs on its own: `python -I reader.py <project>`.
With `--keep-out <folder>` it also shows nothing in that folder: baton's home, when the project holds it or is in it.
With `--files-only` after the project it can only list, read and search: git would show a reviewer other jobs' work.
"""
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

READ_LINES, READ_CHARS = 600, 60000
LISTED, MATCHES = 400, 80
BIG = 2_000_000  # bytes; larger files aren't searched
SEARCH_SECONDS = 10
HIDDEN = (".git", ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*")  # not the chat's business
SHOWN = (".env.example", ".env.sample")
SKIPPED = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", "target", ".next"}  # only without git
GIT_SECONDS = 30  # for one git command
GIT_BYTES = 2_000_000  # of a list git prints
SCAN_BYTES = 40_000_000  # of history read to find hidden files under other names
CHANGED, DIFFED, BRANCHES = 300, 100, 150  # files listed, files in one diff, branches listed
COMMITS = 100
NO_GIT = "This project folder isn't in a git repository, so there's no git to look at."
# A commit as the model may name it: never an option, a range or a "commit:path"
REVISION = re.compile(r"(?!.*\.\.)[A-Za-z0-9_@][A-Za-z0-9_./@{}~^-]{0,200}")
EMAIL = re.compile(r"<?[\w.+-]+@[\w-]+(\.[\w-]+)+>?")
# Settings of a repo that could run a program or change what git does, overridden on every call
SAFE = {"core.fsmonitor": "false", "core.hooksPath": os.devnull, "core.pager": "cat", "core.quotePath": "false",
        "log.showSignature": "false", "status.submoduleSummary": "false", "diff.submodule": "short",
        "baton.safe": "1"}  # read back, to be sure these reached git

TOOLS = [
    {"name": "list_files", "description": "List the project's files under a folder (the ones git doesn't ignore).",
     "inputSchema": {"type": "object", "properties": {"folder": {"type": "string", "description": "relative to the project; leave out for all of it"}}}},
    {"name": "read_file", "description": f"Read a text file, up to {READ_LINES} lines at a time, with line numbers.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer", "description": "first line, from 1"}},
                     "required": ["path"]}},
    {"name": "search", "description": "Find lines matching a regular expression (case ignored) in the project's files.",
     "inputSchema": {"type": "object", "properties": {"pattern": {"type": "string"}, "folder": {"type": "string"}}, "required": ["pattern"]}},
    {"name": "git_status", "description": "The branch, how far ahead of or behind the remote it was at the last fetch, and which files are staged, changed or new.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "git_log", "description": "The latest commits, for the whole project or for one file or folder.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "a file or folder; leave out for all"},
                     "limit": {"type": "integer", "description": f"how many, 20 if left out, at most {COMMITS}"},
                     "skip": {"type": "integer", "description": "how many of the newest to pass over"}}}},
    {"name": "git_show", "description": "One commit: its message, the files it changed and the diff.",
     "inputSchema": {"type": "object", "properties": {"commit": {"type": "string", "description": "a hash, a branch or something like HEAD~2"},
                     "path": {"type": "string", "description": "only this file or folder"}}, "required": ["commit"]}},
    {"name": "git_diff", "description": "What is changed now but not committed: staged and not staged.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "only this file or folder"}}}},
    {"name": "git_branches", "description": "The branches, as last fetched, and the worktrees.", "inputSchema": {"type": "object", "properties": {}}},
]
for tool in TOOLS:
    tool["annotations"] = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
FILE_TOOLS = [tool for tool in TOOLS if not tool["name"].startswith("git_")]
NAMED_TOOLS = [tool for tool in FILE_TOOLS if tool["name"] == "read_file"]


@contextmanager
def directory(root, parts=()):
    """Open each directory without following links and keep the final descriptor pinned."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def named_file(project, path):
    parts = path.split("/")
    if any(not part or part.startswith(".") for part in parts) or project.inside(path) != project.root.joinpath(*parts):
        raise No("Give a literal visible file path without links.")
    with directory(project.root, parts[:-1]) as folder:
        info = os.stat(parts[-1], dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise No("Only existing regular files without links are allowed.")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as f:
            if not os.path.samestat(info, os.fstat(fd)):
                raise No("The file changed while opening it.")
            yield f
            with directory(project.root, parts[:-1]) as current:
                if not os.path.samestat(os.fstat(current), os.fstat(folder)):
                    raise No("The parent folder changed while reading the file.")
                now = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
                if not os.path.samestat(info, now) or info.st_ctime_ns != now.st_ctime_ns:
                    raise No("The file changed while reading it.")


def only_file(project, path):
    with named_file(project, path):
        pass


class No(Exception):
    """Said to the model as the tool's answer."""


def holds(folder, path):
    """Whether path is this folder or in it, however either is written: a Mac ignores capitals, so names alone can't tell."""
    folder, path = Path(folder), Path(path)
    for at in (path, *path.parents):
        try:
            if os.path.samefile(at, folder):
                return True
        except (OSError, ValueError):
            if at == folder:
                return True
    return False


class Project:
    def __init__(self, folder, keep_out=None, *, lines=READ_LINES, chars=READ_CHARS):
        self.lines, self.chars = lines, chars  # one file read, at most
        self.root = Path(folder).resolve(strict=True)
        self.keep_out = keep_out and Path(keep_out).resolve()
        self.looked = {}  # folder -> whether it's kept out, so a long list asks once for each

    def kept(self, path):
        """Whether this is in the folder that's kept out."""
        return bool(self.keep_out) and holds(self.keep_out, path)

    def kept_listed(self, path):
        """The same for a name in a list, by the folder it's in. A link that leads there is stopped when it's opened."""
        if not self.keep_out:
            return False
        folder = os.path.dirname(os.path.normpath(path))
        if folder not in self.looked:
            self.looked[folder] = self.kept(folder)
        return self.looked[folder] or self.keep_out.name.lower() == os.path.basename(path).lower() and self.kept(path)

    def repo(self):
        """This project's git, which keeps out of the same folder, or None."""
        if self.kept(self.root):
            raise No("This folder is baton's own, so it isn't shown here.")
        repo = Git.of(self.root)
        if repo:
            repo.kept = self.kept_listed
        return repo

    def inside(self, given):
        """The real path of something in the project. Links are followed first, so none can lead out of it."""
        if not isinstance(given, str) or "\0" in given:
            raise No("Give a path as text.")
        try:
            path = (self.root / (given or ".")).resolve()
            parts = path.relative_to(self.root).parts
        except (ValueError, OSError, RuntimeError):
            raise No(f"'{given}' is outside this project. You can only read files in it.")
        if any(hidden(part) for part in parts):
            raise No(f"'{given}' may hold secrets or git's own data, so it isn't shown here.")
        if self.kept(path):
            raise No(f"'{given}' is in baton's own folder, so it isn't shown here.")
        return path

    def files(self, folder):
        try:
            found = subprocess.run(["git", "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=folder,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            names = [n for n in found.stdout.decode(errors="replace").split("\0") if n] if found.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            names = None
        if names is None:
            names = []
            for at, folders, here in os.walk(folder):
                folders[:] = sorted(f for f in folders if f not in SKIPPED and not self.kept_listed(os.path.join(at, f)))
                names += [os.path.relpath(os.path.join(at, n), folder) for n in sorted(here)]
        out = []
        for name in dict.fromkeys(names):
            shown = os.path.relpath(os.path.join(folder, name), self.root)
            if not any(hidden(part) for part in Path(shown).parts) and not self.kept_listed(os.path.join(self.root, shown)):
                out.append(shown)
        return out

    def list_files(self, folder="."):
        path = self.inside(folder)
        if not path.is_dir():
            raise No(f"'{folder}' isn't a folder in this project.")
        names = self.files(path)
        if len(names) <= LISTED:
            return "\n".join(names) or "(no files)"
        counts = {}  # too many to list: how many files each folder below has
        for name in names:
            top = Path(name).relative_to(path.relative_to(self.root)).parts
            key = top[0] + ("/" if len(top) > 1 else "")
            counts[key] = counts.get(key, 0) + 1
        return f"{len(names)} files. List one of these folders to see more:\n" + "\n".join(
            f"{k}  ({n} files)" if k.endswith("/") else k for k, n in sorted(counts.items())[:LISTED])

    def read_file(self, path, start=1):
        real = self.inside(path)
        if not real.is_file():
            raise No(f"There's no file '{path}' in this project.")
        with open(real, "rb") as f:
            raw = f.read(20 * BIG)
        return self.file_lines(path, start, raw)

    def file_lines(self, path, start, raw):
        if b"\0" in raw[:8000]:
            raise No(f"'{path}' isn't text.")
        rows = raw.decode(errors="replace").splitlines()
        first = max(1, start if isinstance(start, int) else 1)
        out, size = [], 0
        for n, row in enumerate(rows[first - 1:first - 1 + self.lines], first):
            size += len(row)
            if size > self.chars:
                if not out:  # a line too long for any read: its start is all there is
                    out.append(f"{n}\t{row[:2000]}")
                break  # otherwise it's read whole next time, so none of it is skipped
            out.append(f"{n}\t{row}")
        last = first + len(out) - 1
        return "\n".join(out + ([f"({len(rows)} lines in all; ask again with start={last + 1} for more)"] if last < len(rows) else [])) or "(empty)"

    def search(self, pattern, folder="."):
        path = self.inside(folder)
        try:
            find = re.compile(pattern, re.I)
        except (re.error, TypeError) as e:
            raise No(f"That isn't a regular expression: {e}")
        found, until = [], time.time() + SEARCH_SECONDS
        for name in self.files(path) if path.is_dir() else [os.path.relpath(path, self.root)]:
            try:
                real = self.inside(name)
                if not real.is_file() or real.stat().st_size > BIG:
                    continue
                raw = real.read_bytes()
            except (No, OSError):
                continue  # a link that leads out, or a file that has just gone
            if b"\0" in raw[:8000]:
                continue
            for n, row in enumerate(raw.decode(errors="replace").splitlines(), 1):
                if find.search(row[:1000]):
                    found.append(f"{name}:{n}: {row.strip()[:200]}")
                if len(found) >= MATCHES:
                    return "\n".join(found + [f"(the first {MATCHES}; search a folder or a longer pattern for the rest)"])
                if time.time() > until:
                    return "\n".join(found + ["(stopped after 10 seconds; search a smaller folder)"])
        return "\n".join(found) or "(no matches)"

    # Git, read only
    def git_status(self):
        repo = self.repo()
        if not repo:
            return NO_GIT
        head, entries, cut = repo.status()
        entries = self.without_kept(entries)
        branch = head.get("branch.head", "?")
        out = ["Not on a branch (detached)." if branch == "(detached)" else f"On branch {branch}."]
        if head.get("branch.oid") == "(initial)":
            out.append("There are no commits yet.")
        upstream = head.get("branch.upstream")
        if not upstream:
            out.append("It follows no remote branch, so there is nothing to be ahead of or behind.")
        elif "branch.ab" not in head:
            out.append(f"It follows {upstream}, which isn't here (deleted, or never fetched).")
        else:
            ahead, behind = (abs(int(n)) for n in head["branch.ab"].split())
            out.append(f"Compared with {upstream}: {ahead} ahead, {behind} behind.")
        out.append(repo.fetched())
        if repo.prefix:
            out.append("The project is one folder of a bigger repo: only its files are listed; branch and ahead/behind are the whole repo's.")
        lists = {"Staged": [], "Changed, not staged": [], "New, not in git yet": [], "In conflict": []}
        secret = 0
        for e in entries:
            if not shown(e["path"]):
                secret += 1
                continue
            name = plain(e["path"])
            if e["kind"] == "?":
                lists["New, not in git yet"].append(name)
            elif e["kind"] == "u":
                lists["In conflict"].append(name)
            else:
                if e["old"] and shown(e["old"]):
                    name = f"{plain(e['old'])} -> {name}"
                for list_name, code in zip(("Staged", "Changed, not staged"), e["xy"]):
                    if code != ".":
                        lists[list_name].append(f"{WORDS.get(code, code)}  {name}")
        if not any(lists.values()) and not secret and not cut:
            out.append("Clean: nothing staged, changed or new.")
        room = CHANGED
        for title, names in lists.items():
            if names:
                out.append(f"\n{title} ({len(names)}{' or more' if cut else ''}):")
                out += names[:max(0, room)]
                if len(names) > room:
                    out.append(f"(cut short: {len(names) - max(0, room)} more not listed)")
                room -= len(names)
        if secret:
            out.append(f"\n{secret} hidden file{'s have' if secret > 1 else ' has'} changes too (secrets or keys; not named here).")
        if cut:
            out.append("(cut short: git listed more than can be read here)")
        return text_of(out)

    def without_kept(self, changed):
        """Changed files, leaving out those in the folder that's kept out, and the old name of one that came from it."""
        def kept(path):
            return path is not None and self.kept_listed(os.path.join(self.root, path))
        return [dict(e, old=None if kept(e["old"]) else e["old"]) for e in changed if not kept(e["path"])]

    def private_commits(self, repo, only):
        """Short hashes of commits that changed nothing of the project but files in the folder that's kept out. Their
        messages are about those files, so the log leaves them out."""
        if not self.keep_out:
            return set()
        raw, cut = repo.run("log", "--raw", "-z", "--no-renames", "--diff-merges=first-parent", "--full-diff", "--no-show-signature",
                            "--no-decorate", "--ignore-submodules=dirty", "--format=%h", "HEAD", *only, cap=SCAN_BYTES)
        if cut:
            raise No("The history here is too long to check for baton's own files, so it isn't shown.")
        kept, commit = {}, None  # commit -> whether each file it changed in the project is kept out
        rows = iter(raw.split("\0"))
        for row in rows:
            row = row.lstrip("\n")
            if row.startswith(":"):
                path = repo.inner(next(rows, ""))
                if path is not None:
                    kept.setdefault(commit, []).append(self.kept_listed(os.path.join(self.root, path)))
            elif row:
                commit = row
        return {commit for commit, each in kept.items() if all(each)}

    def git_log(self, path=None, limit=20, skip=0):
        repo = self.repo()
        if not repo:
            return NO_GIT
        name = self.tracked_name(path)
        if not repo.commit("HEAD"):
            return "There are no commits yet."
        limit = min(max(limit, 1), COMMITS) if isinstance(limit, int) else 20
        skip = min(max(skip, 0), 10**9) if isinstance(skip, int) else 0
        only = ["--", name or "."] if name or repo.prefix else []
        private = self.private_commits(repo, only)
        # the ones left out are taken from what git gives, so they're counted here, not by git
        raw, cut = repo.run("log", f"--max-count={skip + limit + 1 + len(private)}", "--no-show-signature", "--no-decorate",
                            "--date=format:%Y-%m-%d %H:%M", "--format=%h  %ad  %an: %s", "-z", "HEAD", *only)
        rows = [r for r in raw.split("\0") if r and r.split(" ", 1)[0] not in private]
        rows = [plain(EMAIL.sub("(email)", r)[:300]) for r in rows[skip:skip + limit + 1]]
        if not rows:
            return "No commits found" + (f" for '{path}'." if name else ".")
        out = rows[:limit]
        if len(rows) > limit or cut:
            out.append(f"(there are older ones; ask with skip={skip + len(out)})")
        return text_of(out)

    def git_show(self, commit, path=None):
        repo = self.repo()
        if not repo:
            return NO_GIT
        name = self.tracked_name(path)
        if not repo.commit("HEAD"):
            return "There are no commits yet."
        if not isinstance(commit, str) or not REVISION.fullmatch(commit):
            raise No("Name a commit by its hash, a branch or something like HEAD~2.")
        full = repo.commit(commit)
        if not full:
            raise No(f"There's no commit '{commit}' here.")
        parents = repo.run("log", "-1", "--no-show-signature", "--format=%P", full)[0].split()
        base = parents[0] if parents else repo.empty_tree()
        changes, cut = repo.changes(base, full)
        changes = self.without_kept(changes)
        mine =[c for c in changes if under(c["path"], name)]
        files = [c for c in mine if shown(c["path"])]
        if not mine:
            return f"That commit changed nothing in {repr(name) if name else 'this project'}."
        message = repo.run("log", "-1", "--no-show-signature", "--date=format:%Y-%m-%d %H:%M",
                           "--format=commit %h  %ad  %an%n%n%B", full)[0]
        out = [EMAIL.sub("(email)", message[:4000]).rstrip() + (" …(message cut short)" if len(message) > 4000 else "")]
        if len(parents) > 1:
            out.append("(a merge: shown against its first parent)")
        out.append(f"\nFiles changed ({len(files)}):")
        for c in files[:CHANGED]:
            old = f"{plain(c['old'])} -> " if c["old"] and shown(c["old"]) else ""
            out.append(f"{WORDS.get(c['status'], c['status'])}  {old}{plain(c['path'])}")
        if len(files) > CHANGED or cut:
            out.append("(cut short: more files changed than are listed)")
        if len(mine) > len(files):
            out.append(f"({len(mine) - len(files)} hidden files changed too; not named or shown)")
        # both ends of a rename, so the diff shows what left the old name too
        wanted = [p for c in files for p in (c["old"], c["path"]) if p and shown(p)]
        links = {p for c in files if c["link"] for p in (c["old"], c["path"])}
        out.append(repo.patch(["diff-tree", "-r", base, full], wanted, links, full))
        return text_of(out)

    def git_diff(self, path=None):
        repo = self.repo()
        if not repo:
            return NO_GIT
        name = self.tracked_name(path)
        _, entries, cut = repo.status()
        entries = self.without_kept(entries)
        base = repo.commit("HEAD") or repo.empty_tree()
        mine = [e for e in entries if shown(e["path"]) and (under(e["path"], name) or (e["old"] and under(e["old"], name)))]
        out = []
        for title, side, command in (("STAGED", 0, ["diff-index", "--cached", base]), ("NOT STAGED", 1, ["diff-files"])):
            changed = [e for e in mine if e["kind"] != "?" and (e["kind"] == "u" or e["xy"][side] != ".")]
            wanted = [p for e in changed for p in ((e["old"] if side == 0 else None), e["path"]) if p and shown(p)]
            if wanted:
                out.append(f"{title}\n" + repo.patch(command, wanted, {e["path"] for e in changed if e["link"]}))
        new = [plain(e["path"]) for e in mine if e["kind"] == "?"]
        if new:
            out.append("NEW, NOT IN GIT YET (read them with read_file):\n" + "\n".join(new[:CHANGED]) +
                       (f"\n(cut short: {len(new) - CHANGED} more)" if len(new) > CHANGED else ""))
        if cut:
            out.append("(cut short: git listed more changes than can be read here)")
        return text_of(out) or "Nothing uncommitted" + (f" in '{path}'." if name else " in the files shown here.")

    def git_branches(self):
        repo = self.repo()
        if not repo:
            return NO_GIT
        raw, cut = repo.run("for-each-ref", "--sort=-committerdate", "--format=%(HEAD)%00%(refname)%00%(objectname:short)%00"
                            "%(committerdate:short)%00%(upstream:short)%00%(upstream:track)%00%(symref)", "refs/heads", "refs/remotes")
        out = [] if repo.commit("HEAD") else ["There are no commits yet."]
        rows = [r.split("\0") for r in raw.split("\n") if r.count("\0") == 6]
        for title, start in (("Branches", "refs/heads/"), ("Remote branches, as last fetched", "refs/remotes/")):
            found = [r for r in rows if r[1].startswith(start) and not r[6]]
            if found:
                out.append(f"\n{title} ({len(found)}), newest first:")
                for head, ref, commit, date, upstream, track, _ in found[:BRANCHES]:
                    follows = f"  follows {upstream} {track or '[same]'}" if upstream else ""
                    out.append(f"{'* ' if head == '*' else '  '}{ref[len(start):]}  {commit}  {date}{follows}")
                if len(found) > BRANCHES:
                    out.append(f"(cut short: {len(found) - BRANCHES} more)")
        if cut:
            out.append("(cut short: there are more branches than can be read here)")
        trees = [dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
                 for block in repo.run("worktree", "list", "--porcelain")[0].split("\n\n") if block.startswith("worktree ")]
        if trees:
            out.append(f"\nWorktrees ({len(trees)}; only folder names are shown):")
            for t in trees[:BRANCHES]:
                folder = Path(t["worktree"])
                on = t.get("branch", "").replace("refs/heads/", "") or ("bare" if "bare" in t else "detached")
                out.append(f"  {folder.name}: {on}" + ("  (this one)" if folder.resolve() == repo.top else "") +
                           ("  (its folder is gone)" if "prunable" in t else ""))
        out.append("\n" + repo.fetched())
        return text_of(out)

    def tracked_name(self, path):
        """A path for git, which may name a file that's gone: checked like any other, then kept as written."""
        if path is None or path == "":
            return ""
        self.inside(path)
        name = os.path.normpath(path)
        if os.path.isabs(name) or name == ".." or name.startswith("../") or any(hidden(p) for p in Path(name).parts):
            raise No(f"Give '{path}' as a path from the project folder. Hidden files aren't shown.")
        return "" if name == "." else name


WORDS = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied", "T": "type changed", "U": "conflict"}


class Git:
    """The repository a project is in. Only commands written here are run, none of which writes, locks,
    goes online or runs another program."""

    @classmethod
    def of(cls, root):
        repo = cls(root)
        code, raw, _ = repo.start(["rev-parse", "--show-toplevel", "--show-prefix", "--git-common-dir"])
        rows = raw.decode(errors="surrogateescape").split("\n")
        if code or len(rows) < 3 or not rows[0]:
            return None
        repo.top, repo.prefix = Path(rows[0]).resolve(), rows[1]
        if repo.top != root and repo.top not in root.parents:  # its settings say its files are elsewhere
            return None
        repo.common = (root / rows[2]).resolve()
        code, raw, cut = repo.start(["config", "--list", "--name-only", "-z"])
        keys = set(raw.decode(errors="surrogateescape").split("\0"))
        if code or cut or "baton.safe" not in keys:
            raise No("Git's settings here can't be read or overridden (this needs git 2.31 or newer), so git isn't shown.")
        for key in keys:
            if key.startswith("filter.") and key.count(".") >= 2:  # a filter is a program git runs on files
                name = key.rsplit(".", 1)[0]
                repo.settings.update({f"{name}.clean": "", f"{name}.smudge": "", f"{name}.process": "", f"{name}.required": "false"})
        return repo

    def __init__(self, root):
        self.root, self.prefix, self.settings = root, "", dict(SAFE)
        self.kept = lambda path: False  # the chat's reader names a folder whose files are as secret as hidden ones

    def start(self, args, cap=GIT_BYTES):
        """(exit code, what it printed up to cap bytes, whether that was cut short)"""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1",
                   GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1", GIT_PAGER="cat", GIT_CONFIG_COUNT=str(len(self.settings)))
        for n, (key, value) in enumerate(self.settings.items()):
            env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
        try:
            proc = subprocess.Popen(["git", "--no-pager", "--no-optional-locks", *args], cwd=self.root, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            raise No("Git can't be run here.")
        late = threading.Event()
        timer = threading.Timer(GIT_SECONDS, lambda: (late.set(), proc.kill()))
        timer.start()
        try:
            raw = proc.stdout.read(cap + 1)
            if len(raw) > cap:
                proc.kill()
            code = proc.wait()
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()
            proc.stdout.close()
        if late.is_set():
            raise No(f"Git took more than {GIT_SECONDS} seconds, so it was stopped.")
        return (0 if len(raw) > cap else code), raw[:cap], len(raw) > cap

    def run(self, *args, cap=GIT_BYTES):
        code, raw, cut = self.start(list(args), cap)
        if code:
            raise No("Git couldn't answer that here.")  # its own words may name folders outside the project
        return raw.decode(errors="surrogateescape"), cut

    def fetched(self):
        """When this repo last went online for news, from the file a fetch or pull writes."""
        times = []
        for note in [self.common / "FETCH_HEAD", *self.common.glob("worktrees/*/FETCH_HEAD")]:
            try:
                said = note.stat()
            except OSError:
                continue
            if said.st_size:  # a fetch that failed leaves it empty
                times.append(said.st_mtime)
        if not times:
            return "Last fetched: no fetch is recorded here, so what's known of the remote may be old (from the clone or a push)."
        return f"Last fetched: {time.strftime('%Y-%m-%d %H:%M', time.localtime(max(times)))} (not checked online since; a push also updates what's known)."

    def commit(self, name):
        code, raw, _ = self.start(["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"])
        return "" if code else raw.decode().strip()

    def empty_tree(self):
        return self.run("hash-object", "-t", "tree", "--stdin")[0].strip()  # stdin is empty, and nothing is stored

    def inner(self, path):
        """A path from the top of the repo as one from the project folder, or None when it's outside."""
        return path[len(self.prefix):] if path.startswith(self.prefix) else None

    def status(self):
        """({header: value}, [{"kind", "xy", "path", "old", "link"}], whether it's cut short)"""
        raw, cut = self.run("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--renames",
                            "--ignore-submodules=dirty", "--", ".")
        rows = iter(raw.split("\0")[:-1])
        head, entries = {}, []
        for row in rows:
            kind, old, xy, link = row[:1], None, "..", False
            if kind == "#":
                key, _, value = row[2:].partition(" ")
                head[key] = value
                continue
            if kind == "?":
                path = row[2:]
            elif kind in ("1", "2", "u"):
                fields = row.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
                xy, path = fields[1], fields[-1]
                link = "120000" in fields[3:7]
                old = next(rows, None) if kind == "2" else None
            else:
                continue
            path = self.inner(path)
            if path is not None:
                entries.append({"kind": kind, "xy": xy, "path": path, "old": None if old is None else self.inner(old), "link": link})
        return head, entries, cut

    def raw_changes(self, raw):
        """git's --raw -z lines as (old mode, new mode, old blob, new blob, status, old path, path)."""
        rows = iter(raw.split("\0"))
        for row in rows:
            row = row.lstrip("\n")
            if not row.startswith(":"):
                continue
            fields = row.lstrip(":").split(" ")
            status = fields[-1][:1]
            first = next(rows, "")
            old, path = (first, next(rows, "")) if status in ("R", "C") else (None, first)
            yield fields[0], fields[1], fields[2], fields[3], status, old, path

    def changes(self, base, commit):
        raw, cut = self.run("diff-tree", "-r", "-z", "--raw", "--no-abbrev", "-M", "--ignore-submodules=dirty", base, commit, "--", ".")
        out = []
        for before, after, _, _, status, old, path in self.raw_changes(raw):
            path, old = self.inner(path), None if old is None else self.inner(old)
            if path is not None:
                out.append({"status": status, "path": path, "old": old, "link": "120000" in (before, after)})
        return out, cut

    def patch(self, command, paths, links, commit=None):
        """The diff of these files (paths from the project folder), leaving out any that held a hidden file."""
        if not paths:
            return ""
        secret = self.secrets(commit)
        if secret is None:
            return "(The diff isn't shown: the history couldn't all be checked for hidden files under other names.)"
        paths = list(dict.fromkeys(paths))
        held = [p for p in paths if self.prefix + p in secret]
        linked = [p for p in paths if p in links and p not in held]
        rest = [p for p in paths if p not in held and p not in linked]
        out = [f"({plain(p)}: not shown, because it has been a hidden file under this or another name)" for p in held[:DIFFED]]
        out += [f"({plain(p)}: a link; where it points isn't shown)" for p in linked[:DIFFED]]
        if rest:
            text, cut = self.run(command[0], "-p", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
                                 "--ignore-submodules=dirty", "--relative", *command[1:], "--", *rest[:DIFFED], cap=READ_CHARS)
            out.append(text.rstrip() or "(no lines differ)")
            if cut or len(rest) > DIFFED:
                out.append("(cut short: ask again with one file or folder as path to see more)")
        return "\n".join(out)

    def secrets(self, commit=None):
        """Every path (from the top of the repo) that has held a hidden file: by the same content, or by a rename
        to or from a hidden name, anywhere in history, the index or on disk. None when it can't all be checked."""
        blobs, links, names = {}, [], set()  # path -> contents it has had; renames

        def note(path, *ids):
            blobs.setdefault(path, set()).update(i for i in ids if i.strip("0"))

        try:
            raw, cut = self.run("log", "--all", "--reflog", "-m", "--raw", "-z", "--no-abbrev", "-M30%", "-l20000", "--format=",
                                "--no-show-signature", "--ignore-submodules=dirty", *([commit] if commit else []),
                                *(["HEAD"] if self.commit("HEAD") else []), cap=SCAN_BYTES)
            index, more = self.run("ls-files", "-s", "-z", "--full-name", "--", str(self.top), cap=SCAN_BYTES)
            staged, most = "", False
            if self.commit("HEAD"):
                staged, most = self.run("diff-index", "--cached", "--raw", "-z", "--no-abbrev", "-M30%", "-l20000", "HEAD", cap=SCAN_BYTES)
        except No:
            return None
        if cut or more or most:
            return None
        for _, _, before, after, _, old, path in [*self.raw_changes(raw), *self.raw_changes(staged)]:
            note(path, after)
            note(old or path, before)
            if old:
                links.append((old, path))
        for row in index.split("\0"):
            info, _, path = row.partition("\t")
            if path:
                note(path, info.split(" ")[1])
        sha = hashlib.sha256 if len(self.empty_tree()) == 64 else hashlib.sha1
        on_disk = set()
        for at, folders, here in os.walk(self.root):
            folders[:] = [f for f in folders if f not in SKIPPED]
            for name in here + [f for f in folders if hidden(f)]:
                full = os.path.join(at, name)
                if not shown(os.path.relpath(full, self.root)) and os.path.isfile(full) and not os.path.islink(full):
                    try:
                        if os.path.getsize(full) > BIG:
                            continue
                        data = Path(full).read_bytes()
                    except OSError:
                        return None
                    for form in (data, data.replace(b"\r\n", b"\n")):
                        if form:
                            on_disk.add(sha(b"blob %d\0" % len(form) + form).hexdigest())
        # An empty file says nothing, and what an example file holds is shown anyway
        public = {sha(b"blob 0\0").hexdigest()}
        public.update(i for path, ids in blobs.items() if Path(path).name.lower() in SHOWN for i in ids)
        unseen = {path for path in blobs if not shown(path) or self.kept(os.path.join(self.top, path))}
        secret = on_disk.union(*(blobs[path] for path in unseen)) - public
        names = {path for path, ids in blobs.items() if path in unseen or ids & secret}
        while True:
            more = {b for a, b in links if a in names} | {a for a, b in links if b in names}
            more = {p for p in more - names if Path(p).name.lower() not in SHOWN}
            if not more:
                break
            names |= more
        # a new file in the work tree, or one not added yet, with a hidden file's content
        for path in list(blobs):
            full = self.top / path
            if path not in names and full.is_file() and not full.is_symlink() and full.stat().st_size <= BIG:
                data = full.read_bytes()
                if data and sha(b"blob %d\0" % len(data) + data).hexdigest() in secret:
                    names.add(path)
        return names


def shown(path):
    return not any(hidden(part) for part in Path(path).parts)


def under(path, name):
    return not name or path == name or path.startswith(name + "/")


def plain(name):
    """A file name or commit line on one line, so none can pose as part of the answer around it."""
    return re.sub(r"[\x00-\x1f\x7f]", "?", name)


def text_of(lines):
    """An answer, no longer than a file read, and fit to send as JSON."""
    text = "\n".join(line for line in lines if line).encode("utf-8", "replace").decode("utf-8", "replace")
    return text if len(text) <= READ_CHARS else text[:READ_CHARS] + "\n(cut short: ask for one file or folder to see the rest)"


def hidden(name):
    name = name.lower()
    return name not in SHOWN and any(fnmatch.fnmatchcase(name, p) for p in HIDDEN)


def answer(project, call, tools=TOOLS, targets=None):
    """The reply to one message, or None when it wants none. tools is the ones offered; no other can be called."""
    if not isinstance(call, dict) or "id" not in call or "method" not in call:
        return None
    reply, method, params = {"jsonrpc": "2.0", "id": call["id"]}, call["method"], call.get("params") or {}
    if method == "initialize":
        return dict(reply, result={"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "baton-project", "version": "1"}})
    if method == "ping":
        return dict(reply, result={})
    if method == "tools/list":
        return dict(reply, result={"tools": tools})
    if method != "tools/call":
        return dict(reply, error={"code": -32601, "message": "Method not found"})
    name, args = params.get("name"), params.get("arguments") or {}
    tool = next((t for t in tools if t["name"] == name), None)
    try:
        if not tool or not isinstance(args, dict) or set(args) - set(tool["inputSchema"]["properties"]) or set(tool["inputSchema"].get("required", [])) - set(args):
            raise No("There's no such tool, or it doesn't take that.")
        if targets is not None:
            path = args.get("path")
            if name != "read_file" or not isinstance(path, str) or path not in targets:
                raise No("Only the named files can be read.")
            with named_file(project, path) as f:
                text = project.file_lines(path, args.get("start", 1), f.read(20 * BIG))
        else:
            text = getattr(project, name)(**args)
        wrong = False
    except No as e:
        text, wrong = str(e), True
    except OSError as e:
        text, wrong = f"Can't read that: {e.strerror}", True
    return dict(reply, result={"content": [{"type": "text", "text": text}], "isError": wrong})


def main():
    flags = sys.argv[2:]
    project = Project(sys.argv[1], flags[flags.index("--keep-out") + 1] if "--keep-out" in flags else None)
    targets = json.loads(flags[flags.index("--targets") + 1]) if "--targets" in flags else None
    tools = NAMED_TOOLS if targets is not None else FILE_TOOLS if "--files-only" in flags else TOOLS
    for line in sys.stdin:
        try:
            said = answer(project, json.loads(line), tools, targets)
        except ValueError:
            continue
        if said:
            print(json.dumps(said), flush=True)


if __name__ == "__main__":
    main()
