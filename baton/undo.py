"""Putting back the files a job changed, and putting the job's changes back again.

A file goes back only when all of this holds. Otherwise it stays as it is, and is listed with the first reason that applies:

  1  the job has a recorded edit of it
  2  at the end it was as baton saw it right after the last of those edits
  3  no other job that was going at the same time has a recorded edit of it
  4  it didn't change while the job was stopped in between
  5  it is now as it was when the job stopped
  6  how it was at the start is known, and the copy of that is exactly it
  7  it wasn't committed since the job started

footprint.compare answers 1 to 4, the rest is here. What is saved, in the run's folder, before anything in the project is touched:

  undo/files/<hash>   the bytes of each file, as the job left it and as it was at the start
  undo/changes.patch  the job's changes, for `git apply` in the project folder: a second way to get them back. When a name changed
                      only in upper and lower case there's a changes-2.patch too, for after it
  undo/journal.json   the files, how each one is on both sides ("start" and "job"), which side it's at, and what is being done.
                      Both ways use it, and after a crash it's all `finish` needs: what is on disk says how far each file got

Stop the job with jobs.stop_fully first: nothing is touched while something of it is alive. Git is only read, so what is staged or
committed stays. One undo runs at a time, in any project. Don't hold a lock that others wait for while calling this.
"""
import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

from . import changes, footprint, jobs, runs
from .footprint import GONE, STOPPED, fold, upward
from .reader import BIG, Git, No

SIDES = {"undo": ("job", "start"), "redo": ("start", "job")}  # from, to
PATCH = 400_000_000  # bytes of patch at most; the copies in it are under changes.COPIED
RUNNING = "the job is still running"
ALIVE = "something the job started is still running"
AWAY = "the project folder isn't there"
WENT_ON ="the job went on before this was finished"
LATER = "it changed after the job stopped"
JUST = "it changed right before it was put back"
AGAIN = "it changed right after it was put back"
OTHERS = "another job changed it"
COMMITTED ="it was committed after the job started"
OUTSIDE = "it's outside the project"
IGNORED_NOW = "git ignores it now"
FOLDER = "it was a folder before, or is one now"
PLACE = "something else is where its folder was"
CASE = "another name there differs only in upper and lower case"
LINKED = "the same file has another name too (a hard link)"
UNREAD = "it couldn't be read"
DAMAGED = "the saved copy of it is damaged or gone"
NOTHING = "there is nothing to put back again"


class Left(Exception):
    """Why a file is left as it is."""


# How a file is

def here(root, path, sha):
    """How a file is now, by its exact name. Left when something on the way to it isn't a plain folder of this project."""
    at, (*folders, name) = root, path.split("/")
    for part in folders:
        there, at = names(at), os.path.join(at, part)
        if part not in there:
            if os.path.lexists(at):
                raise Left(CASE)
            return dict(GONE)
        if os.path.islink(at) or not os.path.isdir(at):
            raise Left(PLACE)
        if os.path.lexists(os.path.join(at, ".git")):
            raise Left("in a repository of its own")
    if name not in names(at):
        return dict(GONE, twin=os.path.lexists(os.path.join(at, name)))  # there under another spelling
    return footprint.look(root, path, sha, footprint.Budget())[0]


def names(folder):
    try:
        return os.listdir(folder)
    except OSError:
        raise Left("its folder can't be read")


def equal(a, b):
    """Whether two states are surely the same: the same bytes and permissions. A link's own permissions mean nothing."""
    if a["type"] != b["type"]:
        return False
    if a["type"] == "gone":
        return True
    return bool(a.get("hash")) and a["hash"] == b.get("hash") and (a["type"] == "link" or a.get("mode") == b.get("mode"))


def contents(root, path, state, sha):
    """The bytes of a file, or where a link points, when they are what `state` says."""
    full = os.path.join(root, path)
    try:
        if state["type"] == "link":
            data = os.fsencode(os.readlink(full))
        else:
            with open(os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                data = f.read(BIG + 1)
    except OSError:
        raise Left(UNREAD)
    if footprint.blob(sha, data) != state["hash"]:
        raise Left(LATER)
    return data


def alone(root, path):
    if os.lstat(os.path.join(root, path)).st_nlink > 1:
        raise Left(LINKED)


def busy(run):
    """Why the job's files can't be touched now, or None."""
    return RUNNING if run.state["status"] == "running" else ALIVE if jobs.left(run) else None


def committed(repo, since):
    """The names, folded, that differ between the start commit and now, or that a commit in between touched."""
    head = repo.commit("HEAD")
    if head == (since or ""):
        return set()
    if not head:
        raise No("The branch has no commits any more.")
    found, cut = repo.run("diff-tree", "-r", "-z", "--name-only", "--no-renames", "--relative", since or repo.empty_tree(), head, cap=footprint.SCAN_BYTES)
    log, more = repo.run("log", "-z", "-m", "--format=", "--name-only", "--no-renames", "--no-show-signature", "--relative",
                         f"{since}..{head}" if since else head, cap=footprint.SCAN_BYTES)
    if cut or more:
        raise No("There are too many commits to look through.")
    return {fold(n.strip("\n")) for n in (found + "\0" + log).split("\0")}


# What can go back

class Survey:
    """Every file the job may have changed: `back` has the ones that can be put back, `stays` the rest with the reason. With
    `save`, both versions of the first are saved on the way, and one that can't be saved stays."""

    def __init__(self, run, save=False):
        self.run, self.save = run, save
        self.why, self.back, self.stays, self.staged, self.ignored, self.folders = None, {}, [], [], [], {}
        self.room, self.copies, self.kept = changes.COPIED, changes.COPIES, set()
        self.rec, self.last = footprint.record(run), footprint.ended(run)
        try:
            self.why = busy(run)
            if not self.why:
                self.look()
        except Exception as e:  # git's answer, or a record that can't be read: then nothing is certain
            self.why = f"the project couldn't be compared ({type(e).__name__})"
        if self.why:
            self.back, self.staged = {}, []
            self.stays = [{"path": p, "how": "changed", "why": self.why} for p in self.run.files_touched() if p != "?"]

    def stay(self, item, why):
        self.stays.append({"path": item["path"], "how": item["how"], "why": why})

    def look(self):
        found = footprint.compare(self.run)
        self.why = found["why"]
        if self.why:
            return
        rec = self.rec
        self.sha, self.repo = footprint.sha_of(rec.start), Git.of(Path(rec.root))
        if not self.repo:
            self.why = changes.NO_GIT
            return
        self.committed, self.ignored = committed(self.repo, rec.start["commit"]), found["ignored"]
        for item in found["known"]:
            try:
                one = self.one(item["path"])
                if one:
                    self.back[item["path"]] = dict(one, how=item["how"])
            except Left as e:
                self.stay(item, str(e))
        self.pairs()
        for item in found["unsure"]:
            self.stay(item, item["why"])
        for item in found["others"]:
            self.stay(item, OTHERS)
        for item in found["outside"]:
            self.stay(item, STOPPED)
        self.elsewhere()
        self.note_folders()
        self.staged = self.in_index()

    def one(self, path):
        """Both sides of a file that is surely the job's, or None when it is as at the start already. Left when it has to stay."""
        job, (start, unknown) = self.last["changed"][path], self.rec.before(path)
        now = here(self.rec.root, path, self.sha)
        if start and equal(now, start):
            return None
        if not footprint.same(now, job):
            raise Left(LATER)
        if unknown:
            raise Left(unknown)
        if not {start["type"], job["type"]} <= {"gone", "file", "link"}:
            raise Left(FOLDER)
        was = self.at_start(start) if start["type"] != "gone" else None
        if fold(path) in self.committed:
            raise Left(COMMITTED)
        is_ = None
        if job["type"] != "gone":
            if job.get("size", 0) > BIG:
                raise Left("too big")
            if not job.get("hash"):
                raise Left(UNREAD)
            if job["type"] == "file":
                alone(self.rec.root, path)
            is_ = contents(self.rec.root, path, job, self.sha)
        for state, data in ((start, was), (job, is_)):
            if data is not None:
                self.keep(state["hash"], data)
        return {"path": path, "twin": bool(now.get("twin")), "at": "job",
                **{side: {k: s[k] for k in ("type", "mode", "hash") if k in s} for side, s in (("start", start), ("job", job))}}

    def at_start(self, start):
        """A file's bytes at the start, exactly."""
        if not start.get("copy"):
            raise Left(start.get("why") or UNREAD)
        try:
            if start["copy"] == "commit":
                code, data, cut = self.repo.start(["cat-file", "blob", start["hash"]], cap=BIG)
                if code or cut:
                    raise Left(DAMAGED)
            else:
                data = (self.run.dir / "start" / "files" / start["copy"]).read_bytes()
        except OSError:
            raise Left(DAMAGED)
        if footprint.blob(self.sha, data) != start["hash"]:
            raise Left(DAMAGED)
        return data

    def keep(self, name, data):
        if name in self.kept:
            return
        if self.copies < 1 or len(data) > self.room:
            raise Left("too many files to copy")
        if self.save:
            try:
                put(self.run.dir / "undo" / "files" / name, data)
            except OSError:
                raise Left("it couldn't be saved first")
        self.kept.add(name)
        self.copies, self.room = self.copies - 1, self.room - len(data)

    def pairs(self):
        """Names that differ only in upper and lower case can be one file on this disk: all of them go back, or none."""
        groups, can = {}, set(self.back)
        for path in self.last["changed"]:
            groups.setdefault(fold(path), set()).add(path)
        for path in list(self.back):
            group = groups[fold(path)]
            if not group <= can or (self.back[path]["twin"] and len(group) == 1):
                self.stay(self.back.pop(path), CASE)

    def elsewhere(self):
        """Recorded edits that the comparison doesn't have, because git ignores the file or it's outside the project."""
        rec, listed = self.rec, {f["path"] for f in self.stays}
        for path in rec.edited():
            if path in self.last["changed"] or footprint.covering(listed, path) or rec.after(path)["type"] == "folder":
                continue
            start, unknown = rec.before(path)
            there = os.path.lexists(os.path.join(rec.root, path))
            if unknown or (start["type"] == "gone" and there):
                self.stay({"path": path, "how": "changed" if there else "deleted"}, unknown or IGNORED_NOW)
        note = self.run.state.get("grok_note_dir")  # baton's own: Grok writes its handoff note there
        for path in self.run.files_touched():
            full = os.path.normpath(os.path.join(rec.root, path))
            if path == "?" or full == rec.root or rec.place(path) or footprint.within(rec.root, full) in self.last["changed"] \
                    or (note and os.path.dirname(full) in (note, os.path.realpath(note))):
                continue
            self.stay({"path": path, "how": "changed"}, OUTSIDE)

    def note_folders(self):
        """The folders these files are in, on both sides, with their permissions. And the empty ones the job is known to have made."""
        rec, before, now = self.rec, self.rec.start["folders"], self.last["folders"]
        made = [p for p in rec.edited() if rec.after(p)["type"] == "folder" and rec.before(p) == (GONE, None)]
        spelled = {fold(p) for p in before}
        self.folders = {"start": {}, "job": {}}
        for p in [*(p for path in self.back for p in upward(os.path.dirname(path))), *made]:
            start, job = before.get(p), now[p] if p in now else before.get(p)
            if start is not None:
                self.folders["start"][p] = start
            if job is not None and (start is not None or fold(p) not in spelled):  # else it was there under another spelling
                self.folders["job"][p] = job

    def in_index(self):
        """Files that go back in the project but stay staged in git, because the job staged them."""
        if not self.repo.commit("HEAD"):
            return []
        staged = self.repo.run("diff-index", "--cached", "--name-only", "-z", "--relative", "HEAD", cap=footprint.SCAN_BYTES)[0].split("\0")
        return [p for p in staged if p in self.back and p not in self.rec.start["staged"]]

    def told(self):
        return {"why": self.why, "back": [{"path": f["path"], "how": f["how"]} for f in self.back.values()], "stays": self.stays,
                "staged": self.staged, "ignored": self.ignored}


# What is saved

def put(path, data):
    """Bytes that only you can read, on the disk for good before anything that relies on them."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fresh = path.with_name(path.name + ".tmp")
    with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(fresh, path)


def journal(run):
    try:
        found = json.loads((run.dir / "undo" / "journal.json").read_text())
        return found if isinstance(found, dict) else None
    except (OSError, ValueError):
        return None


def save(run, j):
    put(run.dir / "undo" / "journal.json", json.dumps(j, indent=1).encode())


PATCHES = ("changes.patch", "changes-2.patch")


def patches(run, files, repo):
    """The job's changes to these files as a patch. `git apply` can't change only the case of a name in one go: it finds the old file
    under the new name. So such new names are in a second patch, for after the first."""
    named = {}
    for f in files:
        named.setdefault(fold(f["path"]), []).append(f)
    second = [f for f in files if len(named[fold(f["path"])]) > 1 and f["job"]["type"] != "gone"]
    for name, some in zip(PATCHES, ([f for f in files if f not in second], second)):
        if some:
            put(run.dir / "undo" / name, patch(run, some, repo))
        else:
            (run.dir / "undo" / name).unlink(missing_ok=True)


def patch(run, files, repo):
    """These files as one patch, binary ones too. Its paths are from the top of the repository: `git apply` wants that in a folder of
    one too."""
    batches, out = [], b""
    for f in files:
        name = fold(f["path"])
        own = os.path.basename(name) == ".gitattributes"  # git would follow it for the files next to it, and change their line endings
        into = next((b for b in batches if name not in b and not own and None not in b), None)
        if into is None:
            into = {}
            batches.append(into)
        into[name] = f
        if own:
            into[None] = None  # nothing else goes in with it
    for batch in batches:
        with tempfile.TemporaryDirectory(prefix="baton-undo-") as tmp:
            for side, folder in (("start", "a"), ("job", "b")):
                os.mkdir(os.path.join(tmp, folder))
                for f in filter(None, batch.values()):
                    if f[side]["type"] != "gone":
                        full = Path(tmp, folder, repo.prefix + f["path"])
                        full.parent.mkdir(parents=True, exist_ok=True)
                        write(full, f[side], (run.dir / "undo" / "files" / f[side]["hash"]).read_bytes())
            git = Git(Path(tmp))
            git.settings = dict(repo.settings, **{"core.autocrlf": "false", "core.attributesFile": os.devnull, "core.fileMode": "true", "core.symlinks": "true"})
            code, raw, cut = git.start(["diff", "--no-index", "--binary", "--full-index", "--no-renames", "--no-prefix", "--no-ext-diff",
                                        "--no-textconv", "--no-color", "--", "a", "b"], cap=PATCH)
            if code not in (0, 1) or cut:
                raise OSError("git couldn't write the patch")
            out += raw
    return out


def write(full, state, data):
    """A new file or link with exactly these bytes and permissions."""
    if state["type"] == "link":
        os.symlink(os.fsdecode(data), full)
        return
    with open(os.open(full, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fchmod(f.fileno(), state["mode"])
        os.fsync(f.fileno())


# Doing it

class Carry:
    """Does what the journal says, from wherever an earlier try got to. Every new version is first written next to its file, so that a
    full disk shows before anything changes. Then created files are removed and the others are swapped in whole."""

    def __init__(self, run, j):
        self.run, self.j, self.root, self.sha = run, j, j["root"], footprint.sha_of(j)
        self.was, self.to = SIDES[j["way"]]
        self.todo, self.why = [f for f in j["files"] if f["todo"]], {}

    def work(self):
        self.sweep()
        units = {}
        for f in self.todo:
            units.setdefault(fold(f["path"]), []).append(f)
        for step in (self.ready, self.remove, self.swap):
            units = {name: unit for name, unit in units.items() if self.together(unit, step)}
        self.tidy()
        return self.close()

    def together(self, unit, step):
        """One step for the files of one name, however it's spelled. When one of them can't, all are left."""
        try:
            moved = [f for f in unit if not self.there(f)]  # all are looked at before one is touched
            for f in moved:
                step(f)
            return True
        except (Left, OSError) as e:
            why = str(e) if isinstance(e, Left) else f"it couldn't be written ({e.strerror or type(e).__name__})"
            self.why.update({f["path"]: why for f in unit})
            return False

    def there(self, f):
        """Whether a file is where it should be already. Left when it's neither that nor what it was."""
        now = here(self.root, f["path"], self.sha)
        if equal(now, f[self.to]):
            return True
        if not equal(now, f[self.was]):
            raise Left(JUST)
        return False

    def full(self, f):
        return os.path.join(self.root, f["path"])

    def spare(self, f):
        """Where a new version waits. The name is the same after a crash, so none is ever left behind."""
        return os.path.join(self.root, os.path.dirname(f["path"]), f".baton-undo-{self.run.id}-{f['n']}")

    def ready(self, f):
        to = f[self.to]
        if to["type"] == "gone":
            return
        try:
            data = (self.run.dir / "undo" / "files" / to["hash"]).read_bytes()
        except OSError:
            raise Left(DAMAGED)
        if footprint.blob(self.sha, data) != to["hash"]:
            raise Left(DAMAGED)
        self.make(os.path.dirname(f["path"]))
        write(self.spare(f), to, data)

    def remove(self, f):
        if f[self.to]["type"] == "gone":
            os.unlink(self.full(f))

    def swap(self, f):
        if f[self.to]["type"] == "gone":
            return
        now = here(self.root, f["path"], self.sha)
        if now.get("twin"):
            raise Left(CASE)
        if now["type"] == "file":
            alone(self.root, f["path"])
        os.replace(self.spare(f), self.full(f))

    def make(self, folder):
        for p in reversed(list(upward(folder))):
            full = os.path.join(self.root, p)
            if not os.path.lexists(full):
                os.mkdir(full)
                if p in self.j["folders"][self.to]:
                    os.chmod(full, self.j["folders"][self.to][p])

    def tidy(self):
        """Folders: remove the ones this side doesn't have, if they're empty, and make the ones it has."""
        have, had = (self.j["folders"][side] for side in (self.to, self.was))
        for p in sorted(set(had) - set(have), reverse=True):  # the inner ones first
            try:
                if p in self.j["about"] and here(self.root, p, self.sha)["type"] == "folder":
                    os.rmdir(os.path.join(self.root, p))
            except (Left, OSError):
                pass  # something is in it
        for p in sorted(set(have) - set(had)):
            try:
                now = here(self.root, p, self.sha)
                if p in self.j["about"] and now["type"] == "gone" and not now.get("twin"):
                    self.make(p)
            except (Left, OSError):
                pass

    def sweep(self):
        for f in self.todo:
            with contextlib.suppress(OSError):
                os.unlink(self.spare(f))

    def close(self):
        """Look at everything once more, and save what came of it."""
        self.sweep()
        for f in self.todo:
            f.pop("why", None)
            try:
                back = equal(here(self.root, f["path"], self.sha), f[self.to])
            except Left:
                back = False
            if back:
                f["at"] = self.to
            else:
                f["why"] = self.why.get(f["path"], AGAIN)
        self.j["state"] = "done"
        save(self.run, self.j)
        return told(self.run, self.j)


def told(run, j):
    """What came of the last undo, or of the last time the job's changes were put back again: {"way", "state", "why", "back",
    "stays", "staged", "ignored", "patches", "redo"}. "patches" are files for `git apply`, in this order. "redo" is whether there are
    files whose changes can be put back again."""
    todo, saved = [f for f in j["files"] if f["todo"]], [run.dir / "undo" / name for name in PATCHES]
    return {"way": j["way"], "state": j["state"], "why": None,
            "back": [{"path": f["path"], "how": f["how"]} for f in todo if f["at"] == SIDES[j["way"]][1]],
            "stays": [{"path": f["path"], "how": f["how"], "why": f["why"]} for f in todo if f.get("why")] + j["stays"],
            "staged": j["staged"], "ignored": j["ignored"], "patches": [str(p) for p in saved if p.exists()],
            "redo": any(f["at"] == "start" for f in j["files"])}


@contextlib.contextmanager
def turn():
    """One at a time, also between two batons. The system gives it up when the process ends, however it ends."""
    runs.home().mkdir(parents=True, exist_ok=True)
    with open(runs.home() / "undo.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def ended_at(run):
    return (footprint.ended(run) or {}).get("at")


def complete(run, j):
    """Finish what was cut off. When the job has gone on since, its files are its own again: only what is on disk is noted."""
    why = busy(run) or (None if os.path.isdir(j["root"]) else AWAY)  # a drive that isn't connected can come back
    if why:
        return dict(told(run, j), why=why)
    carry = Carry(run, j)
    if ended_at(run) != j["ended"]:
        carry.why = {f["path"]: WENT_ON for f in carry.todo}
        return carry.close()
    return carry.work()


# What others call

def survey(run):
    """What an undo would do now, without doing it: {"why", "back": [{"path", "how"}], "stays": [{"path", "how", "why"}], "staged",
    "ignored"}. "how" is what the job did: new, changed or deleted. "why" is set when nothing can be put back. "staged" are files
    that go back but stay staged in git, "ignored" what git ignores that may have changed too."""
    return Survey(runs.Run(run.dir)).told()


def undo(run):
    """Put back what can be put back. Returns what `told` says. With "why" nothing was touched. Finishes one that was cut off."""
    with turn():
        run = runs.Run(run.dir)
        old = journal(run)
        if old and old["state"] == "going":
            done = complete(run, old)
            if done["why"] or old["way"] == "undo":
                return done
        old = old or {"files": [], "folders": {"start": {}, "job": {}}}
        seen = Survey(run, save=True)
        files = [*({k: f[k] for k in ("path", "how", "start", "job", "at")} | {"todo": True} for f in seen.back.values()),
                 *(dict(f, todo=False) for f in old["files"] if f["at"] == "start" and f["path"] not in seen.back)]
        j = {"way": "undo", "state": "going", "at": time.time(), "ended": ended_at(run), "stays": seen.stays, "staged": seen.staged,
             "ignored": seen.ignored, "files": [dict(f, n=n) for n, f in enumerate(files)]}
        if not seen.back:
            return dict(told(run, dict(j, state="done")), why=seen.why)
        j.update(root=seen.rec.root, sha=seen.rec.start["sha"], about=[*seen.folders["start"], *seen.folders["job"]],
                 folders={side: {**old["folders"][side], **seen.folders[side]} for side in ("start", "job")})
        try:
            patches(run, j["files"], seen.repo)
            save(run, j)
        except (OSError, No) as e:
            why = f"the job's version couldn't be saved first ({type(e).__name__})"
            return {**seen.told(), "way": "undo", "state": "done", "why": why, "back": [], "patches": [], "redo": any(f["at"] == "start" for f in files),
                    "stays": [{"path": f["path"], "how": f["how"], "why": why} for f in seen.back.values()] + seen.stays}
        return Carry(run, j).work()


def redo(run):
    """Put the job's changes back again, in the files that are still as the undo left them. Returns the same as `undo`."""
    with turn():
        run = runs.Run(run.dir)
        j = journal(run)
        if j and j["state"] == "going":
            done = complete(run, j)
            if done["why"] or j["way"] == "redo":
                return done
        if not j or not any(f["at"] == "start" for f in j["files"]):
            return {"way": "redo", "state": "done", "why": NOTHING, "back": [], "stays": [], "staged": [], "ignored": [], "patches": [], "redo": False}
        why = busy(run)
        if why:
            return dict(told(run, dict(j, way="redo", files=[dict(f, todo=False) for f in j["files"]], stays=[])), why=why)
        for f in j["files"]:
            f["todo"] = f["at"] == "start"
        j.update(way="redo", state="going", at=time.time(), ended=ended_at(run), stays=[], staged=[], ignored=[],
                 about=[*j["folders"]["start"], *j["folders"]["job"]])
        try:
            save(run, j)
        except OSError as e:
            return dict(told(run, dict(j, files=[dict(f, todo=False) for f in j["files"]])), state="done", why=f"it couldn't be noted first ({type(e).__name__})")
        return Carry(run, j).work()


def finish(run):
    """Finish an undo, or the other way round, that was cut off. None when there's none. With "why" it's still waiting."""
    with turn():
        run = runs.Run(run.dir)
        j = journal(run)
        return complete(run, j) if j and j["state"] == "going" else None


def unfinished():
    """The runs with an undo, or the other way round, that was cut off or is being done right now. `finish` waits for the second."""
    out = []
    for path in sorted((runs.home() / "runs").glob("*/undo/journal.json")):
        try:
            run = runs.Run(path.parent.parent)
        except (OSError, ValueError):
            continue
        if (journal(run) or {}).get("state") == "going":
            out.append(run)
    return out


def last(run):
    """What came of the last one, or None."""
    j = journal(run)
    return told(run, j) if j else None


def built_on(run, paths):
    """The other jobs that started with this job's changes to these files in place, oldest first: [{"run", "status", "files"}]. What
    they made may need those changes. `paths` are the ones that can go back, so only this job changed them."""
    rec, out = footprint.usable(run), []
    for other in runs.all_runs() if rec else ():
        root = os.path.realpath(other.state["project"])
        if other.id == run.id or other.state.get("created", 0) < rec.start["at"] or not {root, rec.root} & {os.path.commonpath([root, rec.root])}:
            continue
        theirs = footprint.usable(other)
        files = []
        for path in paths if theirs else ():
            there = footprint.within(theirs.root, os.path.join(rec.root, path))
            had, start = theirs.before(there)[0] if there else None, rec.before(path)[0]
            if had and start and not footprint.same(had, start):
                files.append(path)
        if files:
            out.append({"run": other.id, "status": other.state["status"], "files": files})
    return out
