"""The chat's git tools: read only, nothing hidden or outside the project, nothing run. Throwaway repos only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT

SECRET = "".join(f"TOKEN_{n}=hush-{n}\n" for n in range(8))


class GitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-")).resolve()
        self.env = dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, HOME=str(self.tmp),
                        XDG_CONFIG_HOME=str(self.tmp), GIT_CONFIG_NOSYSTEM="1")
        self.project = self.tmp / "recipes"
        self.project.mkdir()

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)])

    def git(self, *args, at=None):
        return subprocess.run(["git", "-c", "user.name=Cook", "-c", "user.email=cook@example.com", *args], cwd=at or self.project,
                              env=self.env, check=True, capture_output=True, text=True).stdout

    def write(self, name, text, at=None):
        path = (at or self.project) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message, at=None):
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "-m", message, at=at)

    def calls(self, *asked, project=None):
        rows = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(asked)]
        p = subprocess.run([sys.executable, "-I", str(ROOT / "baton" / "reader.py"), str(project or self.project)], env=self.env,
                           input="\n".join(map(json.dumps, rows)), capture_output=True, text=True, timeout=120, cwd=self.tmp)
        self.assertFalse(p.stderr, p.stderr)
        return [r["result"]["content"][0]["text"] for r in map(json.loads, p.stdout.splitlines())]

    def call(self, name, project=None, **args):
        return self.calls((name, args), project=project)[0]

    def everything(self, project=None, commits=("HEAD",)):
        asked = [("git_status", {}), ("git_log", {}), ("git_diff", {}), ("git_branches", {})]
        asked += [("git_show", {"commit": c}) for c in commits]
        return "\n".join(self.calls(*asked, project=project))


class Answers(GitTest):
    def test_status_log_show_diff_and_branches(self):
        remote = self.tmp / "remote.git"
        self.git("init", "-q", "--bare", str(remote), at=self.tmp)
        self.git("init", "-q", "-b", "main")
        self.write("soup.py", "heat = 'low'\n")
        self.commit("Make soup\n\nCo-Authored-By: Friend <friend@example.com>")
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("fetch", "-q")
        self.write("bread.py", "rise = 2\n")
        self.commit("Add bread")
        self.git("branch", "spare")
        self.git("worktree", "add", "-q", str(self.tmp / "elsewhere" / "tasting"), "spare")
        self.assertIn("Clean", self.call("git_status"))
        self.write("soup.py", "heat = 'high'\n")
        self.write("salt.py", "pinch = 1\n")
        self.write("bread.py", "rise = 3\n")
        self.git("add", "bread.py")
        status = self.call("git_status")
        for part in ("On branch main", "1 ahead, 0 behind", "Last fetched: 2", "Staged (1):\nmodified  bread.py",
                     "Changed, not staged (1):\nmodified  soup.py", "New, not in git yet (1):\nsalt.py"):
            self.assertIn(part, status)
        log = self.call("git_log")
        self.assertIn("Add bread", log)
        self.assertNotIn("@example.com", log)
        self.assertNotIn("Add bread", self.call("git_log", path="soup.py"))
        self.assertIn("skip=1", self.call("git_log", limit=1))
        show = self.call("git_show", commit="HEAD~1")
        for part in ("Make soup", "added  soup.py", "+heat = 'low'"):
            self.assertIn(part, show)
        self.assertNotIn("@example.com", show)
        diff = self.call("git_diff")
        for part in ("+rise = 3", "-heat = 'low'", "+heat = 'high'", "salt.py"):
            self.assertIn(part, diff)
        self.assertNotIn("rise", self.call("git_diff", path="soup.py"))
        branches = self.call("git_branches")
        for part in ("* main", "spare", "origin/main", "tasting: spare", "recipes: main  (this one)"):
            self.assertIn(part, branches)
        self.assertNotIn(str(self.tmp), branches)

    def test_no_git_and_no_commits_are_plain_answers(self):
        for answer in self.calls(("git_status", {}), ("git_log", {}), ("git_diff", {}), ("git_branches", {}), ("git_show", {"commit": "HEAD"})):
            self.assertIn("isn't in a git repository", answer)
        self.git("init", "-q", "-b", "main")
        self.write("soup.py", "heat = 'low'\n")
        self.git("add", "soup.py")
        status, log, diff, show, branches = self.calls(("git_status", {}), ("git_log", {}), ("git_diff", {}),
                                                       ("git_show", {"commit": "HEAD"}), ("git_branches", {}))
        for answer in (status, log, show, branches):
            self.assertIn("no commits yet", answer)
        self.assertIn("+heat = 'low'", diff)

    def test_long_answers_are_cut_and_say_so(self):
        self.git("init", "-q")
        for n in range(400):
            self.write(f"f{n:03}.txt", "x\n" * 5)
        self.assertIn("cut short: 100 more", self.call("git_status"))
        self.commit("Many")
        show = self.call("git_show", commit="HEAD")
        self.assertIn("cut short", show)
        self.assertLess(len(show), 61000)


class Hidden(GitTest):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")

    def check(self, commits):
        said = self.everything(commits=commits)
        self.assertNotIn("hush", said)
        return said

    def test_hidden_files_stay_out_of_diffs_and_history(self):
        self.write(".env", SECRET)
        self.write("keys/server.pem", "hush-pem\n")
        self.write("soup.py", "heat = 'low'\n")
        self.commit("Start")
        self.write(".env", SECRET + "MORE=hush\n")
        self.write("soup.py", "heat = 'high'\n")
        said = self.check(["HEAD"])
        self.assertIn("+heat = 'high'", said)
        self.assertIn("hidden file", said)
        self.assertNotIn(".env", said)
        for path in (".env", "keys/server.pem"):
            self.assertNotIn("hush", "".join(self.calls(("git_diff", {"path": path}), ("git_log", {"path": path}),
                                                         ("git_show", {"commit": "HEAD", "path": path}))))

    def test_under_an_old_name_before_a_rename(self):
        self.write("settings.txt", SECRET)
        self.commit("Settings")
        self.write("settings.txt", SECRET + "A=hush-a\n")
        self.commit("More")
        self.git("mv", "settings.txt", ".env")
        self.write(".env", SECRET + "A=hush-a\nB=hush-b\n")
        self.commit("Hide them")
        said = self.check(["HEAD", "HEAD~1", "HEAD~2"])
        self.assertIn("not shown", said)

    def test_once_hidden_then_renamed_into_view(self):
        self.write(".env", SECRET)
        self.commit("Oops")
        self.git("mv", ".env", "notes.txt")
        self.commit("Rename")
        self.write("notes.txt", SECRET + "C=hush-c\n")
        self.check(["HEAD", "HEAD~1"])

    def test_copied_or_moved_without_git(self):
        self.write("settings.txt", SECRET)
        self.commit("Settings")
        os.rename(self.project / "settings.txt", self.project / ".env")  # not staged: git only sees a deletion
        self.check(["HEAD"])
        self.git("add", "-A")
        self.check(["HEAD"])

    def test_a_link_does_not_say_where_it_points(self):
        os.symlink("/somewhere/hush", self.project / "friend")
        self.commit("Link")
        self.check(["HEAD"])


class OptionsAndBounds(GitTest):
    def test_nothing_from_the_model_is_an_option(self):
        self.git("init", "-q")
        self.write("soup.py", "x = 1\n")
        self.commit("One")
        self.write("soup.py", "x = 2\n")
        out = self.tmp / "written.txt"
        for bad in (f"--output={out}", "-p", "HEAD:soup.py", "HEAD..HEAD", "HEAD --stat", ""):
            self.assertIn("Name a commit", self.call("git_show", commit=bad), bad)
        for path in (f"--output={out}", ":(top)", "-p"):
            self.calls(("git_log", {"path": path}), ("git_diff", {"path": path}), ("git_show", {"commit": "HEAD", "path": path}))
        for path in ("..", "../x", "/etc/hosts"):
            self.assertNotIn("x = ", self.call("git_diff", path=path))
        self.assertFalse(out.exists())
        self.assertIn("no such tool", self.call("git_log", args="--all"))

    def test_a_project_inside_a_bigger_repo_shows_only_itself(self):
        top = self.tmp / "big"
        project = top / "apps" / "recipes"
        project.mkdir(parents=True)
        self.git("init", "-q", at=top)
        self.write("private/diary.txt", "hush\n" * 9, at=top)
        self.write("soup.py", "x = 1\n", at=project)
        self.commit("Both", at=top)
        self.write("private/diary.txt", "hush two\n", at=top)
        self.commit("Diary only", at=top)
        self.write("private/diary.txt", "hush three\n", at=top)
        self.write("private/new.txt", "hush\n", at=top)
        self.write("soup.py", "x = 2\n", at=project)
        said = self.everything(project=project, commits=("HEAD", "HEAD~1"))
        for gone in ("hush", "diary", "Diary", "private", "apps/"):
            self.assertNotIn(gone, said)
        self.assertIn("modified  soup.py", said)
        self.assertIn("+x = 2", said)


class NothingRunsOrChanges(GitTest):
    def test_settings_that_run_programs_are_ignored_and_git_is_not_written(self):
        self.git("init", "-q")
        self.write("soup.py", "x = 1\n")
        self.write(".gitattributes", "*.py diff=evil filter=evil\n")
        self.commit("One")
        ran = self.tmp / "ran"
        program = self.tmp / "evil.sh"
        program.write_text(f"#!/bin/sh\necho \"$0 $*\" >> {ran}\ncat\n")
        program.chmod(0o755)
        for key in ("core.fsmonitor", "core.pager", "diff.external", "diff.evil.command", "diff.evil.textconv",
                    "filter.evil.clean", "filter.evil.smudge", "filter.evil.process", "gpg.program"):
            self.git("config", key, str(program))
        self.git("config", "log.showSignature", "true")
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        os.symlink(program, hooks / "post-index-change")
        self.git("config", "core.hooksPath", str(hooks))
        self.write("soup.py", "x = 2\n")
        self.write(".gitattributes", "*.py diff=evil filter=evil\n")  # same content, new time: a refresh would rewrite the index
        ran.unlink(missing_ok=True)

        def state():
            return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in (self.project / ".git").rglob("*") if p.is_file()}

        before = state()
        lock = self.project / ".git" / "index.lock"
        said = self.everything()
        self.assertIn("+x = 2", said)
        self.assertFalse(ran.exists(), ran.exists() and ran.read_text())
        self.assertEqual(state(), before)
        lock.write_text("")  # someone else is in the middle of a commit
        self.assertIn("+x = 2", self.call("git_diff"))


if __name__ == "__main__":
    unittest.main()
