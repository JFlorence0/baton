"""Every token is counted, and what the workers' own numbers leave out is shown on lines of its own."""
import json
import re
import sys
import time
import unittest

from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import dashboard  # noqa: E402
from test_dashboard import DashboardTest  # noqa: E402


class Counting(DashboardTest):
    def extra(self, n=0, i=-1):
        return self.state(i)["attempts"][n]["extra"]

    def row(self, out, name):
        line = next(x for x in out.splitlines() if name in x)
        return line.split("   (")[0].split()[-4:]

    def test_compaction_and_helpers_apart(self):
        self.scenario(claude=[{"do": "ok", "compacts": [90000, 80000], "helpers": [3000, 40000, 500]}])
        self.baton("run", "hard: x")
        a = self.state()["attempts"][0]
        self.assertEqual(a["tokens"], {"input": 1200, "cached": 5000, "output": 300})  # as ever
        got = a["extra"]
        self.assertEqual((got["compaction"], got["helpers"]), ({"input": 200, "cached": 169800, "output": 0}, {"input": 3000, "cached": 40000, "output": 1900}))
        self.assertTrue(a["counted"])
        out = self.baton("stats")[1]
        self.assertEqual(self.row(out, "+ compaction"), ["1", "200", "170k", "0"])
        self.assertEqual(self.row(out, "+ helper agents"), ["1", "3k", "40k", "2k"])
        self.assertEqual(self.row(out, "= together")[1:], ["4k", "215k", "2k"])
        self.assertNotIn("undercounted", out)
        self.assertIn("compaction (Claude)     200 · 170k · 0", self.baton("show", self.state()["id"])[1])

    def test_without_helpers_it_is_all_compaction(self):
        self.scenario(claude=[{"do": "ok", "compacts": [90000]}])
        self.baton("run", "hard: x")
        self.assertEqual(self.extra(), {"compaction": {"input": 100, "cached": 89900, "output": 700}, "helpers": {"input": 0, "cached": 0, "output": 0}})

    def test_a_resumed_session_counts_only_what_is_new(self):
        self.scenario(claude=[{"do": "checks_fail", "compacts": [90000]}, {"do": "ok", "compacts": [50000]}])
        self.baton("run", "hard: x")
        self.assertEqual([self.extra(n)["compaction"]["cached"] for n in (0, 1)], [89900, 49900])

    def test_a_session_from_before_isnt_guessed(self):
        self.scenario(claude=[{"do": "checks_fail", "old": True}, {"do": "ok", "compacts": [50000]}])
        self.baton("run", "hard: x")
        self.assertNotIn("extra", self.state()["attempts"][1])
        self.assertIn("UNDERCOUNTED: a try was cut off", self.baton("show", self.state()["id"])[1])

    def test_older_runs_are_marked(self):
        self.baton("run", "hard: x")
        path = self.runs()[0] / "state.json"
        state = json.loads(path.read_text())
        del state["counted"]
        path.write_text(json.dumps(state))
        self.baton("run", "hard: y")
        for view in ("stats", "usage"):
            self.assertIn("undercounted: 1 of 2 runs", self.baton(view)[1])
        self.assertIn("UNDERCOUNTED: it's from before", self.baton("show", state["id"])[1])

    def test_sorter_calls_even_the_ones_that_failed(self):
        self.scenario(codex=["error"], claude=["sort:hard", "ok"])
        self.baton("run", "tidy the page")
        rows = [json.loads(x) for x in (self.home / "sorter.jsonl").read_text().splitlines()]
        self.assertEqual([(r["model"], r["outcome"], r["tokens"]) for r in rows],
                         [("gpt-6-luna", "error", None), ("haiku", "ok", {"input": 800, "cached": 0, "output": 60})])
        self.assertEqual({r["run"] for r in rows}, {self.state()["id"]})
        self.scenario(codex=["sort:small", "sort:small", "ok"])
        self.baton("run", "tidy the page")
        self.assertIn("sorter calls            700 · 200 · 50", self.baton("show", self.state()["id"])[1])
        self.assertIn("(1 without numbers)", self.baton("stats")[1])
        self.assertEqual(self.row(self.baton("usage")[1], "+ sorter calls"), ["3", "2k", "200", "110"])

    def test_a_sorter_limit_is_still_seen(self):
        self.scenario(codex=["limit"], claude=["sort:hard", "ok"])
        self.assertIn("haiku", self.baton("run", "tidy the page")[1])
        self.assertEqual(json.loads((self.home / "sorter.jsonl").read_text().splitlines()[0])["outcome"], "usage limit")

    def test_chat_replies(self):
        folder = self.home / "chats"
        folder.mkdir(parents=True)
        reply = {"at": time.time(), "size": 9000, "input": 2000, "cached": 30000, "output": 400, "minutes": None, "showing": False}
        for name, project in (("a", str(self.project.resolve())), ("b", "/elsewhere")):
            (folder / f"{name}.json").write_text(json.dumps({"id": name, "project": project, "replies": [reply]}))
        self.assertEqual(self.row(self.baton("stats")[1], "+ chat replies"), ["1", "2k", "30k", "400"])
        self.assertEqual(self.row(self.baton("stats", "--all")[1], "+ chat replies"), ["2", "4k", "60k", "800"])

    def reviewed(self):
        """A run with a review that found two things, one that found nothing, and one whose reviewer was out."""
        self.baton("run", "hard: x")
        path = self.runs()[0] / "state.json"
        state = json.loads(path.read_text())
        none = {"compaction": {"input": 0, "cached": 0, "output": 0}, "helpers": {"input": 0, "cached": 0, "output": 0}}
        one = {"state": "done", "skip": None, "why": "", "tool": "codex", "model": "gpt-6.2-sol", "effort": "medium", "counted": True,
               "tokens": {"input": 2000, "cached": 30000, "output": 400}, "extra": {}, "findings": [], "unseen": [], "dropped": 0, "untested": False}
        found = [{"file": "app.py", "line": n, "kind": "bug", "problem": f"problem {n}", "fails": f"failure {n}", "is": how, "answer": why}
                 for n, how, why in ((1, "fixed", "handled it"), (2, "rejected", "it can't happen"))]
        state["reviews"] = [dict(one, findings=found, unseen=[{"path": "big.bin", "why": "a binary file"}], dropped=1),
                            dict(one, tool="claude", model="sonnet", extra=none),
                            dict(one, state="skipped", skip="plan", tokens={"input": 0, "cached": 0, "output": 0})]
        state["attempts"].append(dict(state["attempts"][0], n=2, fixes=True))
        path.write_text(json.dumps(state))
        return state["id"]

    def test_reviews_are_counted_apart(self):
        run_id = self.reviewed()
        for view in ("stats", "usage"):
            out = self.baton(view)[1]
            rows = [line.split() for line in out.split("review by", 1)[1].splitlines()[1:3]]
            self.assertEqual(rows, [["gpt-6.2-sol", "1", "0", "2", "1", "1", "0", "1", "1", "2k", "30k", "400"],
                                    ["sonnet", "1", "1", "0", "0", "0", "0", "0", "0", "2k", "30k", "400"]])
            self.assertIn("didn't see every changed file, 1 file in all", out)
            self.assertIn("fix turns after a review: 1 · input 1k · cached 5k · output 300 (already in the workers' own numbers)", out)
            self.assertEqual(self.row(out, "workers, as listed above"), ["2", "2k", "10k", "600"])
            self.assertEqual(self.row(out, "+ reviews"), ["2", "4k", "60k", "800"])  # the one that was skipped asked nobody
            self.assertEqual(self.row(out, "= together")[1:], ["6k", "70k", "1k"])
        self.assertIn("reviews                 4k · 60k · 800", self.baton("show", run_id)[1])

    def test_show_lists_every_finding_and_every_file_not_seen(self):
        out = self.baton("show", self.reviewed())[1]
        for line in ("Reviewed by gpt-6.2-sol: 2 found, 1 fixed, 1 rejected, 1 file not seen",
                     "1. fixed (bug): app.py:1: problem 1. How it fails: failure 1", "the worker said: handled it",
                     "2. rejected (bug): app.py:2: problem 2. How it fails: failure 2", "the worker said: it can't happen",
                     "left out: 1 finding without a real file, a line or how it fails", "not seen: big.bin: a binary file",
                     "Reviewed by sonnet: nothing found", "Not reviewed: Codex's plan is out", "The fixes weren't reviewed again: "):
            self.assertIn(line, out)

    def test_without_reviews_there_is_no_block(self):
        self.baton("run", "hard: x")
        for view in ("stats", "usage"):
            self.assertNotIn("review by", self.baton(view)[1])
        self.assertNotIn("review:", self.baton("show", self.state()["id"])[1])

    def test_a_review_cut_off_without_totals_is_undercounted(self):
        run_id = self.reviewed()
        path = self.runs()[0] / "state.json"
        state = json.loads(path.read_text())
        state["reviews"] = [dict(state["reviews"][1], state="cut off", tokens={"input": 0, "cached": 0, "output": 0})]
        path.write_text(json.dumps(state))
        self.assertIn("UNDERCOUNTED: a review was cut off", self.baton("show", run_id)[1])
        self.assertIn("cut off before the end: 1 review", self.baton("stats")[1])

    def test_the_dashboard_has_the_same(self):
        self.scenario(claude=[{"do": "ok", "compacts": [90000]}])
        self.baton("run", "hard: x")
        data = self.data(self.dashboard()[2])
        [run] = data["runs"]
        self.assertEqual((run["attempts"][0]["extra"]["compaction"]["cached"], run["low"], data["calls"]), (89900, False, []))
        self.assertIn("= together", dashboard.TEMPLATE.read_text())


if __name__ == "__main__":
    unittest.main()
