"""The chat's only tool: it reads one project and nothing outside it."""
import json
import os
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

    def calls(self, *asked):
        rows = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(asked)]
        p = subprocess.run([sys.executable, "-I", str(ROOT / "baton" / "reader.py"), str(self.project)], input="\n".join(map(json.dumps, rows)),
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

    def test_there_is_no_tool_that_writes_or_runs(self):
        before = sorted(str(p) for p in self.project.rglob("*"))
        for wrong, text in self.calls(("write_file", {"path": "x", "text": "y"}), ("__init__", {}), ("files", {"folder": "."}), ("read_file", {"path": "x", "write": "y"}), ("read_file", {})):
            self.assertTrue(wrong)
            self.assertIn("no such tool", text)
        self.assertEqual(sorted(str(p) for p in self.project.rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
