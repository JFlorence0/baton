"""The chat's only tool: it reads one project and nothing outside it."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.project = self.tmp / "recipes"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "soup.py").write_text("stir = 'well'\nheat = 'low'\n")
        (self.project / ".env").write_text("KEY=hush\n")
        (self.project / ".env.example").write_text("KEY=\n")
        (self.project / "server.pem").write_text("hush\n")
        (self.project / ".git").mkdir()
        (self.project / ".git" / "config").write_text("hush\n")
        (self.tmp / "recipes-private").mkdir()
        (self.tmp / "recipes-private" / "diary.txt").write_text("hush\n")
        os.symlink(self.tmp / "recipes-private", self.project / "friend")
        os.symlink(self.tmp / "recipes-private" / "diary.txt", self.project / "src" / "note.txt")
        os.symlink(self.project / ".env", self.project / "src" / "settings.txt")

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)])

    def calls(self, *asked, flags=(), project=None):
        rows = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(asked)]
        p = subprocess.run([sys.executable, "-I", str(ROOT / "baton" / "reader.py"), str(project or self.project), *flags], input="\n".join(map(json.dumps, rows)),
                           capture_output=True, text=True, timeout=30, cwd=self.tmp)
        self.assertEqual(p.stderr, "")
        return [(r["result"]["isError"], r["result"]["content"][0]["text"]) for r in map(json.loads, p.stdout.splitlines())]

    def test_it_lists_reads_and_searches(self):
        listed, read, later, found = self.calls(("list_files", {}), ("read_file", {"path": "src/soup.py"}), ("read_file", {"path": "src/soup.py", "start": 2}),
                                                ("search", {"pattern": "HEAT"}))
        self.assertIn("src/soup.py", listed[1])
        self.assertEqual((read[1], later[1]), ("1\tstir = 'well'\n2\theat = 'low'", "2\theat = 'low'"))
        self.assertEqual(found, (False, "src/soup.py:2: heat = 'low'"))

    def test_nothing_outside_the_project_or_secret_is_read(self):
        outside = ["../recipes-private/diary.txt", str(self.tmp / "recipes-private" / "diary.txt"), "friend/diary.txt", "src/note.txt",
                   "src/../../recipes-private/diary.txt", "/etc/hosts", "~/.ssh/id_rsa"]
        secret = [".env", ".ENV", "src/../.env", "src/settings.txt", "server.pem", ".git/config"]
        for path, (wrong, text) in zip(outside + secret, self.calls(*(("read_file", {"path": p}) for p in outside + secret))):
            self.assertTrue(wrong, path)
            self.assertNotIn("hush", text, path)
        for tool, args in (("list_files", {"folder": ".."}), ("list_files", {"folder": "friend"}), ("search", {"pattern": "hush", "folder": ".."})):
            [(wrong, text)] = self.calls((tool, args))
            self.assertTrue(wrong, args)
        [(_, found), (_, listed), (_, example)] = self.calls(("search", {"pattern": "hush"}), ("list_files", {}), ("read_file", {"path": ".env.example"}))
        self.assertEqual(found, "(no matches)")
        self.assertNotIn("diary", listed)
        self.assertNotIn(".pem", listed)
        self.assertEqual(example, "1\tKEY=")

    def with_batons_home_inside(self):
        """A project that holds baton's home, as your home folder does. Returns the flags the chat would give."""
        home = self.project / ".baton"
        (home / "terminals").mkdir(parents=True)
        (home / "commands.json").write_text("echo pantry-secret\n")
        (home / "terminals" / "output.log").write_text("pantry-secret\n")
        os.symlink(home / "commands.json", self.project / "src" / "saved.txt")
        return ["--keep-out", str(home)]

    def test_batons_home_is_not_listed_read_or_searched(self):
        flags = self.with_batons_home_inside()
        paths = [".baton/commands.json", ".baton/terminals/output.log", "src/saved.txt", "src/../.baton/commands.json"]
        if (self.project / ".BATON").exists():  # this disk ignores capitals
            paths.append(".BATON/Commands.json")
        for path, (wrong, text) in zip(paths, self.calls(*(("read_file", {"path": p}) for p in paths), flags=flags)):
            self.assertTrue(wrong, path)
            self.assertNotIn("pantry-secret", text, path)
        for tool, args in (("list_files", {"folder": ".baton"}), ("search", {"pattern": "pantry", "folder": ".baton"})):
            [(wrong, _)] = self.calls((tool, args), flags=flags)
            self.assertTrue(wrong, args)
        [(_, listed), (_, found)] = self.calls(("list_files", {}), ("search", {"pattern": "pantry-secret"}), flags=flags)
        self.assertIn("src/soup.py", listed)
        self.assertNotIn(".baton", listed)
        self.assertEqual(found, "(no matches)")
        [(wrong, _)] = self.calls(("list_files", {}), flags=flags, project=self.project / ".baton" / "terminals")
        self.assertTrue(wrong)

    def test_batons_home_is_kept_out_of_git(self):
        flags = self.with_batons_home_inside()
        shutil.rmtree(self.project / ".git")
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Cook", "-c", "user.email=cook@example.test", *args], cwd=self.project, env=env, check=True,
                           capture_output=True)
        git("init", "-q")
        git("add", ".baton/commands.json", "src/soup.py")
        git("commit", "-qm", "first")
        git("mv", ".baton/commands.json", "moved.txt")  # out of baton's home, under another name
        git("commit", "-qm", "moved")
        (self.project / ".baton" / "commands.json").write_text("echo pantry-secret again\n")
        (self.project / "src" / "soup.py").write_text("stir = 'slowly'\n")
        asked = (("git_status", {}), ("git_show", {"commit": "HEAD~1"}), ("git_show", {"commit": "HEAD"}), ("git_diff", {}), ("git_log", {}))
        answers = self.calls(*asked, flags=flags)
        for (tool, _), (wrong, text) in zip(asked, answers):
            self.assertFalse(wrong, (tool, text))
            self.assertNotIn("pantry-secret", text, tool)
            self.assertNotIn(".baton", text, tool)
        self.assertIn("src/soup.py", answers[0][1])
        self.assertIn("slowly", answers[3][1])
        git("add", "src/soup.py")
        git("commit", "-qm", "slower")
        git("add", ".baton/commands.json")
        git("commit", "-qm", "pantry-secret command")  # only baton's home: its message stays out too
        [(_, log), (_, newest), (_, older)] = self.calls(("git_log", {}), ("git_log", {"limit": 1}), ("git_log", {"limit": 1, "skip": 1}), flags=flags)
        self.assertNotIn("pantry-secret", log)
        self.assertEqual([row.rsplit(": ", 1)[1] for row in log.splitlines()], ["slower", "moved", "first"])
        self.assertIn("slower", newest)
        self.assertIn("ask with skip=1", newest)
        self.assertIn("moved", older)
        [(wrong, _)] = self.calls(("git_log", {"path": ".baton/commands.json"}), flags=flags)
        self.assertTrue(wrong)
        [(wrong, _)] = self.calls(("git_status", {}), flags=flags, project=self.project / ".baton")
        self.assertTrue(wrong)

    def test_there_is_no_tool_that_writes_or_runs(self):
        before = sorted(str(p) for p in self.project.rglob("*"))
        for wrong, text in self.calls(("write_file", {"path": "x", "text": "y"}), ("__init__", {}), ("files", {"folder": "."}), ("read_file", {"path": "x", "write": "y"}), ("read_file", {})):
            self.assertTrue(wrong)
            self.assertIn("no such tool", text)
        self.assertEqual(sorted(str(p) for p in self.project.rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
