"""How the whole project was when a job started and when it ended, and which of the changes in between are surely the job's.

changes.py counts lines in the files a job's workers are known to have touched. This looks at every file git doesn't ignore, so a
change that nobody reported is noticed too. The run's own baton writes it, or `baton stop` when that one is gone:

  start/project.json.gz  every file (type, permissions, size, times, inode, hash), the folders, what was staged, and the times of
                         what git ignores. The hash is of the bytes on disk, in the form git names its blobs. "copy" says where a
                         file's starting bytes are: "commit" (the commit it started from has exactly these), or a name in start/files
  end.json               what was different when it stopped, and "between": what changed while it was stopped before it went on.
                         "at" is null while the job is going again
  state.json             in each attempt, "after": each file as baton saw it right after the job's last recorded edit of it, and
                         "under_way": the files that a call which hasn't come back yet may be changing
  others.json            the edits of jobs that ran at the same time and were cleared away since

A hidden file is noted by its size and time only, never read. Git is only read, through reader.py. Nothing here ever stops a job:
what couldn't be noted is unknown later, and an unknown change is never called the job's.
"""
import gzip
import hashlib
import json
import os
import stat
import threading
import time
import unicodedata
import zlib
from datetime import datetime
from pathlib import Path

from . import changes, runs
from .reader import BIG, SCAN_BYTES, Git, No, shown

FILES, HASHED, SECONDS = 20_000, 1_000_000_000, 20  # files and bytes read for a hash, and for how long, each time
WALKED = 300_000         # files and folders looked at on disk
INSIDE = 50_000          # times noted of what is directly inside ignored folders
MOVED = 500              # files noted in a folder that a command moved or copied
GONE = {"type": "gone"}
MARKS = ("type", "mode", "size", "mtime", "ctime", "inode")
DATALESS = 0x40000000    # macOS: the file is only in iCloud, and reading it would download it
OLD = "it started before baton kept a record of the whole project"
RUNNING = "baton didn't note how the project was when it ended"
TOO_MANY = "the project has too many files to list them all"
IGNORED = "git ignored it when the job started"
UNSURE = "not sure who changed this"
SHARED = "another job changed it too"
STOPPED = "it changed while the job was stopped"
LOCK = threading.RLock()  # the count that finds secrets runs on a thread of its own


# One file

def look(root, path, sha, budget, was=None, since=0, secret=()):
    """(how one file is now, its bytes when they were read and are few). `was` is how it was at `since`: when nothing on disk says
    it was touched, its hash still holds."""
    full = os.path.join(root, path)
    try:
        found = os.lstat(full)
    except (FileNotFoundError, NotADirectoryError):
        return dict(GONE), None
    except OSError:
        return {"type": "unread", "hash": None}, None
    kind = {stat.S_IFREG: "file", stat.S_IFLNK: "link", stat.S_IFDIR: "folder"}.get(stat.S_IFMT(found.st_mode), "other")
    if kind == "folder":
        return {"type": kind, "mode": stat.S_IMODE(found.st_mode)}, None
    if not shown(path) or path in secret:
        return {"type": kind, "size": found.st_size, "mtime": found.st_mtime_ns, "hash": None, "hidden": True}, None
    now = {"type": kind, "mode": stat.S_IMODE(found.st_mode), "size": found.st_size, "mtime": found.st_mtime_ns,
           "ctime": found.st_ctime_ns, "inode": found.st_ino, "hash": None}
    data = None
    if was and was.get("hash") and all(was.get(k) == now[k] for k in MARKS) and max(now["mtime"], now["ctime"]) < (since - 2) * 1e9:
        now["hash"] = was["hash"]
        return now, None
    try:
        if kind == "link":
            data = os.fsencode(os.readlink(full))
            now["hash"] = blob(sha, data)
        elif kind == "file" and not getattr(found, "st_flags", 0) & DATALESS and budget.take(found.st_size):
            now["hash"], data = read(full, found, sha, budget.until)
    except OSError:
        pass
    return now, data


def blob(sha, data):
    return sha(b"blob %d\0" % len(data) + data).hexdigest()


def read(full, found, sha, until):
    """(the file's hash, its bytes when they are few), or (None, None) when it changed meanwhile or took too long."""
    total, size, parts = sha(b"blob %d\0" % found.st_size), 0, []
    with open(os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        while True:
            part = f.read(1 << 20)
            if not part:
                break
            size += len(part)
            if size > found.st_size or time.time() > until:
                return None, None
            total.update(part)
            if found.st_size <= BIG:
                parts.append(part)
        now = os.fstat(f.fileno())
    if size != found.st_size or (now.st_mtime_ns, now.st_ino) != (found.st_mtime_ns, found.st_ino):
        return None, None
    return total.hexdigest(), b"".join(parts) if found.st_size <= BIG else None


def same(a, b):
    """Whether a file was the same at two moments: by its bytes and permissions, or by size and time when it has no hash."""
    a, b = a or GONE, b or GONE
    if a["type"] != b["type"] or (None not in (a.get("mode"), b.get("mode")) and a["mode"] != b["mode"]):
        return False
    if a["type"] in ("gone", "folder"):
        return True
    if a.get("hash") and b.get("hash"):
        return a["hash"] == b["hash"]
    return all(a.get(k) == b.get(k) for k in ("size", "mtime")) and (None in (a.get("inode"), b.get("inode")) or a["inode"] == b["inode"])


class Budget:
    """How much may still be read for hashes."""

    def __init__(self):
        self.files, self.bytes, self.until = FILES, HASHED, time.time() + SECONDS

    def take(self, size):
        if self.files < 1 or size > self.bytes or time.time() > self.until:
            return False
        self.files, self.bytes = self.files - 1, self.bytes - size
        return True


# The whole project

def snapshot(root, old=None, since=0, secret=(), start=None):
    """How the project is now. `old` is the files as they were at `since`: those are looked at too, also when git doesn't list them any
    more. `start` is the run's start folder, when copies have to be kept there."""
    repo = Git.of(Path(root))
    if not repo:
        return {"at": time.time(), "why": changes.NO_GIT}
    old, budget = old or {}, Budget()
    out = {"at": time.time(), "why": None, "commit": repo.commit("HEAD") or None, "sha": len(repo.empty_tree()), "secret": sorted(secret)}
    sha = sha_of(out)
    listed, cut = names(repo, "--cached", "--others", "--exclude-standard")
    left_out, more = names(repo, "--others", "--ignored", "--exclude-standard", "--directory")
    if {"", "."} & set(left_out):
        return {"at": out["at"], "why": "git ignores the whole project folder"}
    own = within(root, os.path.realpath(runs.home()))  # baton's own folder, if it's in the project: it changes all the time
    room, out["ignored"] = INSIDE, {}
    for name in left_out:
        if not own or not covering({own}, name):
            out["ignored"][name] = times(root, name, room if time.time() < budget.until else 0)
            room -= len(out["ignored"][name].get("inside", ()))
    out["folders"], out["apart"], there, all_seen = walk(root, out["ignored"], own)
    out["cut"] = cut or more or not all_seen
    if out["commit"]:
        staged = repo.run("diff-index", "--cached", "--name-only", "-z", "--relative", out["commit"], cap=SCAN_BYTES)[0]
    else:
        staged = repo.run("ls-files", "-z", "--cached", cap=SCAN_BYTES)[0]
    out["staged"] = staged.split("\0")[:-1]

    paths, folded = {}, None  # each file's name on disk -> its name in git
    for name in listed:
        if all_seen and name not in there and os.path.lexists(os.path.join(root, name)):  # upper and lower case, or accents, differ
            folded = {fold(n): n for n in there} if folded is None else folded
            paths[folded.get(fold(name), name)] = name
        else:
            paths[name] = name
    for name in old:
        if not all_seen or name in there or covering(out["ignored"], name) or covering(out["apart"], name):
            paths.setdefault(name, name)
    copies, out["files"] = Copies(start, repo, out["commit"]) if start else None, {}
    for path, name in paths.items():
        if (own and covering({own}, path)) or (path not in old and covering(out["apart"], path)):
            continue
        now, data = look(root, path, sha, budget, old.get(path), since, secret)
        if now["type"] == "gone" or (now["type"] == "folder" and path not in old):
            continue
        out["files"][path] = dict(now, **copies.keep(path, name, now, data)) if copies else now
    return out


def sha_of(record):
    return hashlib.sha256 if record.get("sha") == 64 else hashlib.sha1


def names(repo, *which):
    raw, cut = repo.run("ls-files", "-z", *which, cap=SCAN_BYTES)
    return list(dict.fromkeys(n.rstrip("/") for n in raw.split("\0")[:-1])), cut


def times(root, path, room):
    """The size and time of something git ignores, and the times of what is directly inside it."""
    try:
        full = os.path.join(root, path)
        found = os.lstat(full)
        if not stat.S_ISDIR(found.st_mode):
            return {"size": found.st_size, "mtime": found.st_mtime_ns}
        inside = {}
        with os.scandir(full) as entries:
            for e in entries:
                if len(inside) >= room:
                    break
                if e.name != ".git":  # looking at a repository can change that one
                    inside[e.name] = e.stat(follow_symlinks=False).st_mtime_ns
        return {"mtime": found.st_mtime_ns, "inside": inside}
    except OSError:
        return {"mtime": None}


def walk(root, ignored, own):
    """(folders with their permissions, folders that aren't looked into and why, every name on disk, whether that was all)."""
    folders, apart, there, left, until = {}, {}, set(), [""], time.time() + SECONDS
    while left:
        at = left.pop()
        try:
            with os.scandir(os.path.join(root, at)) as found:
                entries = list(found)
        except OSError:
            apart[at] = dict(times(root, at, 0), why="it can't be read")
            continue
        if at and any(e.name == ".git" for e in entries):
            apart[at] = dict(times(root, at, INSIDE), why="in a repository of its own")
            continue
        if len(there) + len(entries) > WALKED or time.time() > until:
            return folders, apart, there, False
        for e in entries:
            path = f"{at}/{e.name}" if at else e.name
            if path == ".git" or path == own:
                continue
            there.add(path)
            try:
                if e.is_dir(follow_symlinks=False) and path not in ignored:
                    folders[path] = stat.S_IMODE(e.stat(follow_symlinks=False).st_mode)
                    left.append(path)
            except OSError:
                pass  # gone in the meantime
    return folders, apart, there, True


class Copies:
    """Where each file's starting bytes are, so it can be put back exactly. Bytes the commit doesn't have are copied, within the limits
    that changes.py has: a file with uncommitted changes, or one that git stores in another form (line endings, filters, LFS)."""

    def __init__(self, start, repo, commit):
        self.folder, self.blobs, self.n = Path(start) / "files", {}, 0
        for row in repo.run("ls-tree", "-r", "-z", commit, cap=SCAN_BYTES)[0].split("\0")[:-1] if commit else ():
            info, _, name = row.partition("\t")
            self.blobs[name] = info.split(" ")[2]
        try:
            base = json.loads((Path(start) / "base.json").read_text())["files"]
        except (OSError, ValueError, KeyError):
            base = {}
        self.had = {name: f["copy"] for name, f in base.items() if "copy" in f}
        self.room = changes.COPIED - sum(os.path.getsize(self.folder / c) for c in self.had.values())
        self.left = changes.COPIES - len(self.had)

    def keep(self, path, name, now, data):
        if now.get("hidden"):
            return {"why": changes.HIDDEN}
        if now.get("size", 0) > BIG:
            return {"why": "too big"}
        if not now.get("hash"):
            return {"why": "it couldn't be read when the job started"}
        if self.blobs.get(name) == now["hash"]:
            return {"copy": "commit"}
        try:
            if name in self.had and (self.folder / self.had[name]).read_bytes() == data:
                return {"copy": self.had[name]}
            if self.left < 1 or len(data) > self.room:
                return {"why": "too many files to copy"}
            copy = f"p{self.n:05}"
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / copy).write_bytes(data)
        except OSError:
            return {"why": "it couldn't be copied"}
        self.n, self.left, self.room = self.n + 1, self.left - 1, self.room - len(data)
        return {"copy": copy}


# Paths

def fold(name):
    return unicodedata.normalize("NFC", name).casefold()


def upward(path):
    """A path, then each folder it's in."""
    while path:
        yield path
        path = os.path.dirname(path)


def covering(table, path):
    """Which entry of the table is this path or a folder it's in, or None."""
    return next((p for p in upward(path) if p in table), None)


def within(root, full):
    """A full path as one from the project folder, or None when it's outside, or the folder itself."""
    path = os.path.relpath(full, root)
    return None if path in (".", "..") or path.startswith("../") else path


# One run's record

class Record:
    def __init__(self, run):
        self.run, self.root = run, os.path.realpath(run.state["project"])
        with gzip.open(run.dir / "start" / "project.json.gz", "rt") as f:
            self.start = json.load(f)
        self.between = (ended(run) or {}).get("between", [])
        self.secret = set(self.start.get("secret", ()))

    def save(self):
        pack(self.run.dir / "start" / "project.json.gz", self.start)

    def now(self, files):
        return snapshot(self.root, files, self.start["at"], self.secret)

    def look(self, path):
        return look(self.root, path, sha_of(self.start), Budget(), secret=self.secret)[0]

    def place(self, given):
        """A path a worker named, as the file's own path from the project folder: links to folders are followed, and upper and lower
        case are as on disk. None when it's outside the project."""
        if not given or given == "?":
            return None
        full = os.path.normpath(os.path.join(self.root, given))
        path = within(self.root, os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full)))
        if not path:
            return None
        at = ""
        for part in path.split("/"):
            try:
                there = os.listdir(os.path.join(self.root, at))
            except OSError:
                there = [part]
            if part not in there:
                part = next((n for n in there if fold(n) == fold(part)), part) if os.path.lexists(os.path.join(self.root, at, part)) else part
            at = os.path.join(at, part)
        return at

    def respelled(self, given):
        """A path a worker named that was there at the start and is now spelled with other upper and lower case, or None."""
        full = os.path.normpath(os.path.join(self.root, given))
        path, now = within(self.root, os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))), self.place(given)
        if path and now and path != now and (path in self.start["files"] or path in self.start["folders"]):
            return path

    def before(self, path):
        """(how a file was at the start, None), or (None, why that isn't known)."""
        files, ignored, apart = self.start["files"], self.start["ignored"], self.start["apart"]
        if path in files:
            return files[path], None
        if not shown(path) or path in self.secret:
            return None, changes.HIDDEN
        if covering(ignored, path):
            return None, IGNORED
        if covering(apart, path):
            return None, apart[covering(apart, path)]["why"]
        if self.start["cut"]:
            return None, TOO_MANY
        if path in self.start["folders"]:
            return {"type": "folder", "mode": self.start["folders"][path]}, None
        return GONE, None

    def after(self, path):
        """How baton saw a file right after the job's last recorded edit of it, or None. Taking a folder away takes its files away."""
        best = None
        for att in self.run.state["attempts"]:
            noted = att.get("after") or {}
            for p in upward(path):
                got = noted.get(p)
                if got and (p == path or got["type"] == "gone") and (not best or got["t"] >= best["t"]):
                    best = got
        return best

    def mixed(self, path):
        return any((att.get("after") or {}).get(path, {}).get("mixed") for att in self.run.state["attempts"])

    def edited(self):
        """Every path the job has a recorded edit of."""
        return list(dict.fromkeys(p for att in self.run.state["attempts"] for p in att.get("after") or {}))

    def latest(self, path):
        """How a file was the last time baton knew: after an edit, when the job went on, or at the start. None when it never did."""
        best = self.after(path)
        at = best["t"] if best else 0
        for gap in self.between:
            if path in gap["files"] and gap["to"] >= at:
                best, at = gap["files"][path]["now"], gap["to"]
        return best or self.before(path)[0]

    def note(self, att, path, now):
        seen = att.setdefault("under_way", {}).get(path)
        if seen and same(seen, now):
            seen = att["under_way"][path] = None  # it was the edit itself that baton saw
        att.setdefault("after", {})[path] = dict(now, t=time.time(), **({"mixed": True} if seen or self.mixed(path) else {}))

    def inside(self, folder):
        """The files of a folder that a command has just put there. Only a new folder's, and only ones whose content is known to come
        from the project: anything else in it could be from someone else."""
        if folder in self.start["folders"]:
            return
        known = {f.get("hash") for f in self.start["files"].values()}
        known |= {f.get("hash") for att in self.run.state["attempts"] for f in (att.get("after") or {}).values()}
        repo = Git.of(Path(self.root))
        raw, _ = repo.run("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", folder + "/")
        for path in raw.split("\0")[:-1][:MOVED]:
            now = self.look(path)
            if now.get("hash") and now["hash"] in known:
                yield path, now

    def differences(self, now):
        """What a snapshot has that differs from the start."""
        files, start = {}, self.start
        for path in dict.fromkeys([*start["files"], *now["files"]]):
            was, is_ = start["files"].get(path), now["files"].get(path)
            if not same(was, is_) and (was or not self.untouched(path, is_)):
                files[path] = is_ or dict(GONE)
        folders = {p: now["folders"].get(p) for p in dict.fromkeys([*start["folders"], *now["folders"]]) if start["folders"].get(p) != now["folders"].get(p)}
        ignored, apart = ([p for p in dict.fromkeys([*start[k], *now[k]]) if start[k].get(p) != now[k].get(p)] for k in ("ignored", "apart"))
        return {"why": None, "commit": now["commit"], "cut": now["cut"], "changed": files, "folders": folders, "staged": now["staged"],
                "ignored": ignored, "apart": {p: (now["apart"].get(p) or start["apart"][p])["why"] for p in apart}}

    def untouched(self, path, now):
        """Whether a file git ignored at the start, and lists now, still has the time it had then."""
        alone, folder = self.start["ignored"].get(path), self.start["ignored"].get(os.path.dirname(path))
        if alone:
            return (alone.get("size"), alone["mtime"]) == (now.get("size"), now.get("mtime"))
        return bool(folder and now.get("mtime") and folder.get("inside", {}).get(os.path.basename(path)) == now["mtime"])

    def aside(self, path, now):
        """Whether a file changed only while the job was stopped."""
        at, moved = self.start["files"].get(path), False
        for gap in self.between:
            step = gap["files"].get(path)
            if step:
                if not same(at, step["was"]):
                    return False
                at, moved = step["now"], True
        return moved and same(at, now)


def pack(path, data):
    """Like runs.save_private, but packed: a big project's list is long."""
    fresh = path.with_name(path.name + ".tmp")
    with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as raw, gzip.open(raw, "wt", compresslevel=5) as f:
        f.write(json.dumps(data))
    os.replace(fresh, path)


def record(run):
    """The run's record, or None when it has none: an older run, one that only plans, or one that hasn't begun."""
    if not getattr(run, "footprint", None):
        try:
            run.footprint = Record(run)
        except (OSError, ValueError, KeyError, EOFError, zlib.error):
            return None
    return run.footprint


def usable(run):
    found = record(run)
    return found if found and not found.start["why"] else None


def ended(run):
    """end.json, or None."""
    try:
        found = json.loads((run.dir / "end.json").read_text())
        return found if isinstance(found, dict) else None
    except (OSError, ValueError):
        return None


# What a run calls

def begin(run):
    """Note how the project is before the job changes anything. Comes after changes.begin, whose copies it uses."""
    path = run.dir / "start" / "project.json.gz"
    if run.state.get("plan_only") or path.exists():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            now = snapshot(Path(run.state["project"]).resolve(), start=path.parent)
        except Exception as e:
            now = {"at": time.time(), "why": f"the project couldn't be read when it started ({type(e).__name__})"}
        pack(path, now)
    except Exception:  # a record is never worth a job
        pass


def began(run, att, edits, commands=()):
    """These files may be changed by calls that haven't come back yet: edits, and commands, which may take a while to write a file.
    One about to be edited that isn't as baton last knew it was changed by someone else, unless the edit was quicker than baton:
    `saw` tells which."""
    had = att.get("under_way") or {}
    rec = usable(run) if edits or commands or had else None
    if not rec:
        if att.get("local_session"):
            if edits:
                att["under_way"] = dict.fromkeys(edits)
            else:
                att.pop("under_way", None)
        return
    with LOCK:
        try:
            now = {path: had.get(path) for path in filter(None, map(rec.place, commands))}
            for path in filter(None, map(rec.place, edits)):
                if path in had:
                    now[path] = had[path]
                    continue
                state, last = rec.look(path), rec.latest(path)
                now[path] = state if last and state["type"] != "folder" and not same(state, last) else None
            att["under_way"] = now
        except Exception:
            att["under_way"] = {}
        if not att["under_way"]:
            att.pop("under_way")


def saw(run, att, paths):
    """The job has just edited these files: note how they are now."""
    rec = usable(run) if paths else None
    if not rec:
        if paths and att.get("local_session"):
            # Even outside Git, preserve evidence of a confirmed local edit.
            for path in paths:
                if safe_local_path(run, path):
                    now, _ = look(run.state["project"], path, hashlib.sha1, Budget())
                    att.setdefault("after", {})[path] = dict(now, t=time.time())
        return
    with LOCK:
        try:
            for path in dict.fromkeys(filter(None, map(rec.place, paths))):
                now, last = rec.look(path), rec.latest(path)
                rec.note(att, path, now)
                if now["type"] == "folder":
                    for inner, state in rec.inside(path):
                        rec.note(att, inner, state)
                elif now["type"] == "link" and last and same(now, last):  # the edit went through the link
                    target = rec.place(os.path.realpath(os.path.join(rec.root, path)))
                    if target:
                        rec.note(att, target, rec.look(target))
            for path in filter(None, map(rec.respelled, paths)):  # `mv old.txt OLD.txt`: on most Macs both names find the new one
                rec.note(att, path, GONE)
        except Exception:
            pass
        if not att.get("under_way"):
            att.pop("under_way", None)


def cut_off(run, att):
    """The worker is gone. A call that never came back may have changed its files already: such a change is the job's too."""
    rec = usable(run) if att.get("under_way") else None
    if att.get("local_session") and att.get("under_way"):
        att["cut_off_edits"] = list(att["under_way"])
    if rec:
        with LOCK:
            try:
                for path in list(att["under_way"]):
                    now, last = rec.look(path), rec.latest(path)
                    if last and not same(now, last):
                        att["actions"].append({"t": time.time(), "edit": path})
                        if path not in att["files"]:
                            att["files"].append(path)
                        saw(run, att, [path])
                        if att.get("local_session") and path in att.get("after", {}):
                            # The dispatcher never confirmed this edit. Preserve it as
                            # evidence without treating it as safe to undo or transfer.
                            att["after"][path]["mixed"] = True
            except Exception:
                pass
    att.pop("under_way", None)


def safe_local_path(run, path):
    root = os.path.realpath(run.state["project"])
    path = path.removesuffix("/")
    name = os.path.join(root, path)
    return within(root, name) == path and os.path.realpath(name) == name


def transfer_problem(run, att):
    """Compare against edit-time evidence, never against a fresh snapshot
    taken after a grade, a pause or a crash."""
    if not att.get("local_session"):
        return None  # older records
    if not att.get("exit_confirmed"):
        return "Work saved. Baton could not confirm that the local writer stopped."
    unsure = "Work saved. Files changed or ownership is uncertain. Check the changes before continuing."
    if att.get("under_way"):
        return unsure
    with LOCK:
        try:
            rec = usable(run)
            after = att.get("after", {})
            uncertain = set(att.get("uncertain_edits", ()))
            paths = set(att["files"]) | set(att.get("cut_off_edits", ())) | uncertain
            reviewed = getattr(run, "reviewed_files", {})
            pending, changed = {}, False
            if rec:
                paths.update(att.get("trial_targets") or ())
                paths.update((run.state.get("exact_replacement") or {}).get("files", {}))
                if not run.state.get("plan_only"):
                    paths.update(run.state.get("touches") or ())
            for path in paths:
                if not safe_local_path(run, path):
                    return unsure
                path = path.removesuffix("/")
                was = after.get(path)
                if not was and rec and path not in att["files"]:
                    was = rec.before(path)[0]
                now = rec.look(path) if rec else look(run.state["project"], path, hashlib.sha1, Budget())[0]
                if now["type"] not in ("file", "folder", "gone") or (now["type"] == "file" and not now.get("hash")):
                    return unsure
                # Keep gap and mixed ownership evidence for attribution and undo.
                # A restored, known result is safe even after a gap. Otherwise
                # require a person to review the exact bytes and permissions.
                if (was and not was.get("mixed") and path not in uncertain
                        and not (path in att.get("cut_off_edits", ()) and path in after)
                        and (path not in att["files"] or was["type"] == "file")
                        and (was["type"] != "file" or was.get("hash")) and same(was, now)):
                    continue
                if now["type"] != "file":
                    return unsure
                pending[path] = now
                if not reviewed.get(path, {}).get("hash") or not same(reviewed[path], now):
                    changed = True
            if changed:
                att["pending_files"] = pending
                return ("Work saved. Files changed or ownership is uncertain. Check " + ", ".join(sorted(pending))
                        + f" and run `baton continue {run.id}` to accept these versions.")
        except (OSError, ValueError, KeyError):
            return unsure
    return None


def starting(run, path):
    """(a file's exact bytes when the job started, its permissions then), or None when either isn't known for sure."""
    rec = usable(run)
    was = rec.start["files"].get(path) if rec else None
    if not was or was["type"] != "file" or not was.get("hash") or not was.get("copy"):
        return None
    saved = run.state["exact_replacement"]["files"][path]
    if saved.get("file") != [saved["parent"][0], was.get("inode"), was.get("ctime")]:
        return None  # even an identical replacement between submission and the starting snapshot is stale
    try:
        if was["copy"] == "commit":
            code, data, cut = Git.of(Path(rec.root)).start(["cat-file", "blob", was["hash"]], cap=BIG)
            if code or cut:
                return None
        else:
            data = (run.dir / "start" / "files" / was["copy"]).read_bytes()
    except (OSError, AttributeError, No):
        return None
    return (data, was["mode"]) if blob(sha_of(rec.start), data) == was["hash"] else None


def surroundings(root, target):
    """A bounded metadata comparison for the pilot, including deep ignored files and the index.

    The ordinary footprint samples ignored folders only one level down. Walk them without
    reading their contents, following links, or recording their names in the run.
    """
    try:
        repo = Git.of(Path(root))
        if not repo:
            return None
        index, cut = repo.run("ls-files", "-s", "-z", cap=SCAN_BYTES)
        if cut:
            return None
        digest = hashlib.sha256(os.fsencode(index))
        deadline, left = time.monotonic() + SECONDS, WALKED
        own = os.path.realpath(runs.home())
        pending = [Path(root)]
        while pending:
            folder = pending.pop()
            with os.scandir(folder) as entries:
                names, folders = [], []
                for entry in entries:
                    left -= 1
                    if left < 0 or time.monotonic() > deadline:
                        return None
                    if entry.name == ".git" or entry.path == own:
                        continue
                    path = str(Path(entry.path).relative_to(root))
                    if path == target:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    mark = (path, info.st_dev, info.st_ino, info.st_mode)
                    if stat.S_ISDIR(info.st_mode):
                        folders.append(Path(entry.path))
                    else:
                        mark += (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    names.append(mark)
            digest.update(json.dumps(sorted(names)).encode())
            pending.extend(sorted(folders))
        return digest.hexdigest()
    except (No, OSError, ValueError):
        return None


def only_change(run, path):
    """Whether the job's recorded edit of this one file is all that changed in the project since the job started. What anyone else
    changed meanwhile, or may have, makes it False. Call it with the worker gone."""
    try:
        end(run)
        found, last, rec = compare(run), ended(run), usable(run)
        return bool(rec and not found["why"] and found["known"] == [{"path": path, "how": "changed"}] and rec.edited() == [path]
                    and run.pilot_start and run.pilot_start == surroundings(rec.root, path)
                    and rec.after(path).get("hash") and not rec.start["apart"]
                    and all(rec.after(path).get(k) == last["changed"][path].get(k) for k in ("inode", "ctime"))
                    and not any(found[k] for k in ("unsure", "others", "outside", "ignored"))
                    and not last["folders"] and all(last[k] == rec.start[k] for k in ("commit", "staged")))
    except Exception:
        return False
    finally:
        resumed(run)


def end(run):
    """Note how the project is now that the job's worker is gone."""
    rec = record(run)
    if not rec:
        return
    with LOCK:
        try:
            found = {"why": rec.start["why"]}
            if not found["why"]:
                now = rec.now(rec.start["files"])
                found = {"why": now["why"]} if now["why"] else rec.differences(now)
        except Exception as e:
            found = {"why": f"the project couldn't be read when it ended ({type(e).__name__})"}
        try:
            runs.save_private(run.dir / "end.json", dict(found, at=time.time(), attempts=len(run.state["attempts"]), between=rec.between))
        except Exception:
            (run.dir / "end.json").unlink(missing_ok=True)  # an older one would be wrong now


def resumed(run):
    """The job is about to go on: what changed since it stopped isn't its doing. Does nothing for a job that has just started."""
    rec, last, attempts = usable(run), ended(run), run.state["attempts"]
    if not rec or not (last or attempts):
        return
    with LOCK:
        try:
            gap = None
            if last and last["at"] and not last["why"] and last["attempts"] == len(attempts):
                was = {p: f for p, f in {**rec.start["files"], **last["changed"]}.items() if f["type"] != "gone"}
                now = rec.now(was)
                if not now["why"]:
                    files = {p: {"was": was.get(p), "now": now["files"].get(p) or dict(GONE)} for p in dict.fromkeys([*was, *now["files"]])
                             if not same(was.get(p), now["files"].get(p))}
                    gap = {"from": last["at"], "files": files}
            if not gap:  # baton was cut off too, so only the files it saw the job edit can be compared
                for att in attempts:
                    att.pop("under_way", None)
                files = {p: {"was": rec.latest(p), "now": rec.look(p)} for p in rec.edited()}
                gap = {"from": None, "files": {p: f for p, f in files.items() if not same(f["was"], f["now"])}}
            rec.between.append(dict(gap, to=time.time()))
            runs.save_private(run.dir / "end.json", {"at": None, "why": None, "attempts": len(attempts), "between": rec.between})
        except Exception:
            (run.dir / "end.json").unlink(missing_ok=True)
            rec.start["why"] = "baton couldn't note what changed while it was stopped"
            try:
                rec.save()
            except OSError:
                pass


def forget(run, paths):
    """These files hold, or once held, a hidden file under another name: drop the copies and hashes of them."""
    rec, paths = usable(run), {p for p in paths if p}
    if not rec or paths <= rec.secret:
        return
    with LOCK:
        rec.secret |= paths
        rec.start["secret"] = sorted(rec.secret)
        for path in paths & set(rec.start["files"]):
            kept = rec.start["files"][path]
            copy = kept.pop("copy", None)
            if copy and copy != "commit":
                (run.dir / "start" / "files" / copy).unlink(missing_ok=True)
            kept.update(hash=None, hidden=True, why=changes.HIDDEN)
        rec.save()
        states = [att.get("after") or {} for att in run.state["attempts"]]
        states.extend(att.get("pending_files") or {} for att in run.state["attempts"])
        last = ended(run)
        if last:
            states += [last.get("changed") or {}, *({p: f[k] for p, f in gap["files"].items()} for gap in last["between"] for k in ("was", "now"))]
        for state in states:
            for path in paths & set(state):
                if state[path] and "hash" in state[path]:
                    state[path]["hash"] = None  # the key stays: the run may be saving this right now
        if last:
            rec.between = last["between"]
            runs.save_private(run.dir / "end.json", last)


# What came of it

def compare(run, every=None):
    """What changed from the job's start to its end, and whose doing it is:

      known    surely the job's: it has a recorded edit, nothing touched the file after that, and no other job edited it
      unsure   somebody's, with why that isn't known
      others   another job's, with its id
      outside  changed only while the job was stopped
      ignored  what git ignores and may have changed

    Each file is {"path", "how": new, changed or deleted}. `why` says what is missing when the record can't be relied on. Then the
    lists may be incomplete, and nothing in them is certain. `every` is all runs, from a caller that has read them already."""
    out = {"why": None, "known": [], "unsure": [], "others": [], "outside": [], "ignored": []}
    rec, last = record(run), ended(run)
    out["why"] = OLD if not rec else rec.start["why"] or (RUNNING if not last or not last["at"] else last["why"])
    if out["why"]:
        return out
    if rec.start["cut"] or last["cut"]:
        out["why"] = TOO_MANY
    theirs = others(run, rec, rec.start["at"], last["at"], every)
    for path, now in last["changed"].items():
        was, unknown = rec.before(path)
        item = {"path": path, "how": "deleted" if now["type"] == "gone" else "changed" if unknown or was["type"] != "gone" else "new"}
        mine, edits = rec.after(path), [e for p in upward(path) for e in theirs.get(p, ())]
        if mine:
            why = (UNSURE if not same(mine, now) else SHARED if edits else STOPPED if any(path in gap["files"] for gap in rec.between)
                   else UNSURE if rec.mixed(path) else None)
            out["unsure" if why else "known"].append(dict(item, **({"why": why} if why else {})))
            continue
        other = next((e for e in edits if e["t"] >= rec.start["at"] and does(e, path, now, last["at"])), None)
        if other:
            out["others"].append(dict(item, run=other["run"]))
        elif rec.aside(path, now):
            out["outside"].append(item)
        else:
            out["unsure"].append(dict(item, why=UNSURE))
    apart, ignored = dict(last["apart"]), list(last["ignored"])
    for path in rec.edited():  # an edit deep inside such a folder leaves the folder's own times as they were
        if path not in last["changed"]:
            at = covering(rec.start["apart"], path)
            if at:
                apart[at] = rec.start["apart"][at]["why"]
            elif covering(rec.start["ignored"], path):
                ignored.append(covering(rec.start["ignored"], path))
    out["unsure"] += [{"path": path, "how": "changed", "why": why} for path, why in apart.items()]
    out["ignored"] = list(dict.fromkeys(ignored))
    return out


def does(edit, path, now, until):
    """Whether another job's recorded edit explains how a file was when this one ended."""
    if not edit["after"] or edit["t"] > until:
        return edit["path"] == path  # an older baton's job, or it went on editing: what it left at that moment wasn't kept
    return same(edit["after"], now) and (edit["path"] == path or now["type"] == "gone")


def others(run, rec, since, until, every=None):
    """{path: [{"run", "path", "t", "after"}]}: the recorded edits of every other job that was going at some moment in this time."""
    known = [(run_id, h["edits"]) for run_id, h in handed(run).items() if h["created"] <= until]
    for s in states(run, since) if every is None else [r.state for r in every if r.id != run.id]:
        try:
            if s.get("created", 0) > until or (s["status"] != "running" and datetime.fromisoformat(s["updated"]).timestamp() + 1 < since):
                continue
            known.append((s["id"], edits_of(s)))
        except (ValueError, KeyError, TypeError):
            continue
    out = {}
    for run_id, edits in known:
        for full, edit in edits:
            path = within(rec.root, full)  # its project may be a folder of this one, or the other way round
            if path:
                out.setdefault(path, []).append(dict(edit, run=run_id, path=path))
    return out


def states(run, since):
    """The state of every other run that was saved after this moment."""
    try:
        folders = [e.path for e in os.scandir(runs.home() / "runs") if e.is_dir() and e.name != run.id]
    except OSError:
        return
    for folder in folders:
        try:
            if os.stat(os.path.join(folder, "state.json")).st_mtime >= since:
                yield runs.Run(folder).state
        except (OSError, ValueError):
            continue


def edits_of(s):
    """[(full path, {"t", "after"})]: the edits a run has on record, the latest of each file in each attempt."""
    root, out = os.path.realpath(s["project"]), []
    for att in s["attempts"]:
        edits = {p: {"t": f["t"], "after": f} for p, f in (att.get("after") or {}).items()}
        for x in att.get("actions", []):
            if "edit" in x and os.path.normpath(x["edit"]) not in edits:
                edits[os.path.normpath(x["edit"])] = {"t": x["t"], "after": None}
        out += [(os.path.join(root, given), edit) for given, edit in edits.items()]
    return out


# What is left of a job that is cleared away (deleting.py): others.json in the run it was handed to,
# {run id: {"created", "edits": as from edits_of}}

def handed(run):
    try:
        found = json.loads((run.dir / "others.json").read_text())
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def hand_over(run, every):
    """Before a run is cleared: give its edits to each unfinished run that was going at the same time. Without them, that one
    couldn't tell any more which changes were this one's."""
    edits, until = edits_of(run.state), datetime.fromisoformat(run.state["updated"]).timestamp() + 1
    for other in every:
        s = other.state
        if other.id == run.id or s["status"] == "done" or s.get("cleared") or s.get("created", 0) > until:
            continue
        root = os.path.realpath(s["project"])
        shared = [(full, edit) for full, edit in edits if within(root, full)]
        if shared:
            runs.save_private(other.dir / "others.json", {**handed(other), run.id: {"created": run.state.get("created", 0), "edits": shared}})
