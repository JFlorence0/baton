"""Putting back what a job changed: the seven rules, the special cases, a stop after every step, and the same in reverse."""
import contextlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app_helpers
from helpers import ROOT
from test_footprint import Job, RecordTest, git

sys.path.insert(0, str(ROOT))
from baton import changes, footprint, jobs, runs, undo  # noqa: E402


class Cut(BaseException):
    """What a kill looks like from inside."""


@contextlib.contextmanager
def cut_after(steps):
    """The end right after this many changes on disk, the ones in the run's folder too. Nothing that comes later happens."""
    left = [steps]

    def until(real):
        def call(*args, **kw):
            if left[0] < 1:
                raise Cut
            left[0] -= 1
            return real(*args, **kw)
        return call
    with contextlib.ExitStack() as stack:
        for name in ("replace", "unlink", "mkdir", "rmdir", "symlink"):
            stack.enter_context(mock.patch.object(os, name, until(getattr(os, name))))
        yield


def tree(folder):
    """Everything in a project but git's own files: {path: (permissions, what's in it)}."""
    out = {}
    for at, folders, files in os.walk(folder):
        folders[:] = [f for f in folders if f != ".git"]
        for name in folders + files:
            full = os.path.join(at, name)
            found, path = os.lstat(full), os.path.relpath(full, folder)
            if stat.S_ISLNK(found.st_mode):
                out[path] = ("link", os.readlink(full))
            else:
                out[path] = (stat.S_IMODE(found.st_mode), Path(full).read_bytes() if stat.S_ISREG(found.st_mode) else None)
    return out


class UndoTest(RecordTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = str(self.tmp)  # so a cut leaves nothing outside the test's own folder

    def read(self, path):
        return (self.project / path).read_text()

    def tree(self):
        return tree(self.project)

    def told(self, got):
        return {f["path"]: f["how"] for f in got["back"]}, {f["path"]: f["why"] for f in got["stays"]}

    def apply(self, job, want, where=None):
        found = undo.last(job.run)["patches"]
        self.assertEqual([os.path.basename(p) for p in found], want)
        for patch in found:
            p = subprocess.run(["git", "apply", patch], cwd=where or self.project, capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stderr), (0, ""))

    def undo(self, job, stop=True):
        """({path: what the job had done}, {path: why it stays}) of an undo that has to come out as the list before it said."""
        if stop:
            job.stop()
        said = undo.survey(job.run)
        got = undo.undo(job.run)
        self.assertEqual((self.told(got), got["why"]), (self.told(said), said["why"]))
        return self.told(got)

    def stays(self, job, path, why, stop=True):
        """This file is left exactly as it is, for this reason."""
        before = self.tree().get(path)
        back, stays = self.undo(job, stop)
        self.assertEqual((stays.get(path), path in back), (why, False))
        self.assertEqual(self.tree().get(path), before)
        return back


class Rules(UndoTest):
    """One for each of the seven. sub/deep.txt goes back every time, so it's the rule that keeps the other file."""

    def job(self):
        job = Job(self.project)
        job.edit("sub/deep.txt", "the job's\n")
        return job

    def only(self, job, path, why, stop=True):
        self.assertEqual(self.stays(job, path, why, stop), {"sub/deep.txt": "changed"})
        self.assertEqual(self.read("sub/deep.txt"), "deep\n")

    def test_1_no_recorded_edit(self):
        job = self.job()
        self.put("old.txt", "by a script\n")
        self.only(job, "old.txt", footprint.UNSURE)

    def test_2_not_as_it_was_right_after_the_jobs_last_edit(self):
        job = self.job()
        job.edit("old.txt", "two\n")
        self.put("old.txt", "two, formatted\n")
        self.only(job, "old.txt", footprint.UNSURE)

    def test_3_another_job_edited_it_too(self):
        other, job = Job(self.project), self.job()
        other.edit("old.txt", "the other's\n")
        job.edit("old.txt", "two\n")
        other.stop()
        self.only(job, "old.txt", footprint.SHARED)

    def test_4_it_changed_while_the_job_was_stopped(self):
        job = self.job()
        job.stop()
        self.put("old.txt", "yours\n")
        job.go_on()
        job.edit("old.txt", "yours, and the job's\n")
        self.only(job, "old.txt", footprint.STOPPED)

    def test_5_it_changed_after_the_job_stopped(self):
        job = self.job()
        job.edit("old.txt", "two\n")
        job.stop()
        self.put("old.txt", "two\nyours\n")
        self.only(job, "old.txt", undo.LATER, stop=False)

    def test_6_how_it_was_at_the_start_isnt_known_exactly(self):
        self.put("big.txt", "x" * 2_100_000)
        self.put("x.log", "ignored\n")
        self.put("mine.txt", "mine\n")
        job = self.job()
        for path in ("big.txt", "x.log", "mine.txt"):
            job.edit(path, "two\n")
        job.edit(".gitignore", "ignored/\n")  # so x.log looks new, but it was there
        (job.run.dir / "start" / "files" / job.start["files"]["mine.txt"]["copy"]).write_text("damaged\n")
        back, stays = self.undo(job)
        self.assertEqual(back, {"sub/deep.txt": "changed", ".gitignore": "changed"})
        self.assertEqual(stays, {"big.txt": "too big", "x.log": footprint.IGNORED, "mine.txt": undo.DAMAGED})
        self.assertEqual({self.read(p) for p in stays}, {"two\n"})

    def test_7_it_was_committed(self):
        job = self.job()
        job.edit("old.txt", "two\n")
        job.edit("new.txt", "new\n")
        git(self.project, "add", "old.txt", "new.txt")
        git(self.project, "commit", "-qm", "the job's")
        job.stop()
        self.stays(job, "new.txt", undo.COMMITTED, stop=False)
        self.assertEqual((self.read("old.txt"), self.read("sub/deep.txt")), ("two\n", "deep\n"))


class Back(UndoTest):
    def setUp(self):
        super().setUp()
        self.put("run.sh", "#!/bin/sh\n")
        os.chmod(self.project / "run.sh", 0o755)
        self.put("away/a.txt", "a\n")
        self.put("away/in/b.bin", b"\0\xff\r\n\0")
        os.symlink("old.txt", self.project / "link")
        self.commit()
        self.put("old.txt", "one\nmine\n")  # yours, from before the job
        self.put("mine.txt", "mine\n")
        os.chmod(self.project / "mine.txt", 0o600)

    def everything(self):
        """A job that changed files in every way there is."""
        job = Job(self.project)
        job.edit("old.txt", "one\nmine\nthe job's\n")
        job.edit("mine.txt", "the job's\n")
        job.edit("run.sh", "#!/bin/sh\necho\n")
        job.edit("made/deep/new.txt", "new\n")
        (self.project / "made" / "x.bin").write_bytes(b"\0\1\2")
        job.told("made/x.bin")
        shutil.rmtree(self.project / "away")
        job.told("away")
        (self.project / "link").unlink()
        os.symlink("gone.txt", self.project / "link")
        job.told("link")
        os.rename(self.project / "gone.txt", self.project / "GONE.txt")
        job.told("gone.txt", "GONE.txt")
        job.stop()
        return job

    CHANGED = {"old.txt": "changed", "mine.txt": "changed", "run.sh": "changed", "made/deep/new.txt": "new", "made/x.bin": "new",
               "away/a.txt": "deleted", "away/in/b.bin": "deleted", "link": "changed", "gone.txt": "deleted", "GONE.txt": "new"}

    def test_everything_is_exactly_as_it_was_and_then_exactly_as_the_job_left_it(self):
        before = self.tree()
        job = self.everything()
        after = self.tree()
        self.assertEqual(self.undo(job, stop=False), (self.CHANGED, {}))
        self.assertEqual(self.tree(), before)
        self.assertEqual(undo.last(job.run)["redo"], True)
        got = undo.redo(job.run)
        self.assertEqual((self.told(got), got["why"], got["redo"]), ((self.CHANGED, {}), None, False))
        self.assertEqual(self.tree(), after)
        self.assertEqual(self.undo(job, stop=False), (self.CHANGED, {}))  # and once more
        self.assertEqual(self.tree(), before)
        self.assertEqual(undo.undo(job.run)["back"], [])  # there's nothing left to do

    def test_the_patch_is_a_second_way_to_get_the_changes(self):
        job = self.everything()
        after = {p: x for p, x in self.tree().items() if p != "mine.txt"}
        undo.undo(job.run)
        self.apply(job, ["changes.patch", "changes-2.patch"])
        mine = self.tree().pop("mine.txt")
        self.assertEqual(({p: x for p, x in self.tree().items() if p != "mine.txt"}, mine[1]), (after, b"the job's\n"))  # git doesn't keep a 600

    def test_the_patch_with_odd_settings_and_line_endings(self):
        git(self.project, "config", "core.autocrlf", "true")
        self.put(".gitattributes", "* text eol=crlf\n*.odd filter=odd\n")
        git(self.project, "config", "filter.odd.clean", f"touch {self.tmp / 'ran'}; cat")
        self.put("win.txt", b"a\r\nb\r\n")
        job = Job(self.project)
        job.edit(".gitattributes", "* text eol=crlf\n*.odd filter=odd\n# the job\n")
        (self.project / "win.txt").write_bytes(b"a\r\nb\nc\r\n")
        (self.project / "x.odd").write_bytes(b"odd\n")
        job.told("win.txt", "x.odd")
        job.stop()
        self.assertEqual(self.undo(job, stop=False)[1], {})
        self.assertEqual((self.project / "win.txt").read_bytes(), b"a\r\nb\r\n")
        said = (job.run.dir / "undo" / "changes.patch").read_bytes()
        self.assertIn(b" a\r\n-b\r\n+b\n+c\r\n", said)
        self.assertFalse((self.tmp / "ran").exists())

    def test_git_itself_is_only_read(self):
        def inside():
            return {p: p.read_bytes() for p in (self.project / ".git").rglob("*") if p.is_file()}
        job = Job(self.project)
        job.edit("run.sh", "the job's\n")
        git(self.project, "add", "run.sh")
        job.stop()
        before = inside()
        self.assertEqual(undo.survey(job.run)["staged"], ["run.sh"])
        self.assertEqual(undo.undo(job.run)["staged"], ["run.sh"])
        self.assertEqual(inside(), before)
        undo.redo(job.run)
        self.assertEqual(inside(), before)

    def test_a_new_folder_stays_when_something_of_yours_is_in_it(self):
        job = Job(self.project)
        job.edit("made/new.txt", "new\n")
        job.edit("made/deep/new.txt", "new\n")
        job.stop()
        self.put("made/yours.txt", "yours\n")
        self.undo(job, stop=False)
        self.assertEqual(sorted(p for p in self.tree() if p.startswith("made")), ["made", "made/yours.txt"])

    def test_an_empty_folder_that_was_there_stays(self):
        (self.project / "empty").mkdir()
        job = Job(self.project)
        job.edit("empty/new.txt", "new\n")
        self.undo(job)
        self.assertEqual(os.listdir(self.project / "empty"), [])

    def test_a_folder_that_changed_case_is_left(self):
        job = Job(self.project)
        os.rename(self.project / "sub", self.project / "Sub")
        job.told("sub", "Sub")
        if "Sub" not in os.listdir(self.project):
            self.skipTest("no such names here")
        after = self.tree()
        job.stop()
        got = undo.undo(job.run)
        if os.path.exists(self.project / "sub"):  # one folder under both names, as on most Macs
            self.assertEqual((got["back"], self.tree()), ([], after))
        else:
            self.assertEqual(self.read("sub/deep.txt"), "deep\n")

    def test_one_of_a_pair_that_differs_in_case_cant_so_both_stay(self):
        job = Job(self.project)
        os.rename(self.project / "gone.txt", self.project / "GONE.txt")
        job.told("gone.txt", "GONE.txt")
        job.stop()
        self.put("GONE.txt", "yours\n")
        after = self.tree()
        self.assertEqual(self.undo(job, stop=False), ({}, {"GONE.txt": undo.LATER, "gone.txt": undo.CASE}))
        self.assertEqual(self.tree(), after)

    def test_odd_names_and_a_project_in_a_folder_of_a_repository(self):
        inner = self.project / "sub"
        job = Job(inner)
        for name in ("a b\t'\"é.txt", "-rf", "line\nbreak.txt"):
            job.edit(name, "new\n")
        job.edit("deep.txt", "the job's\n")
        after = tree(inner)
        job.stop()
        back, stays = self.undo(job, stop=False)
        self.assertEqual((len(back), stays, list(tree(inner)), self.read("sub/deep.txt")), (4, {}, ["deep.txt"], "deep\n"))
        self.apply(job, ["changes.patch"], inner)
        self.assertEqual(tree(inner), after)

    def test_no_commits_yet(self):
        shutil.rmtree(self.project / ".git")
        git(self.project, "init", "-q")
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("new.txt", "x\n")
        self.undo(job)
        self.assertEqual((self.read("old.txt"), (self.project / "new.txt").exists()), ("one\nmine\n", False))


class Stays(UndoTest):
    def test_two_jobs_on_other_files_dont_get_in_each_others_way(self):
        one, two = Job(self.project), Job(self.project)
        one.edit("old.txt", "one's\n")
        two.edit("sub/deep.txt", "two's\n")
        two.stop()
        self.assertEqual(self.undo(one), ({"old.txt": "changed"}, {"sub/deep.txt": undo.OTHERS}))
        self.assertEqual((self.read("old.txt"), self.read("sub/deep.txt")), ("one\n", "two's\n"))

    def test_hidden_ignored_and_outside(self):
        self.put(".env", "KEY=very-secret\n")
        git(self.project, "add", "-f", ".env")
        self.put("ignored/a.txt", "x\n")
        job = Job(self.project)
        for path in (".env", "ignored/a.txt", "made.log", str(self.tmp / "else.txt")):
            job.edit(path, "KEY=very-secret, the job's\n")
        back, stays = self.undo(job)
        self.assertEqual(back, {})
        self.assertEqual(stays, {".env": changes.HIDDEN, "ignored/a.txt": footprint.IGNORED, "made.log": undo.IGNORED_NOW, str(self.tmp / "else.txt"): undo.OUTSIDE})
        self.assertNotIn(b"very-secret", job.kept())

    def test_new_files_that_are_too_big_or_too_many_to_save(self):
        job = Job(self.project)
        job.edit("big.txt", "x" * 2_100_000)
        job.edit("a.txt", "a" * 60)
        job.edit("b.txt", "b" * 60)
        job.stop()
        with mock.patch.object(changes, "COPIED", 100):
            back, stays = self.undo(job, stop=False)
        self.assertEqual((len(back), sorted(stays.values()), (self.project / "big.txt").exists()), (1, ["too big", "too many files to copy"], True))

    def test_a_file_that_became_a_folder_and_a_hard_link(self):
        job = Job(self.project)
        (self.project / "old.txt").unlink()
        job.told("old.txt")
        job.edit("old.txt/inside.txt", "x\n")
        job.edit("gone.txt", "the job's\n")
        os.link(self.project / "gone.txt", self.tmp / "same")
        job.stop()
        back, stays = self.undo(job, stop=False)
        self.assertEqual(stays["gone.txt"], undo.LINKED)
        self.assertIn("old.txt", stays)
        self.assertEqual((self.tmp / "same").read_text(), "the job's\n")

    def test_a_link_where_its_folder_was_is_never_followed(self):
        (self.tmp / "else").mkdir()
        (self.tmp / "else" / "deep.txt").write_text("the job's\n")
        job = Job(self.project)
        job.edit("sub/deep.txt", "the job's\n")
        job.stop()
        os.rename(self.project / "sub", self.tmp / "moved")
        os.symlink(self.tmp / "else", self.project / "sub")
        self.assertEqual(self.undo(job, stop=False), ({}, {"sub/deep.txt": undo.PLACE}))
        self.assertEqual((self.tmp / "else" / "deep.txt").read_text(), "the job's\n")

    def test_a_folder_that_cant_be_written(self):
        job = Job(self.project)
        job.edit("sub/deep.txt", "the job's\n")
        job.edit("old.txt", "the job's\n")
        job.stop()
        os.chmod(self.project / "sub", 0o500)
        self.addCleanup(os.chmod, self.project / "sub", 0o755)
        back, stays = self.told(undo.undo(job.run))
        self.assertEqual((back, list(stays)), ({"old.txt": "changed"}, ["sub/deep.txt"]))
        self.assertIn("couldn't be written", stays["sub/deep.txt"])
        self.assertEqual((self.read("old.txt"), self.read("sub/deep.txt")), ("one\n", "the job's\n"))

    def test_when_nothing_can_be_proved_nothing_is_touched(self):
        def without(break_it):
            job = Job(self.project)
            job.edit("old.txt", "two\n")
            job.stop()
            break_it(job)
            before = self.tree()
            back, stays = self.undo(job, stop=False)
            self.assertEqual((back, list(stays), self.tree()), ({}, ["old.txt"], before))
            self.assertFalse((job.run.dir / "undo" / "journal.json").exists())
            self.put("old.txt", "one\n")
            return stays["old.txt"]

        def running(job):
            job.run.state["status"] = "running"
            job.run.write_state()
        self.assertEqual(without(lambda job: (job.run.dir / "start" / "project.json.gz").unlink()), footprint.OLD)
        self.assertEqual(without(lambda job: (job.run.dir / "end.json").unlink()), footprint.RUNNING)
        self.assertEqual(without(running), undo.RUNNING)
        with mock.patch.object(undo, "committed", side_effect=undo.No("x")):
            self.assertIn("couldn't be compared", without(lambda job: None))
        with mock.patch.object(jobs, "left", return_value=[{"pid": 1}]):
            self.assertEqual(without(lambda job: None), undo.ALIVE)
        self.assertEqual(without(lambda job: (self.project / ".git").rename(self.tmp / "git-away")), changes.NO_GIT)

    def test_when_the_patch_cant_be_saved_nothing_is_touched(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.stop()
        with mock.patch.object(undo, "patches", side_effect=OSError("full")):
            got = undo.undo(job.run)
        self.assertIn("couldn't be saved first", got["why"])
        self.assertEqual((got["back"], self.read("old.txt"), undo.last(job.run)), ([], "two\n", None))

    def test_your_change_at_the_very_last_moment_is_kept(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("sub/deep.txt", "two\n")
        job.stop()
        real = undo.write

        def and_you(full, state, data):
            real(full, state, data)
            if str(full).startswith(str(self.project / ".baton-undo")):
                self.put("old.txt", "yours\n")
        with mock.patch.object(undo, "write", and_you):
            got = undo.undo(job.run)
        self.assertEqual(self.told(got), ({"sub/deep.txt": "changed"}, {"old.txt": undo.JUST}))
        self.assertEqual((self.read("old.txt"), [p for p in self.tree() if "baton" in p]), ("yours\n", []))

    def test_the_way_back_leaves_what_you_changed_since(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("new.txt", "new\n")
        self.undo(job)
        self.put("old.txt", "yours\n")
        got = undo.redo(job.run)
        self.assertEqual(self.told(got), ({"new.txt": "new"}, {"old.txt": undo.JUST}))
        self.assertEqual((self.read("old.txt"), self.read("new.txt"), got["redo"]), ("yours\n", "new\n", True))
        self.assertEqual(undo.redo(Job(self.project).run)["why"], undo.NOTHING)

    def test_a_job_that_goes_on_after_an_undo(self):
        """What was put back then isn't the job's any more, and a later undo keeps the way back for it."""
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.undo(job)
        job.run = runs.Run(job.run.dir)
        job.go_on()
        job.edit("sub/deep.txt", "two\n")
        self.assertEqual(self.undo(job), ({"sub/deep.txt": "changed"}, {}))
        self.assertEqual(self.told(undo.redo(job.run))[0], {"sub/deep.txt": "changed", "old.txt": "changed"})
        self.assertEqual((self.read("old.txt"), self.read("sub/deep.txt")), ("two\n", "two\n"))

    def test_jobs_that_started_with_these_changes(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("new.txt", "new\n")
        job.stop()
        later = Job(self.project)
        later.stop()
        inner = Job(self.project / "sub")
        inner.stop()
        paths = [f["path"] for f in undo.survey(job.run)["back"]]
        self.assertEqual(undo.built_on(job.run, paths), [{"run": later.run.id, "status": "stopped", "files": ["old.txt", "new.txt"]}])
        self.assertEqual(undo.built_on(later.run, paths), [])


class CutOff(UndoTest):
    """A stop after every single change on disk, in both directions."""

    def setUp(self):
        super().setUp()
        self.put("away/a.txt", "a\n")
        self.commit()
        self.before = self.tree()
        self.job = Job(self.project)
        self.job.edit("old.txt", "two\n")
        self.job.edit("made/new.txt", "new\n")
        shutil.rmtree(self.project / "away")
        self.job.told("away")
        os.rename(self.project / "gone.txt", self.project / "GONE.txt")
        self.job.told("gone.txt", "GONE.txt")
        self.job.stop()
        self.after, self.run_ = self.tree(), self.job.run
        self.files = {"old.txt", "made/new.txt", "away/a.txt", "gone.txt", "GONE.txt"}

    def every_step(self, do, start, goal):
        """`start` and `goal` are how the project is before and after. Both folders are put back between two tries."""
        kept = {self.project: self.tmp / "kept", self.run_.dir: self.tmp / "kept-run"}
        for real, copy in kept.items():
            shutil.copytree(real, copy, symlinks=True)
        steps = finished = 0
        while True:
            try:
                with cut_after(steps):
                    do(self.run_)
                break
            except Cut:
                pass
            with self.subTest(steps):
                if undo.unfinished():
                    finished += 1
                    got = undo.finish(self.run_)
                    self.assertEqual(({f["path"] for f in got["back"]}, got["stays"], got["why"]), (self.files, [], None))
                else:
                    self.assertEqual(self.tree(), start)  # nothing is touched before the journal is there
                    do(self.run_)
                self.assertEqual(self.tree(), goal)
                self.assertEqual((undo.unfinished(), undo.finish(self.run_)), ([], None))
            for real, copy in kept.items():
                shutil.rmtree(real)
                shutil.copytree(copy, real, symlinks=True)
            steps += 1
        self.assertEqual(self.tree(), goal)
        self.assertGreater(finished, 10)

    def test_undo(self):
        self.every_step(undo.undo, self.after, self.before)

    def test_putting_it_back_again(self):
        undo.undo(self.run_)
        self.every_step(undo.redo, self.before, self.after)

    def halfway(self):
        """Cut off when some files are back and some aren't."""
        def cut(carry, f):
            if f["path"] == "old.txt":
                raise Cut
            return real(carry, f)
        real = undo.Carry.swap
        with mock.patch.object(undo.Carry, "swap", cut), self.assertRaises(Cut):
            undo.undo(self.run_)
        self.assertEqual([r.id for r in undo.unfinished()], [self.run_.id])

    def test_what_you_changed_in_the_meantime_is_left(self):
        self.halfway()
        self.put("old.txt", "yours\n")
        got = undo.finish(self.run_)
        self.assertEqual(self.told(got)[1], {"old.txt": undo.JUST})
        self.assertEqual({f["path"] for f in got["back"]}, self.files - {"old.txt"})
        self.assertEqual({p: x for p, x in self.tree().items() if p != "old.txt"}, {p: x for p, x in self.before.items() if p != "old.txt"})
        self.assertEqual(self.read("old.txt"), "yours\n")

    def test_asking_again_finishes_it(self):
        self.halfway()
        got = undo.undo(self.run_)
        self.assertEqual(({f["path"] for f in got["back"]}, self.tree()), (self.files, self.before))

    def test_a_project_that_isnt_there_right_now_is_waited_for(self):
        self.halfway()
        self.project.rename(self.tmp / "unplugged")
        self.assertEqual((undo.finish(self.run_)["why"], len(undo.unfinished())), (undo.AWAY, 1))
        (self.tmp / "unplugged").rename(self.project)
        self.assertEqual((undo.finish(self.run_)["stays"], self.tree()), ([], self.before))

    def test_a_job_that_went_on_meanwhile_keeps_its_files(self):
        self.halfway()
        self.job.go_on()
        self.assertEqual(undo.finish(self.run_)["why"], undo.RUNNING)
        self.job.stop()
        got = undo.finish(self.run_)
        self.assertEqual(self.told(got)[1]["old.txt"], undo.WENT_ON)
        self.assertEqual((self.read("old.txt"), undo.unfinished()), ("two\n", []))
        self.assertEqual([p for p in self.tree() if "baton" in p], [])


class StopFully(app_helpers.AppTest):
    """With real processes and the pretend tools."""

    def setUp(self):
        super().setUp()
        (self.project / ".git").rmdir()
        (self.project / "old.txt").write_text("one\n")
        git(self.project, "init", "-q")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "x")
        env = mock.patch.dict(os.environ, BATON_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def hanging(self, **step):
        self.scenario(claude=[dict({"do": "hangs"}, **step), "ok"])
        run_id = self.start_outside()
        app_helpers.wait_for(lambda: (self.fake / "hanging").exists() and len((self.fake / "hanging").read_text().split()) == 2, what="the worker")
        app_helpers.wait_for(lambda: self.saved(run_id)["attempts"][-1]["files"], what="its edit")
        return runs.Run(self.home / "runs" / run_id), *map(int, (self.fake / "hanging").read_text().split())

    def gone(self, *pids):
        return not any(runs.started_at(pid) for pid in pids)

    def test_a_worker_that_ignores_a_polite_stop_is_gone_and_its_files_go_back(self):
        before = tree(self.project)
        run, worker, helper = self.hanging(stubborn=True)
        self.assertLessEqual({run.state["pid"], worker, helper}, {p["pid"] for p in jobs.left(run)})
        self.assertEqual(undo.undo(run)["why"], undo.RUNNING)
        self.assertNotEqual(tree(self.project), before)
        ok, said = jobs.stop_fully(run)
        self.assertTrue(ok, said)
        self.assertTrue(self.gone(run.state["pid"], worker, helper))
        got = undo.undo(run)
        self.assertEqual((got["why"], got["stays"], len(got["back"]), tree(self.project)), (None, [], 1, before))

    def test_what_a_dead_baton_and_worker_left_behind_is_stopped(self):
        run, worker, helper = self.hanging()
        for pid in (run.state["pid"], worker):
            os.kill(pid, signal.SIGKILL)
            app_helpers.wait_for(lambda: self.gone(pid), what="it to be gone")
        self.assertEqual([p["pid"] for p in jobs.left(run)], [helper])
        ok, said = jobs.stop_fully(run)
        self.assertTrue(ok, said)
        self.assertTrue(self.gone(helper))
        self.assertEqual(self.saved(run.id)["status"], "stopped")

    def test_something_still_going_that_may_not_be_batons(self):
        """Only its group is known, so it isn't stopped, and nothing is put back either."""
        self.scenario(claude=["ok"])
        self.baton("run", "feature: add a timer")
        run = runs.Run(self.runs()[-1])
        leader = subprocess.Popen(["sh", "-c", "sleep 60 & echo $!; read x"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        left = int(leader.stdout.readline())
        self.addCleanup(lambda: self.gone(left) or os.kill(left, signal.SIGKILL))
        run.state["attempts"][-1].update(pid=leader.pid, pid_started=runs.started_at(leader.pid))
        run.write_state()
        leader.stdin.close()
        leader.wait()
        leader.stdout.close()
        ok, said = jobs.stop_fully(run)
        self.assertEqual((ok, str(left) in said, self.gone(left)), (False, True, False))
        before = tree(self.project)
        self.assertEqual((undo.undo(run)["why"], tree(self.project)), (undo.ALIVE, before))
        os.kill(left, signal.SIGKILL)
        app_helpers.wait_for(lambda: self.gone(left), what="it to be gone")
        self.assertEqual(jobs.stop_fully(run)[0], True)

    def test_an_older_batons_run_cant_be_stopped_so_it_says_so(self):
        run, worker, _ = self.hanging()
        run.state["pid_started"] = None
        with mock.patch.object(jobs, "who", return_value={}):
            ok, said = jobs.stop_fully(run)
        self.assertEqual((ok, "older baton" in said, self.gone(worker)), (False, True, False))


if __name__ == "__main__":
    unittest.main()
