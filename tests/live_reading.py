"""Opt in with python3 -m unittest discover -s tests -p live_reading.py (add -k for one check, such as -k sentence).

Three small edits in big files by the real local model, each one worker attempt on a temporary copy. The real files
are only read. No hosted model can take part: this starts the local runner itself and nothing after it.
"""
import difflib
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT

from baton import config, ollama, prompts, runs, workers

SECTION = "Swapping the local model"


def same(text):
    """A paragraph may be wrapped again, so only its words count."""
    return " ".join(text.split())


class BigFiles(unittest.TestCase):
    rows = []

    @classmethod
    def setUpClass(cls):
        cls.local = config.load(ROOT)["local_model"]
        # helpers sets a pretend startup check for offline tests. This one needs the real server.
        with mock.patch.dict(os.environ, BATON_LOCAL_CHECK=""):
            if problem := ollama.problem(cls.local["name"]):
                raise RuntimeError(problem)

    @classmethod
    def tearDownClass(cls):
        print("\n" + "\n".join(cls.rows))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home, self.project = Path(tmp.name).resolve() / "home", Path(tmp.name).resolve() / "project"
        home.mkdir()
        (self.project / "baton").mkdir(parents=True)
        for name in ("README.md", "baton/app.html"):
            shutil.copyfile(ROOT / name, self.project / name)
        trial = dict(starts_at="2026-12-31T00:00:00Z", writing_paths=["README.md"], frontend_paths=["baton/"])
        (self.project / ".baton.json").write_text(json.dumps(dict(local_model=self.local, qwen_trial=trial)))
        env = mock.patch.dict(os.environ, BATON_HOME=str(home), BATON_LAUNCHCTL=str(home / "none"))
        env.start()
        self.addCleanup(env.stop)

    def edit(self, label, path, kind, task):
        """One attempt as a job would make it. Returns the file before and after."""
        before = (self.project / path).read_text()
        cfg = config.load(self.project)
        plan = config.plan(f"ollama:{self.local['name']} default", cfg)
        run = runs.Run.create(self.project, task, "small", "live check")
        began = time.monotonic()
        att = workers.attempt(run, "first", plan, prompts.worker(run, plan, cfg, targets=[path]), None, cfg,
                              worker_scope=dict(task_type=kind, targets=[path]))
        seconds, room = time.monotonic() - began, att["local_run"]
        self.room = room
        after = (self.project / path).read_text()
        row = (f"{label}: {att['outcome']}{' (' + att['stopped'] + ')' if att['stopped'] else ''} · {seconds:.0f} s · "
               f"{room.get('rounds', 0)} rounds · peak context {room.get('peak_context', 0):,} of {self.local['context']:,} · "
               f"reading shortened {room.get('shortened', 0)} times")
        self.rows.append(row)
        steps = [json.loads(json.loads(line)["event"]).get("item") or {}
                 for line in (run.dir / "events.jsonl").read_text().splitlines()]
        steps = [f"  {s['tool']} {json.dumps(s['arguments'])[:160]}" for s in steps if "arguments" in s]
        self.seen = "\n".join([row, *steps, *att["errors"], *att["messages"][-1:],
                               "".join(list(difflib.unified_diff(before.splitlines(1), after.splitlines(1), n=0))[:40])])
        for name in ("README.md", "baton/app.html"):
            if name != path:
                self.assertEqual((self.project / name).read_bytes(), (ROOT / name).read_bytes())
        self.assertEqual(att["outcome"], "done", self.seen)
        return before, after

    def replaced(self, label, path, kind, old, new, task):
        self.assertEqual((self.project / path).read_text().count(old), 1, f"{path} has changed. Pick another text for this check.")
        before, after = self.edit(label, path, kind, task)
        self.assertEqual(same(after), same(before.replace(old, new)), self.seen)

    def test_1_sentence_near_the_end_of_the_readme(self):
        self.replaced("Sentence near the end of README.md", "README.md", "docs",
                      "so they cost nothing.", "so running them is free.",
                      "In README.md, in the \"Tests\" section near the end, one sentence says the tests use pretend programs, "
                      "\"so they cost nothing.\" Change those words to \"so running them is free.\" Change nothing else. "
                      "No tests are needed.")

    def test_2_paragraph_under_a_heading_in_the_readme(self):
        before, after = self.edit(
            "Paragraph in README.md", "README.md", "docs",
            f"In README.md, add one short paragraph (one or two sentences) to the section \"{SECTION}\". It says that a "
            "bigger context needs more memory, so raise it in small steps. Change nothing else. No tests are needed.")
        rows = after.split("\n")
        first = next(n for n, row in enumerate(rows) if row.strip("# ") == SECTION and row.startswith("#"))
        last = next(n for n in range(first + 1, len(rows)) if rows[n].startswith("#"))
        added = []
        for tag, a, b, c, d in difflib.SequenceMatcher(None, before.split("\n"), rows, autojunk=False).get_opcodes():
            if tag != "equal":
                self.assertEqual(tag, "insert", self.seen)
                self.assertTrue(first < c and d <= last, self.seen)
                added += rows[c:d]
        self.assertRegex(same(" ".join(added)).lower(), r"context.*memory|memory.*context", self.seen)
        self.assertLess(len(same(" ".join(added))), 500, self.seen)

    def test_3_label_in_the_page(self):
        self.replaced("Label in app.html", "baton/app.html", "frontend_small",
                      '<label for="sound-needs">Needs me</label>', '<label for="sound-needs">Needs my answer</label>',
                      "In baton/app.html, the label for the sound-needs select in Settings says \"Needs me\". Change that label's "
                      "text to \"Needs my answer\". Change nothing else. No tests are needed.")


if __name__ == "__main__":
    unittest.main()
