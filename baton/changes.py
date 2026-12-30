"""What a job changed, line by line, compared with how the project was when the job started.

At the start baton notes the commit and copies the files that already had uncommitted changes into the run's folder, so
changes that were there before never count as the job's. While the job runs, and once more when it ends, each file its
workers touched is compared with that. The run's own baton does this, never the page, which only reads the result:

  start/base.json    the commit, and which files were copied or left out, and why
  start/files/       the copies
  changes.json       the counts: {"at", "files": [{"path", "how", "added", "removed", "why", "shared"}]}
  changes.diff.json  the lines themselves: {path: diff}

footprint.py notes the rest of the project next to this, and uses these copies.

Only git's own answers are used, through reader.py's git, which can't change anything or run another program. A count
baton can't be sure of is left unknown, with the reason.
"""
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import footprint, runs
from .reader import BIG, Git, No, shown

COPIED = 60_000_000      # bytes of copies per job
COPIES = 3000            # files
FILES = 1500             # files counted per job
DIFF_EACH, DIFF_ALL = 200_000, 3_000_000  # characters of diff kept
EVERY = 3                # seconds between counts while a job runs, or longer when counting is slow
HIDDEN = "a hidden file, so it isn't looked at"
NO_GIT = "the project isn't in git"


def begin(run):
    """Note how the project is now. Never stops a job from starting: what can't be noted is unknown later."""
    folder = run.dir / "start"
    try:
        if (folder / "base.json").exists():
            return
        (folder / "files").mkdir(parents=True, exist_ok=True)
        base = {"at": time.time(), "commit": None, "files": {}, "why": None, "cut": False}
        root = Path(run.state["project"]).resolve()
        repo = Git.of(root)
        if not repo:
            base["why"] = NO_GIT
        else:
            base["commit"] = repo.commit("HEAD")
            _, entries, base["cut"] = repo.status()
            room = COPIED
            for path in dict.fromkeys(p for e in entries for p in (e["path"], e["old"]) if p):
                if not shown(path):
                    base["files"][path] = {"why": HIDDEN}
                    continue
                kind, data = look(root, path, BIG)
                if kind == "file" and (len(data) > room or len(base["files"]) >= COPIES):
                    kind, data = "too many uncommitted changes to copy", None
                if data is None:
                    base["files"][path] = {"gone": True} if kind == "gone" else {"why": kind}
                    continue
                room -= len(data)
                name = f"{len(base['files']):05}"
                (folder / "files" / name).write_bytes(data)
                base["files"][path] = {"copy": name}
    except (OSError, No, ValueError, UnicodeError) as e:
        base = {"at": time.time(), "commit": None, "files": {}, "why": f"git couldn't be read when it started ({type(e).__name__})", "cut": False}
    try:
        runs.save_private(folder / "base.json", base)
    except OSError:
        pass


def look(root, path, most):
    """('file', its bytes), ('gone', None), or (why it can't be read, None). A link counts as the path it holds, like in git."""
    full = root / path
    try:
        if root not in (full.parent.resolve() / "x").parents:
            return "outside the project", None
        if any((p / ".git").exists() for p in full.parents if root in p.parents):
            return "in a repository of its own", None
        found = os.lstat(full)
        if stat.S_ISLNK(found.st_mode):
            return "file", os.readlink(full).encode("utf-8", "surrogateescape")
        if stat.S_ISDIR(found.st_mode):
            return "folder", None
        if not stat.S_ISREG(found.st_mode):
            return "not a normal file", None
        if found.st_size > most:
            return "too big", None
        return "file", full.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return "gone", None
    except OSError:
        return "it can't be read", None


class Counter:
    """Counts one run's changes. `seen` is kept between counts, so only files that changed since are compared again."""

    def __init__(self, run):
        self.run, self.seen = run, {}
        self.root = Path(run.state["project"]).resolve()
        self.repo = self.base = self.secret = None
        self.unsure = False  # whether the history was too big to check for hidden files under other names
        self.lock = threading.Lock()

    def ready(self):
        if self.base is None:
            self.base = json.loads((self.run.dir / "start" / "base.json").read_text())
            if not self.base["why"]:
                self.repo = Git.of(self.root)
        return self.base

    def count(self):
        """Compare every file the job touched and save the counts. Quietly does nothing for a run from before baton counted."""
        with self.lock:
            try:
                base = self.ready()
            except (OSError, ValueError, No):
                return None
            others, out, diffs, room = self.others(), [], {}, DIFF_ALL
            for path in self.touched()[:FILES]:
                try:
                    one = self.one(path, base)
                except (OSError, No, ValueError, subprocess.SubprocessError):
                    one = {"how": "changed", "why": "it couldn't be compared"}
                if not one:
                    continue
                diff = "" if self.unsure else one.get("diff")
                if diff:
                    diffs[path] = diff[:min(DIFF_EACH, room)] + ("" if len(diff) <= min(DIFF_EACH, room) else "\n(cut short)")
                    room = max(0, room - len(diff))
                out.append(dict({k: v for k, v in one.items() if k != "diff"}, path=path, **({"shared": True} if path in others else {})))
            result = {"at": time.time(), "files": out}
            try:
                runs.save_private(self.run.dir / "changes.diff.json", diffs)
                runs.save_private(self.run.dir / "changes.json", result)
            except OSError:
                return None
            return result

    def touched(self):
        """The project's files this job's workers changed, with a folder as the files in it."""
        out = []
        for path in self.run.files_touched():
            path = os.path.normpath(path)
            if os.path.isabs(path) or path == ".." or path.startswith("../") or path == "." or path == "?":
                continue
            out += self.inside(path) if self.is_folder(path) else [path]
        return list(dict.fromkeys(out))

    def is_folder(self, path):
        full = self.root / path
        if full.is_dir() and not full.is_symlink():
            return True
        return bool(not os.path.lexists(full) and self.repo and self.base["commit"] and self.repo.start(["ls-tree", "-d", self.base["commit"], "--", path])[1])

    def inside(self, path):
        """What was in a folder at the start, and what is in it now that git doesn't ignore."""
        was = [p for p in self.base["files"] if p.startswith(path + "/")]
        now = []
        if self.repo:
            if self.base["commit"]:
                was += [p for p in self.repo.run("ls-tree", "-r", "-z", "--name-only", self.base["commit"], "--", path + "/")[0].split("\0") if p]
            now = [p for p in self.repo.run("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", path + "/")[0].split("\0") if p]
        return [p for p in dict.fromkeys(was + now) if (self.root / p).exists() or p in was][:FILES]

    def one(self, path, base):
        """How one file differs from the start, or None when it doesn't."""
        if not shown(path) or path in self.secrets():
            return {"how": "changed", "why": HIDDEN}
        try:
            found = os.lstat(self.root / path)
            mark = (found.st_mtime_ns, found.st_size, found.st_ino)
        except OSError:
            found, mark = None, None
        if path in self.seen and self.seen[path][0] == mark:
            return self.seen[path][1]
        answer = self.compare(path, base, found)
        self.seen[path] = (mark, answer)
        return answer

    def compare(self, path, base, found):
        kind, now = look(self.root, path, BIG)
        if base["why"]:
            return {"how": "changed" if kind != "gone" else "deleted", "why": base["why"]}
        if kind not in ("file", "gone"):
            return {"how": "changed", "why": kind}
        was, why = self.was(path, base)
        if why:
            return {"how": "changed" if kind != "gone" else "deleted", "why": why}
        if was is None and kind == "gone":
            return None  # made and removed again, or never there
        if was is None:
            if self.repo.start(["ls-files", "--others", "--ignored", "--exclude-standard", "--", path])[1]:
                return {"how": "changed", "why": "git ignores it"}
            if getattr(found, "st_birthtime", base["at"]) < base["at"] - 1:
                return {"how": "changed", "why": "it was there before, but not in git"}
        elif now is not None:
            if now == was:
                return None
            if b"\r\n" in now and b"\r\n" not in was:  # git may turn line ends around on its way to disk
                now = now.replace(b"\r\n", b"\n")
        how = "new" if was is None else "deleted" if now is None else "changed"
        if any(b"\0" in x[:8000] for x in (was, now) if x):
            return {"how": how, "why": "binary"}
        return dict(self.lines(was, now), how=how)

    def was(self, path, base):
        """(a file's bytes at the start, None), (None, None) when it wasn't there, or (None, why that's unknown)."""
        kept = base["files"].get(path)
        if kept:
            if "copy" in kept:
                return (self.run.dir / "start" / "files" / kept["copy"]).read_bytes(), None
            return None, kept.get("why")
        if base["cut"]:
            return None, "too many uncommitted changes to list"
        if not base["commit"]:
            return None, None
        code, raw, cut = self.repo.start(["cat-file", "blob", f"{base['commit']}:{self.repo.prefix}{path}"], cap=BIG)
        if cut:
            return None, "too big"
        if code:
            if not self.repo.commit(base["commit"]):
                return None, "the commit it started from is gone"
            return None, None
        if raw.startswith(b"version https://git-lfs"):
            return None, "kept in Git LFS"
        return raw, None

    def lines(self, was, now):
        """{'added', 'removed', 'diff'} between two texts, counted by git."""
        with tempfile.TemporaryDirectory(prefix="baton-diff-") as tmp:
            sides = []
            for name, data in (("a", was), ("b", now)):
                if data is None:
                    sides.append(os.devnull)
                else:
                    Path(tmp, name).write_bytes(data)
                    sides.append(str(Path(tmp, name)))
            _, raw, cut = self.repo.start(["diff", "--no-index", "--numstat", "--patch", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "--", *sides], cap=8 * BIG)
        text = raw.decode(errors="replace")
        m = re.match(r"(\d+)\t(\d+)\t", text)
        if not m:
            return {"added": 0, "removed": 0} if not text.strip() else {"why": "it couldn't be compared"}
        at = text.find("\n@@")
        return {"added": int(m.group(1)), "removed": int(m.group(2)), "diff": text[at + 1:].rstrip("\n") if at >= 0 and not cut else ""}

    def secrets(self):
        """Files that hold, or once held, a hidden file under another name, as the chat's reader sees it. It can take a while in a big
        repository, so it's looked up once, away from the job's start, and the copies of such files are removed then."""
        if self.secret is None:
            self.secret = set()
            if self.repo:
                found = self.repo.secrets(None)
                self.unsure = found is None  # then the counts stand, but no lines are kept to show
                self.secret = {self.repo.inner(p) for p in found or ()}
                for path, kept in self.base["files"].items():
                    if "copy" in kept and path in self.secret:
                        (self.run.dir / "start" / "files" / kept["copy"]).unlink(missing_ok=True)
                        self.base["files"][path] = {"why": HIDDEN}
                runs.save_private(self.run.dir / "start" / "base.json", self.base)
                footprint.forget(self.run, self.secret)  # the whole project's record may have copies of them too
        return self.secret

    def others(self):
        """The files another job in this project edited while this one was going, by the times baton saw."""
        since, out = self.base["at"], set()
        for gone in footprint.handed(self.run).values():  # jobs that were cleared away since
            out.update(filter(None, (footprint.within(self.root, full) for full, edit in gone["edits"] if edit["t"] >= since)))
        try:
            folders = [e.path for e in os.scandir(runs.home() / "runs") if e.is_dir() and e.name != self.run.id]
        except OSError:
            return out
        for folder in folders:
            try:
                if os.stat(os.path.join(folder, "state.json")).st_mtime < since:
                    continue
                s = runs.Run(folder).state
            except (OSError, ValueError):
                continue
            if s["project"] == self.run.state["project"]:
                out.update(os.path.normpath(x["edit"]) for a in s["attempts"] for x in a.get("actions", []) if "edit" in x and x["t"] >= since)
        return out


class Live:
    """Counts again, on a thread of its own, soon after a worker changed something. The worker is never held up."""

    def __init__(self, run):
        self.counter, self.changed, self.over = Counter(run), threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def work(self):
        while True:
            self.changed.wait()
            if self.over.is_set():
                return
            self.changed.clear()
            began = time.time()
            try:
                self.counter.count()
            except Exception:  # a count is never worth a job
                pass
            self.over.wait(max(EVERY, 4 * (time.time() - began)))

    def close(self):
        """The last count, with everything in it."""
        self.over.set()
        self.changed.set()
        self.thread.join(60)
        try:
            self.counter.count()
        except Exception:
            pass


def count(run):
    """One count from scratch, for a run whose own baton can't do it any more."""
    try:
        return Counter(run).count()
    except Exception:
        return None
