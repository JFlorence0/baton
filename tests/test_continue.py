"""continue, wait, status and stats, and the handoff note going stale."""
import json
import subprocess
import sys
import unittest

from helpers import BATON, BatonTest


class ContinueTest(BatonTest):
    def test_answer_resumes_the_same_session(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.baton("run", "feature: add a share button to recipes")
        code, out = self.baton("continue")
        self.assertEqual(code, 10)
        self.assertIn("waiting for your decision", out)
        self.assertIn('baton continue', out)
        code, out = self.baton("continue", "B: green")
        self.assertEqual(code, 0, out)
        first, second = self.calls("claude")
        self.assertIn("--resume", second["argv"])
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], self.state()["sessions"]["first"])
        self.assertIn("The user's decision: B: green", second["prompt"])
        self.assertEqual(self.state()["status"], "done")

    def test_continue_by_id_with_answer(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.baton("run", "feature: add a share button to recipes")
        run_id = self.state()["id"]
        code, out = self.baton("continue", run_id[:15], "A: blue")  # a unique prefix of 6 or more
        self.assertEqual(code, 0, out)

    def test_switch_hands_an_errored_run_to_the_other_plan(self):
        self.scenario(claude=["error"], codex=["ok"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertIn("`baton continue --switch`", out)
        code, out = self.baton("continue", "--switch")
        self.assertEqual(code, 0, out)
        self.assertIn("handing run", out)
        self.assertIn("TAKING OVER", self.calls("codex")[0]["prompt"])
        self.assertEqual(self.state()["status"], "done")

    def test_switch_refused_for_routes_that_never_switch(self):
        self.scenario(claude=["error"])
        self.baton("run", "art: draw the pancake card")
        code, out = self.baton("continue", "--switch")
        self.assertIn("never switches models", out)

    def test_continue_from_a_subfolder_picks_the_latest_unfinished_run(self):
        # calls are counted across both runs: run 1 = claude error; run 2 = claude limit, codex limit
        self.scenario(claude=["error", "limit_midway", "ok"], codex=["limit"])
        self.baton("run", "feature: older task")
        self.baton("run", "feature: newer task")
        newer = [json.loads((d / "state.json").read_text()) for d in self.runs()]
        newer = next(s for s in newer if s["task"] == "newer task")
        self.assertEqual(newer["status"], "out_of_plans")
        sub = self.project / "src"
        sub.mkdir()
        p = subprocess.run([sys.executable, str(BATON), "continue"], cwd=sub, env=self.env(), capture_output=True, text=True)
        self.assertIn("continuing run " + newer["id"], p.stdout)

    def test_a_dead_running_run_counts_as_interrupted(self):
        self.scenario(claude=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        path = self.runs()[-1] / "state.json"
        s = json.loads(path.read_text())
        s.update(status="running", pid=999999)
        path.write_text(json.dumps(s))
        code, out = self.baton("status")
        self.assertIn("interrupted", out)
        code, out = self.baton("continue")
        self.assertIn("continuing run", out)

    def test_nothing_to_continue(self):
        code, out = self.baton("continue")
        self.assertEqual(code, 1)
        self.assertIn("nothing unfinished", out)

    def test_stale_note_is_flagged_in_the_handoff(self):
        self.scenario(claude=[{"do": "limit_midway", "edit_after_note": "late.txt"}], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("NOTE IS BEHIND", prompt)
        self.assertIn("late.txt", prompt.split("NOTE IS BEHIND")[1])
        self.assertIn("edited late.txt", prompt)

    def test_the_note_is_for_decisions_not_every_file(self):
        self.scenario(claude=["limit_midway"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        first, backup = self.calls("claude")[0]["prompt"], self.calls("codex")[0]["prompt"]
        self.assertIn("never after each file", first)
        self.assertIn("It doesn't exist yet", first)
        self.assertNotIn("It doesn't exist yet", backup)
        self.assertIn("The last worker's note is there", backup)

    def test_background_run_then_wait(self):
        self.scenario(claude=["slow"])
        code, out = self.baton("run", "feature: add a share button to recipes", "--background")
        self.assertEqual(code, 0, out)
        self.assertIn("started", out)
        job = out.split("started ")[1].split()[0]
        code, out = self.baton("wait", job, "--timeout", "0")
        self.assertEqual(code, 4)
        self.assertIn("still running", out)
        code, out = self.baton("wait")
        self.assertEqual(code, 0, out)
        self.assertIn(f"baton {job} · feature · done", out)
        self.assertEqual(self.state()["id"], job)

    def test_background_continue_with_answer(self):
        self.scenario(claude=["needs_decision", "ok"])
        code, out = self.baton("run", "feature: add a share button to recipes", "--background")
        job = out.split("started ")[1].split()[0]
        code, out = self.baton("wait", job)
        self.assertEqual(code, 10, out)
        code, out = self.baton("continue", "A: blue", "--background")
        code, out = self.baton("wait", job)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["status"], "done")

    def test_status_and_stats(self):
        self.scenario(claude=["limit_midway", "checks_fail", "checks_fail", "ok"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        self.baton("run", "feature: add a shopping list export")
        code, out = self.baton("status")
        self.assertEqual(out.count("done"), 2)
        code, out = self.baton("stats")
        lines = {line.split()[0]: line.split() for line in out.splitlines()}
        self.assertEqual(lines["feature"][1:6], ["2", "2", "1", "1", "1"])  # runs, done, limits, backup, moved up
        self.assertEqual(lines["claude"][1:3], ["4", "1"])                  # tries, limits
        self.assertEqual(lines["codex"][1:3], ["1", "0"])


if __name__ == "__main__":
    unittest.main()
