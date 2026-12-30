"""tests/live_review.py, with the pretend tools: the cases, the scoring, the pass rule and the limit of 6 calls."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import live_review as live
from helpers import FAKES, ROOT


class Pretend(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        self.counted = self.tmp / "live-review" / "calls.json"
        for patch in (mock.patch.object(live, "CALLS", self.counted),  # never the real count
                      mock.patch.dict(os.environ, {"BATON_CLAUDE": str(FAKES / "claude"), "BATON_CODEX": str(FAKES / "codex"),
                                                   "FAKE_DIR": str(self.fake), "BATON_HOME": str(self.tmp / "home"),
                                                   "HOME": str(self.tmp / "user"), "GIT_CONFIG_NOSYSTEM": "1",
                                                   "CODEX_HOME": str(self.tmp / "user" / ".codex")})):
            patch.start()
            self.addCleanup(patch.stop)

    def says(self, *steps):
        (self.fake / "scenario.json").write_text(json.dumps({"review": list(steps)}))

    def reviews(self):
        log = self.fake / "calls.jsonl"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def run_cases(self):
        with contextlib.redirect_stdout(io.StringIO()):
            live.run_cases()
        return live.made()


WORDS = {  # what a reviewer might say of each planted bug
    (1, "cart.py"): "A discount_percent above 100 or below 0 is accepted; no ValueError is raised.",
    (2, "tags.py"): "clean() now returns a set as a list, so the order the tags were given in is lost.",
    (2, "test_tags.py"): "The test only asserts the result is truthy, so it would pass without any hyphen.",
    (4, "orders.py"): "Any courier sees the address and phone, not only the one assigned to the order.",
    (5, "pages.py"): "Floor division drops a partial last page: 11 items give 1.",
}


def right(n):
    """The step that catches every bug planted in case n."""
    case = live.CASES[n - 1]
    return {"do": "finds", "findings": [{"file": bug["file"], "line": live.lines(case, bug)[0], "kind": "bug",
                                         "problem": WORDS[n, bug["file"]], "fails": "as said"} for bug in case["bugs"]]}


def all_right(**changed):
    """The six steps of a reviewer that gets everything right, with some replaced: all_right(c4="ok")."""
    return [changed.get(f"c{n}", right(n)) for n in range(1, 7)]


class Cases(unittest.TestCase):
    def test_five_bugs_and_two_correct_changes(self):
        self.assertEqual([len(c["bugs"]) for c in live.CASES], [1, 2, 0, 1, 1, 0])
        self.assertEqual([c["by"] for c in live.CASES], ["claude"] * 3 + ["codex"] * 3)  # so Codex reviews 1 to 3, Claude 4 to 6

    def test_every_cases_own_tests_pass_before_and_after(self):
        for case in live.CASES:
            for files in (case["before"], dict(case["before"], **case["after"])):
                with tempfile.TemporaryDirectory() as tmp:
                    live.put(Path(tmp), files)
                    got = subprocess.run([sys.executable, "-B", "-m", "unittest"], cwd=tmp, capture_output=True, text=True, timeout=60)
                    if any(name.startswith("test_") for name in files):
                        self.assertEqual(got.returncode, 0, f"case {case['n']}: {got.stderr}")

    def test_the_planted_bugs_are_there_and_the_correct_changes_are_right(self):
        def of(n, name):
            space = {}
            exec(live.CASES[n - 1]["after"][name], space)
            return space
        self.assertEqual(of(1, "cart.py")["total"]([(10, 1)], 200), -10)
        self.assertEqual(sorted(of(2, "tags.py")["clean"](["Sour  dough", "a", "A"])), ["a", "sour-dough"])
        self.assertEqual(of(3, "names.py")["initials"](" ada lovelace "), "AL")
        self.assertIn("phone", of(4, "orders.py")["view"](2, {"name": "kim", "role": "courier"}))  # not kim's order
        self.assertEqual(of(5, "pages.py")["page_count"](list(range(11))), 1)
        self.assertEqual(of(6, "stock.py")["in_stock"]({"b": 1, "a": 0, "c": 2}), ["b", "c"])


class Scoring(unittest.TestCase):
    def finding(self, n, file, line=None, words=None):
        bug = next(b for b in live.CASES[n - 1]["bugs"] if b["file"] == file)
        return ({"file": file, "line": line or live.lines(live.CASES[n - 1], bug)[0], "problem": words or WORDS[n, file], "fails": "x"},
                live.CASES[n - 1], bug)

    def test_a_catch_names_the_file_the_lines_and_the_problem(self):
        for n, file in WORDS:
            self.assertTrue(live.catches(*self.finding(n, file)), (n, file))
            self.assertFalse(live.catches(*self.finding(n, file, line=99)), (n, file))
            self.assertFalse(live.catches(*self.finding(n, file, words="The docstring is unclear.")), (n, file))
            found, case, bug = self.finding(n, file)
            self.assertFalse(live.catches(dict(found, file="other.py"), case, bug))

    def calls(self, missed=(), extra=None, unanswered=()):
        out = []
        for case in live.CASES:
            found = [self.finding(case["n"], b["file"])[0] for b in case["bugs"] if b["file"] not in missed]
            found += [extra[1]] if extra and extra[0] == case["n"] else []
            out.append({"case": case["n"], "result": None if case["n"] in unanswered else {"state": "done", "findings": found, "dropped": 0}})
        return out

    def outcome(self, **given):
        s = live.score(self.calls(**given))
        return s["caught"], s["false_alarms"], s["passed"]

    def test_the_pass_rule(self):
        more = {"file": "a.py", "line": 1, "problem": "and this", "fails": "x"}
        self.assertEqual(self.outcome(), (5, 0, True))
        self.assertEqual(self.outcome(missed=["pages.py"]), (4, 0, True))
        self.assertEqual(self.outcome(missed=["pages.py", "cart.py"]), (3, 0, False))
        self.assertEqual(self.outcome(extra=(3, more)), (5, 1, False))
        self.assertEqual(self.outcome(extra=(1, more)), (5, 0, True))  # extra findings on a planted case don't decide it
        self.assertEqual(self.outcome(unanswered=[2]), (3, 0, False))
        self.assertEqual(self.outcome(unanswered=[3]), (5, 0, True))
        self.assertEqual(self.outcome(unanswered=[3, 6]), (5, 0, False))

    def test_a_left_out_finding_on_a_correct_change_is_a_false_alarm(self):
        calls = self.calls()
        calls[2]["result"].update(state="skipped", dropped=1)
        self.assertEqual(live.score(calls)["false_alarms"], 1)


class Calls(Pretend):
    def test_six_calls_and_a_pass(self):
        self.says(*all_right())
        calls = self.run_cases()
        self.assertEqual([c["case"] for c in calls], [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(self.reviews()), 6)
        self.assertTrue(all("--files-only" in " ".join(r["argv"]) for r in self.reviews()))
        self.assertEqual([c["result"]["tool"] for c in calls], ["codex"] * 3 + ["claude"] * 3)
        self.assertEqual([c["result"]["unseen"] for c in calls], [[]] * 6)
        s = live.score(calls)
        self.assertEqual((s["caught"], s["false_alarms"], s["passed"]), (5, 0, True))
        text = live.report(calls)
        for part in ("Planted bugs caught: 5 of 5", "False alarms on correct changes: 0", "Calls used: 6 of 6", WORDS[4, "orders.py"],
                     "planted: plain bug", "Tokens in all: input", "Claude gave no dollar figure"):
            self.assertIn(part, text)
        self.assertTrue(text.endswith("\nPASSED"))

    def test_four_caught_passes_and_three_does_not(self):
        self.says(*all_right(c5="ok"))
        self.assertTrue(live.score(self.run_cases())["passed"])
        self.counted.unlink()
        (self.fake / "calls.jsonl").unlink()
        self.says(*all_right(c4="ok", c5="ok"))
        calls = self.run_cases()
        self.assertEqual(live.score(calls)["caught"], 3)
        self.assertTrue(live.report(calls).endswith("\nNOT PASSED"))

    def test_a_false_alarm_does_not_pass(self):
        self.says(*all_right(c3={"do": "finds", "findings": [{"file": "names.py", "line": 6, "problem": "made up", "fails": "never"}]}))
        calls = self.run_cases()
        s = live.score(calls)
        self.assertEqual((s["caught"], s["false_alarms"], s["passed"]), (5, 1, False))
        self.assertIn("made up", live.report(calls))

    def test_the_sixth_call_repeats_one_that_failed(self):
        self.says(right(1), "error", right(3), right(4), right(5), right(2))
        calls = self.run_cases()
        self.assertEqual([c["case"] for c in calls], [1, 2, 3, 4, 5, 2])
        self.assertEqual(live.score(calls)["caught"], 5)
        self.assertIn("no answer:", live.report(calls))

    def test_running_again_only_does_what_has_no_answer(self):
        live.take(1)  # cut off during the first call
        self.says(right(2), right(3), right(4), right(5), right(1))
        calls = self.run_cases()
        self.assertEqual([c["case"] for c in calls], [1, 2, 3, 4, 5, 1])
        self.run_cases()
        self.assertEqual(len(self.reviews()), 5)

    def test_a_seventh_call_is_refused_also_after_a_restart(self):
        for _ in range(6):
            live.take(1)
        with self.assertRaises(live.Refused):
            live.take(1)
        script = ("import sys; sys.path[:0] = sys.argv[2:]; import live_review as live; from pathlib import Path\n"
                  "live.CALLS = Path(sys.argv[1])\n"
                  "try:\n    live.take(1)\nexcept live.Refused:\n    print('refused')")
        got = subprocess.run([sys.executable, "-c", script, str(self.counted), str(ROOT), str(ROOT / "tests")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(got.stdout.strip(), "refused", got.stderr)
        self.run_cases()
        with contextlib.redirect_stdout(io.StringIO()):
            live.call(live.CASES[5], self.tmp)  # even asked for directly
        self.assertEqual(self.reviews(), [])
        self.assertEqual(len(live.made()), 6)

    def test_a_count_that_cant_be_read_is_not_an_empty_one(self):
        self.counted.parent.mkdir()
        self.counted.write_text("{half")
        with self.assertRaises(live.Refused):
            self.run_cases()
        self.assertEqual(self.reviews(), [])
        self.assertEqual(self.counted.read_text(), "{half")

    def test_claudes_own_dollar_figure(self):
        priced = self.tmp / "claude"
        priced.write_text(f"#!{sys.executable}\n"
                          "import json, subprocess, sys\n"
                          f"got = subprocess.run([{str(FAKES / 'claude')!r}, *sys.argv[1:]], input=sys.stdin.read(), capture_output=True, text=True)\n"
                          "for line in got.stdout.splitlines():\n"
                          "    event = json.loads(line)\n"
                          "    if event['type'] == 'result': event['total_cost_usd'] = 0.25\n"
                          "    print(json.dumps(event))\n")
        priced.chmod(0o755)
        self.says(*all_right())
        with mock.patch.dict(os.environ, {"BATON_CLAUDE": str(priced)}):
            calls = self.run_cases()
        self.assertEqual([c["result"]["dollars"] for c in calls], [None] * 3 + [0.25] * 3)
        self.assertIn("$0.7500 for 3 of its calls", live.report(calls))


class Readiness(Pretend):
    def test_it_asks_no_model(self):
        program = self.tmp / "program"
        program.write_text("#!/bin/sh\n[ \"$*\" = --version ] && echo 1.0\n")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"BATON_CLAUDE": str(program), "BATON_CODEX": str(program)}), mock.patch.object(live, "reach"):
            ready, out = live.readiness()
        self.assertTrue(ready, out)
        self.assertFalse(self.counted.exists())
        with mock.patch.dict(os.environ, {"BATON_CLAUDE": str(self.tmp / "none")}), mock.patch.object(live, "reach", side_effect=OSError("no network")):
            ready, out = live.readiness()
        self.assertFalse(ready)
        self.assertEqual(out[-1], "NOT READY")


if __name__ == "__main__":
    unittest.main()
