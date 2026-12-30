"""What baton notes of the whole project at a job's start and end, and which changes it calls surely the job's."""
import gzip
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app_helpers
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import changes, footprint, runs  # noqa: E402

# A worker that edits half.txt and is still waiting for the answer to that call when it's stopped
HALFWAY = '''#!{python}
import json, os, sys, time
sys.stdin.read()
def emit(e): print(json.dumps(e), flush=True)
def call(n, path): emit({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": n, "name": "Edit", "input": {{"file_path": os.path.abspath(path)}}}}]}}}})
emit({{"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-sonnet-5-6"}})
call("a", "half.txt")
call("b", "never.txt")
open("half.txt", "w").write("the job was here\\n")
open("stray.txt", "w").write("a script was here\\n")
open({mark!r}, "w").write("x")
time.sleep(60)
'''


def git(where, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=where, check=True, capture_output=True)


class Job:
    """One run without a worker: the test makes the changes, and tells baton only of the edits a worker would report."""

    def __init__(self, project, **state):
        with mock.patch.dict(os.environ, {"BATON_RUN_ID": runs.new_id()}):
            self.run = runs.Run.create(project, "t", "feature", "r")
        self.root, self.run.state["attempts"] = project, []
        self.run.state.update(state)
        changes.begin(self.run)
        footprint.begin(self.run)
        self.attempt()

    def attempt(self):
        self.att = {"n": len(self.run.state["attempts"]) + 1, "actions": [], "files": [], "tests": [], "messages": [], "outcome": None}
        self.run.state["attempts"].append(self.att)
        self.run.write_state()

    def edit(self, path, text=None, before=None):
        """An edit baton is told about. `before` happens between baton hearing of it and the edit itself."""
        if before:
            before()
        footprint.began(self.run, self.att, [path])
        if text is not None:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
        self.told(path)

    def told(self, *paths):
        self.att["actions"] += [{"t": time.time(), "edit": p} for p in paths]
        self.att["files"] += paths
        footprint.saw(self.run, self.att, paths)
        footprint.began(self.run, self.att, [])  # nothing is under way any more
        self.run.write_state()

    def stop(self):
        self.run.state["status"] = "stopped"
        self.run.save()
        footprint.end(self.run)

    def go_on(self):
        footprint.resumed(self.run)
        self.run.state["status"] = "running"
        self.attempt()

    def came_of_it(self, stop=True):
        """compare, from the files alone, as another process would: {path: how, or why it isn't sure}."""
        if stop:
            self.stop()
        found = footprint.compare(runs.Run(self.run.dir))
        return {k: {f["path"]: f.get("why") or f.get("run") or f["how"] for f in v} if k not in ("why", "ignored") else v for k, v in found.items()}

    @property
    def start(self):
        with gzip.open(self.run.dir / "start" / "project.json.gz", "rt") as f:
            return json.load(f)

    @property
    def ended(self):
        return json.loads((self.run.dir / "end.json").read_text())

    def kept(self):
        """All the bytes in the run's folder."""
        return b"".join(gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes() for p in self.run.dir.rglob("*") if p.is_file())


class RecordTest(unittest.TestCase):
    """With old.txt, gone.txt, sub/deep.txt and .gitignore committed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"BATON_HOME": str(self.tmp / "home"), "HOME": str(self.tmp / "user"), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.put("old.txt", "one\n")
        self.put("gone.txt", "a\n")
        self.put("sub/deep.txt", "deep\n")
        self.put(".gitignore", "ignored/\n*.log\n")
        git(self.project, "init", "-q")
        self.commit()

    def put(self, path, text):
        full = self.project / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(text) if isinstance(text, bytes) else full.write_text(text)

    def commit(self):
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "x")

    def copy(self, job, path):
        return (job.run.dir / "start" / "files" / job.start["files"][path]["copy"]).read_bytes()


class Start(RecordTest):
    def test_a_clean_file_is_in_the_commit_and_anything_else_is_copied(self):
        self.put("old.txt", "one\nmine\n")
        self.put("new.txt", "mine\n")
        job = Job(self.project)
        files = job.start["files"]
        self.assertEqual(files["gone.txt"]["copy"], "commit")
        self.assertEqual((self.copy(job, "old.txt"), self.copy(job, "new.txt")), (b"one\nmine\n", b"mine\n"))
        self.assertEqual(files["old.txt"]["copy"], json.loads((job.run.dir / "start" / "base.json").read_text())["files"]["old.txt"]["copy"])  # one copy, not two
        said = subprocess.run(["git", "hash-object", "--no-filters", "old.txt"], cwd=self.project, capture_output=True, text=True).stdout.strip()
        self.assertEqual(files["old.txt"]["hash"], said)
        self.assertEqual(set(files["old.txt"]), {"type", "mode", "size", "mtime", "ctime", "inode", "hash", "copy"})

    def test_line_endings_that_git_turned_around_are_copied_as_they_are(self):
        git(self.project, "config", "core.autocrlf", "true")
        self.put("win.txt", b"a\r\nb\r\n")
        self.commit()
        job = Job(self.project)
        self.assertEqual(self.copy(job, "win.txt"), b"a\r\nb\r\n")
        self.assertEqual(job.came_of_it(), {"why": None, "known": {}, "unsure": {}, "others": {}, "outside": {}, "ignored": []})

    def test_a_filter_is_never_run(self):
        self.put(".gitattributes", "*.big filter=odd\n")
        git(self.project, "config", "filter.odd.clean", f"touch {self.tmp / 'ran'}; cat")
        self.put("x.big", "x\n")
        job = Job(self.project)
        self.assertEqual(self.copy(job, "x.big"), b"x\n")
        self.assertFalse((self.tmp / "ran").exists())

    def test_folders_staged_files_and_what_git_ignores(self):
        (self.project / "empty").mkdir()
        self.put("ignored/a/b.txt", "x")
        self.put("x.log", "x")
        self.put("old.txt", "two\n")
        git(self.project, "add", "old.txt")
        start = Job(self.project).start
        self.assertEqual((sorted(start["folders"]), start["staged"], sorted(start["ignored"])), (["empty", "sub"], ["old.txt"], ["ignored", "x.log"]))
        self.assertEqual(list(start["ignored"]["ignored"]["inside"]), ["a"])

    def test_a_project_that_is_one_folder_of_a_repository(self):
        job = Job(self.project / "sub")
        self.assertEqual((list(job.start["files"]), job.start["files"]["deep.txt"]["copy"]), (["deep.txt"], "commit"))
        job.edit("deep.txt", "deeper\n")
        self.put("old.txt", "not in this project\n")
        self.assertEqual(job.came_of_it()["known"], {"deep.txt": "changed"})

    def test_no_commits_yet(self):
        (self.project / ".git").rename(self.tmp / "git-away")
        git(self.project, "init", "-q")
        job = Job(self.project)
        self.assertEqual((job.start["commit"], self.copy(job, "old.txt")), (None, b"one\n"))
        job.edit("old.txt", "two\n")
        self.assertEqual(job.came_of_it()["known"], {"old.txt": "changed"})

    def test_git_itself_stays_as_it_was(self):
        self.put("old.txt", "two\n")
        before = {p: p.read_bytes() for p in (self.project / ".git").rglob("*") if p.is_file()}
        job = Job(self.project)
        job.edit("sub/deep.txt", "x\n")
        job.came_of_it()
        self.assertEqual(before, {p: p.read_bytes() for p in (self.project / ".git").rglob("*") if p.is_file()})

    def test_a_job_that_only_plans_has_no_record(self):
        job = Job(self.project, plan_only=True)
        job.stop()
        self.assertFalse((job.run.dir / "start" / "project.json.gz").exists() or (job.run.dir / "end.json").exists())

    def test_no_git(self):
        (self.project / ".git").rename(self.tmp / "git-away")
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.assertEqual(job.came_of_it()["why"], changes.NO_GIT)

    def test_an_older_job(self):
        job = Job(self.project)
        (job.run.dir / "start" / "project.json.gz").unlink()
        job.run.footprint = None
        job.edit("old.txt", "two\n")
        self.assertEqual(job.came_of_it()["why"], footprint.OLD)
        self.assertFalse((job.run.dir / "end.json").exists())

    def test_a_failure_never_stops_the_job(self):
        with mock.patch.object(footprint, "snapshot", side_effect=RuntimeError("x")):
            job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.assertIn("couldn't be read when it started", job.came_of_it()["why"])
        job = Job(self.project)
        with mock.patch.object(footprint, "snapshot", side_effect=RuntimeError("x")):
            job.stop()
        self.assertIn("couldn't be read when it ended", job.came_of_it(stop=False)["why"])


class Whose(RecordTest):
    def test_recorded_edits_are_the_jobs(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("made/new.txt", "new\n")
        (self.project / "gone.txt").unlink()
        job.told("gone.txt")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({"old.txt": "changed", "made/new.txt": "new", "gone.txt": "deleted"}, {}))
        self.assertEqual(job.ended["folders"], {"made": 0o777 & ~self.umask()})

    def umask(self):
        now = os.umask(0)
        os.umask(now)
        return now

    def test_what_was_uncommitted_before_is_not_a_change(self):
        self.put("old.txt", "one\nmine\n")
        self.put("mine.txt", "mine\n")
        job = Job(self.project)
        job.edit("old.txt", "one\nmine\nits\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"], self.copy(job, "old.txt")), ({"old.txt": "changed"}, {}, b"one\nmine\n"))

    def test_a_scripts_changes_are_not_sure(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.put("old.txt", "two, formatted\n")
        self.put("sub/deep.txt", "by a script\n")
        self.put("made.txt", "by a script\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({}, dict.fromkeys(["old.txt", "sub/deep.txt", "made.txt"], footprint.UNSURE)))

    def test_your_change_between_two_of_its_edits_is_noticed(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("old.txt", "three\n", before=lambda: self.put("old.txt", "two\nmine\n"))
        job.edit("old.txt", "four\n")
        self.assertEqual(job.came_of_it()["unsure"], {"old.txt": footprint.UNSURE})

    def test_an_edit_quicker_than_baton_is_still_the_jobs(self):
        job = Job(self.project)
        self.put("old.txt", "two\n")
        footprint.began(job.run, job.att, ["old.txt"])
        job.told("old.txt")
        self.assertEqual(job.came_of_it()["known"], {"old.txt": "changed"})
        self.assertNotIn("under_way", job.att)

    def test_the_same_bytes_again_are_no_change(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("old.txt", "one\n")
        os.utime(self.project / "gone.txt")
        job.stop()
        self.assertEqual(job.ended["changed"], {})

    def test_permissions(self):
        job = Job(self.project)
        os.chmod(self.project / "gone.txt", 0o755)
        job.edit("old.txt", "two\n")
        os.chmod(self.project / "old.txt", 0o600)
        self.assertEqual(job.came_of_it()["unsure"], {"gone.txt": footprint.UNSURE, "old.txt": footprint.UNSURE})
        self.assertEqual((job.start["files"]["gone.txt"]["mode"] & 0o111, job.ended["changed"]["gone.txt"]["mode"]), (0, 0o755))

    def test_links(self):
        os.symlink("old.txt", self.project / "link")
        os.symlink("sub", self.project / "way")
        self.commit()
        job = Job(self.project)
        self.assertEqual((job.start["files"]["link"]["type"], job.start["files"]["link"]["copy"]), ("link", "commit"))
        job.edit("link", "through the link\n")
        job.edit("way/deep.txt", "through a folder\n")
        self.assertEqual(job.came_of_it()["known"], {"old.txt": "changed", "sub/deep.txt": "changed"})

    def test_a_link_out_of_the_project_is_not_followed(self):
        (self.tmp / "else").mkdir()
        os.symlink(self.tmp / "else", self.project / "out")
        job = Job(self.project)
        job.edit("out/x.txt", "x\n")
        self.assertEqual((job.att.get("after"), job.came_of_it()["known"]), (None, {}))

    def test_a_folder_moved_or_taken_away(self):
        self.put("two/b.txt", "b\n")
        self.commit()
        job = Job(self.project)
        os.rename(self.project / "sub", self.project / "there")
        self.put("there/yours.txt", "you put this here meanwhile\n")
        job.told("sub", "there")
        (self.project / "two/b.txt").unlink()
        (self.project / "two").rmdir()
        job.told("two")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({"sub/deep.txt": "deleted", "there/deep.txt": "new", "two/b.txt": "deleted"}, {"there/yours.txt": footprint.UNSURE}))

    def test_a_name_that_differs_only_in_case(self):
        job = Job(self.project)
        os.rename(self.project / "old.txt", self.project / "OLD.txt")
        job.stop()
        self.assertEqual({p: f["type"] for p, f in job.ended["changed"].items()}, {"old.txt": "gone", "OLD.txt": "file"})

    def test_a_commit_and_staged_files_at_the_end_are_noted(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.commit()
        self.put("gone.txt", "b\n")
        git(self.project, "add", "gone.txt")
        self.assertEqual(job.came_of_it()["known"], {"old.txt": "changed"})
        self.assertEqual((job.ended["commit"] == job.start["commit"], job.ended["staged"]), (False, ["gone.txt"]))


class Others(RecordTest):
    def test_two_jobs_at_the_same_time(self):
        one, two = Job(self.project), Job(self.project)
        one.edit("old.txt", "one was here\n")
        two.edit("old.txt", "two was here\n")
        two.edit("sub/deep.txt", "two\n")
        two.stop()
        got = one.came_of_it()
        self.assertEqual((got["known"], got["others"]), ({}, {"sub/deep.txt": two.run.id}))
        self.assertEqual(got["unsure"], {"old.txt": footprint.UNSURE})
        self.assertEqual(two.came_of_it(stop=False)["unsure"], {"old.txt": footprint.SHARED})

    def test_a_script_after_the_other_jobs_edit_is_nobodys(self):
        one, two = Job(self.project), Job(self.project)
        two.edit("old.txt", "two\n")
        self.put("old.txt", "formatted\n")
        self.assertEqual(one.came_of_it()["unsure"], {"old.txt": footprint.UNSURE})

    def test_a_job_that_was_over_before_doesnt_count(self):
        two = Job(self.project)
        two.edit("old.txt", "two\n")
        two.stop()
        state = json.loads((two.run.dir / "state.json").read_text())
        state.update(created=time.time() - 900, updated="2026-01-01T10:00:00")
        (two.run.dir / "state.json").write_text(json.dumps(state))
        one = Job(self.project)
        one.edit("old.txt", "three\n")
        self.assertEqual(one.came_of_it()["known"], {"old.txt": "changed"})

    def test_a_job_whose_project_is_a_folder_of_this_one(self):
        one, two = Job(self.project), Job(self.project / "sub")
        two.edit("deep.txt", "two\n")
        self.assertEqual(one.came_of_it()["others"], {"sub/deep.txt": two.run.id})


class PickedUpAgain(RecordTest):
    def test_what_changed_while_it_was_stopped_is_not_its_doing(self):
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("sub/deep.txt", "two\n")
        job.stop()
        self.put("old.txt", "two\nyours\n")
        self.put("yours.txt", "yours\n")
        self.put("gone.txt", "yours\n")
        job.go_on()
        self.assertIsNone(job.ended["at"])
        self.assertEqual(job.came_of_it(stop=False)["why"], footprint.RUNNING)
        job.edit("old.txt", "three\n")
        self.put("gone.txt", "a script, after that\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["outside"]), ({"sub/deep.txt": "changed"}, {"yours.txt": "new"}))
        self.assertEqual(got["unsure"], {"old.txt": footprint.STOPPED, "gone.txt": footprint.UNSURE})

    def test_stopped_twice(self):
        job = Job(self.project)
        for n in range(2):
            job.stop()
            self.put(f"yours{n}.txt", "yours\n")
            self.put("gone.txt", f"yours {n}\n")
            job.go_on()
        job.edit("old.txt", "two\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["outside"], got["unsure"]), ({"old.txt": "changed"}, {"yours0.txt": "new", "yours1.txt": "new", "gone.txt": "changed"}, {}))

    def test_after_baton_was_cut_off(self):
        """There is no record of how it ended, so only the files baton saw it edit can be told apart."""
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        job.edit("sub/deep.txt", "two\n")
        self.put("old.txt", "yours\n")
        self.put("gone.txt", "yours\n")
        job.go_on()
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({"sub/deep.txt": "changed"}, {"old.txt": footprint.UNSURE, "gone.txt": footprint.UNSURE}))
        job = Job(self.project)
        job.edit("old.txt", "two\n")
        self.put("old.txt", "yours\n")
        job.go_on()
        job.edit("old.txt", "three\n")
        self.assertEqual(job.came_of_it()["unsure"], {"old.txt": footprint.STOPPED})


class LeftAlone(RecordTest):
    def test_hidden_files_are_never_read(self):
        self.put(".env", "KEY=very-secret\n")
        git(self.project, "add", "-f", ".env")
        job = Job(self.project)
        self.assertEqual({k: v for k, v in job.start["files"][".env"].items() if k not in ("size", "mtime")}, {"type": "file", "hash": None, "hidden": True, "why": changes.HIDDEN})
        self.put(".env", "KEY=another-secret\n")
        got = job.came_of_it()
        self.assertEqual(got["unsure"], {".env": footprint.UNSURE})
        self.assertNotIn(b"very-secret", job.kept())
        self.assertIsNone(job.ended["changed"][".env"]["hash"])

    def test_ignored_files(self):
        self.put("ignored/a.txt", "x")
        self.put("ignored/deep/er.txt", "x")
        self.put("x.log", "x")
        self.put("still.log", "x")
        job = Job(self.project)
        self.assertEqual(job.came_of_it()["ignored"], [])
        self.put("x.log", "longer")
        got = job.came_of_it()
        self.assertEqual((got["ignored"], got["unsure"]), (["x.log"], {}))
        job.edit("ignored/deep/er.txt", "deep inside, so only the edit tells\n")
        got = job.came_of_it()
        self.assertEqual((got["ignored"], got["known"]), (["x.log", "ignored"], {}))

    def test_a_file_that_git_no_longer_ignores_isnt_new(self):
        self.put("x.log", "x")
        self.put("y.log", "y")
        job = Job(self.project)
        self.put("y.log", "yy")
        job.edit("x.log", "xx")
        job.edit(".gitignore", "ignored/\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({".gitignore": "changed", "x.log": "changed"}, {"y.log": footprint.UNSURE}))
        self.assertEqual(footprint.record(job.run).before("x.log"), (None, footprint.IGNORED))

    def test_a_file_that_git_ignores_now_isnt_gone(self):
        self.put("new.txt", "x\n")
        job = Job(self.project)
        job.edit(".gitignore", "ignored/\n*.log\nnew.txt\n")
        self.assertEqual(job.came_of_it()["known"], {".gitignore": "changed"})

    def test_a_repository_inside_the_project(self):
        (self.project / "inner").mkdir()
        (self.project / "inner" / "in.txt").write_text("x\n")
        git(self.project / "inner", "init", "-q")
        git(self.project / "inner", "add", "-A")
        git(self.project / "inner", "commit", "-qm", "x")
        job = Job(self.project)
        self.assertNotIn("inner/in.txt", job.start["files"])
        job.edit("inner/in.txt", "y\n")
        got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({}, {"inner": "in a repository of its own"}))

    def test_a_file_that_held_a_secret_loses_its_copy_and_its_hash(self):
        self.put(".env", "KEY=very-secret\n")
        self.put("settings.txt", "KEY=very-secret\n")
        job = Job(self.project)
        self.assertEqual(self.copy(job, "settings.txt"), b"KEY=very-secret\n")
        job.edit("old.txt", "two\n")
        job.told("settings.txt")
        said = job.start["files"]["settings.txt"]["hash"]
        job.stop()
        with mock.patch.object(changes.Git, "secrets", return_value={".env", "settings.txt"}):
            changes.count(job.run)
        job.run.write_state()
        kept = job.kept()
        self.assertFalse(b"very-secret" in kept or said.encode() in kept)
        self.assertEqual(job.start["files"]["settings.txt"]["why"], changes.HIDDEN)
        self.assertEqual(job.came_of_it()["known"], {"old.txt": "changed"})

    def test_batons_own_folder_in_the_project(self):
        with mock.patch.dict(os.environ, BATON_HOME=str(self.project / ".baton")):
            job = Job(self.project)
            job.edit("old.txt", "two\n")
            got = job.came_of_it()
        self.assertEqual((got["known"], got["unsure"]), ({"old.txt": "changed"}, {}))


class Limits(RecordTest):
    def test_past_the_limits_changes_are_noticed_without_a_hash(self):
        for name, most in (("FILES", 1), ("HASHED", 4), ("SECONDS", -1)):
            with self.subTest(name), mock.patch.object(footprint, name, most), mock.patch.object(footprint, "walk", self.walk()):
                self.put("sub/deep.txt", "deep\n")
                job = Job(self.project)
                bare = [p for p, f in job.start["files"].items() if not f["hash"]]
                self.assertGreater(len(bare), 1)
                self.assertTrue(all("copy" not in job.start["files"][p] for p in bare))
                self.put("sub/deep.txt", "deeper\n")
                self.assertEqual(job.came_of_it()["unsure"], {"sub/deep.txt": footprint.UNSURE})

    def walk(self):
        real = footprint.walk

        def patient(*args):  # the time limit of this test is for the hashes only
            with mock.patch.object(footprint, "SECONDS", 20):
                return real(*args)
        return patient

    def test_a_list_that_was_cut_short_proves_nothing(self):
        for name, most in (("SCAN_BYTES", 20), ("WALKED", 2)):
            with self.subTest(name):
                with mock.patch.object(footprint, name, most):
                    job = Job(self.project)
                job.edit("old.txt", "two\n")
                self.assertEqual(job.came_of_it()["why"], footprint.TOO_MANY)

    def test_too_big_or_too_much_to_copy(self):
        self.put("big.txt", "x" * 2_100_000)
        self.put("a.txt", "a" * 60)
        self.put("b.txt", "b" * 60)
        with mock.patch.object(changes, "COPIED", 100):
            files = Job(self.project).start["files"]
        self.assertEqual((files["big.txt"]["why"], bool(files["big.txt"]["hash"])), ("too big", True))
        self.assertEqual(sorted("copy" in files[p] for p in ("a.txt", "b.txt")), [False, True])

    def test_a_hash_is_only_kept_for_a_file_nobody_touched(self):
        job = Job(self.project)
        was = job.start["files"]["old.txt"]
        later = was["ctime"] / 1e9 + 60
        with mock.patch.object(footprint, "read", side_effect=AssertionError("read again")):
            now, _ = footprint.look(self.project, "old.txt", footprint.sha_of(job.start), footprint.Budget(), was, later)
        self.assertEqual(now["hash"], was["hash"])
        self.put("old.txt", "two\n")
        os.utime(self.project / "old.txt", ns=(was["mtime"], was["mtime"]))  # the same size and time, but not the same change time
        now, _ = footprint.look(self.project, "old.txt", footprint.sha_of(job.start), footprint.Budget(), was, later)
        self.assertNotEqual(now["hash"], was["hash"])


class RealRuns(app_helpers.AppTest):
    """The same through `baton` itself, with the pretend tools."""

    def setUp(self):
        super().setUp()
        (self.project / ".git").rmdir()
        for name in ("old.txt", "half.txt", "never.txt", "gone.txt"):
            (self.project / name).write_text("one\n")
        git(self.project, "init", "-q")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "x")

    def compare(self, run_id=None):
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home)):
            found = footprint.compare(runs.Run(self.home / "runs" / run_id if run_id else self.runs()[-1]))
        return found["why"], {f["path"]: f["how"] for f in found["known"]}, {f["path"]: f["why"] for f in found["unsure"]}, [f["path"] for f in found["outside"]]

    def test_a_run_that_waits_for_an_answer(self):
        self.scenario(claude=[{"do": "ok", "script": [["edit", "old.txt", "two\n"], ["remove", "gone.txt"]], "answer": "NEEDS_DECISION: Blue?"},
                              {"do": "ok", "script": [["edit", "new.txt", "x\n"]], "answer": "Done.\nCHECKS: pass"}])
        self.baton("run", "feature: add a timer")
        self.assertEqual(self.compare(), (None, {"old.txt": "changed", "gone.txt": "deleted"}, {}, []))
        (self.project / "yours.txt").write_text("yours\n")
        code, out = self.baton("continue", "--", self.runs()[-1].name, "Blue")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.compare(), (None, {"old.txt": "changed", "gone.txt": "deleted", "new.txt": "new"}, {}, ["yours.txt"]))

    def test_with_codex(self):
        self.scenario(codex=[{"do": "ok", "script": [["edit", "old.txt", "two\n"], ["move", "gone.txt", "sub/there.txt"]], "answer": "Done.\nCHECKS: pass"}])
        self.baton("run", "small: fix it")
        self.assertEqual(self.compare(), (None, {"old.txt": "changed", "gone.txt": "deleted", "sub/there.txt": "new"}, {}, []))

    def halfway(self):
        worker, mark = self.tmp / "halfway", self.tmp / "edited"
        worker.write_text(HALFWAY.format(python=sys.executable, mark=str(mark)))
        worker.chmod(0o755)
        _, out = self.baton("run", "--background", "feature: add a timer", env={"BATON_CLAUDE": str(worker)})
        run_id = out.split("started ")[1].split()[0]
        app_helpers.wait_for(mark.exists, what="the edit")
        app_helpers.wait_for(lambda: self.saved(run_id)["attempts"][-1].get("under_way"), what="baton to hear of it")
        return run_id

    def test_an_edit_that_was_under_way_when_it_was_stopped_is_the_jobs(self):
        run_id = self.halfway()
        code, out = self.baton("stop", run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.compare(run_id), (None, {"half.txt": "changed"}, {"stray.txt": footprint.UNSURE}, []))
        att = self.saved(run_id)["attempts"][-1]
        self.assertEqual((att["files"], "under_way" in att), (["half.txt"], False))

    def test_after_both_were_gone_a_change_could_be_anyones(self):
        run_id = self.halfway()
        for pid in (self.saved(run_id)["pid"], self.saved(run_id)["attempts"][-1]["pid"]):
            os.kill(pid, 9)
            app_helpers.wait_for(lambda: not runs.started_at(pid), what="it to be gone")
        (self.project / "half.txt").write_text("yours, hours later\n")
        self.baton("stop", run_id)
        self.assertEqual(self.compare(run_id)[1:3], ({}, {"half.txt": footprint.UNSURE, "stray.txt": footprint.UNSURE}))

    def test_the_same_when_baton_itself_was_gone(self):
        run_id = self.halfway()
        os.kill(self.saved(run_id)["pid"], 9)
        code, out = self.baton("stop", run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.compare(run_id), (None, {"half.txt": "changed"}, {"stray.txt": footprint.UNSURE}, []))


if __name__ == "__main__":
    unittest.main()
