"""The review as part of a job: the one fix turn, every way it can end, and stopping it."""
import json
import os
import signal
import subprocess
import sys
import unittest

from app_helpers import AppTest, wait_for
from helpers import PROJECT_CONFIG, ROOT

sys.path.insert(0, str(ROOT))
from baton import jobs, reviewed, runs  # noqa: E402

TEST = "npm test -- fake.test.ts"
WORK = {"do": "ok", "write": {"app.py": "one\ntwo\n"}}
FOUND = {"do": "finds", "findings": [{"file": "app.py", "line": n, "kind": "bug", "problem": f"problem {n}", "fails": f"failure {n}"}
                                     for n in (1, 2)]}
BOTH = "Done.\nREVIEW 1: fixed -- handled it\nREVIEW 2: rejected -- it can't happen\nSUMMARY: it works\nCHECKS: pass"


def fix(answer=BOTH, *script, **more):
    """A fix turn that edits app.py, runs the test, and ends with this answer."""
    steps = list(script) or [["edit", "app.py", "one\nfixed\n"], ["run", TEST, 0, "1 passed"]]
    return dict({"do": "ok", "script": steps, "answer": answer}, **more)


class ReviewJobs(AppTest):
    def setUp(self):
        super().setUp()
        for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)
        self.set_config(review={"on": True})

    def run_job(self, task="feature: add a timer"):
        return self.baton("run", task)

    def only(self):
        [found] = self.state()["reviews"]
        return found

    def outcomes(self):
        return [f["is"] for f in self.only()["findings"]]

    def fix_attempts(self):
        return [a for a in self.state()["attempts"] if a.get("fixes")]

    def check_one_review_one_turn(self):
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(len(self.fix_attempts()), 1)


class TheFixTurn(ReviewJobs):
    def through(self, task, tool, reviewer):
        self.scenario(**{tool: [WORK, fix()], "review": [FOUND]})
        code, out = self.run_job(task)
        self.assertEqual(code, 0, out)
        first, second = self.state()["attempts"]
        self.assertEqual((first["tool"], second["tool"], second.get("fixes")), (tool, tool, True))
        self.assertEqual(first["session"], second["session"])
        self.assertEqual((self.only()["tool"], self.only()["state"], self.outcomes()), (reviewer, "done", ["fixed", "rejected"]))
        self.assertEqual(self.only()["findings"][1]["answer"], "it can't happen")
        self.assertFalse(self.only()["untested"])
        asked = self.calls(tool)[-1]["prompt"]
        self.assertIn("1. app.py:1 (bug): problem 1", asked)
        self.assertIn("2 found, 1 fixed, 1 rejected", out)
        self.assertNotIn("REVIEW 1:", out)
        self.check_one_review_one_turn()

    def test_a_claude_worker(self):
        self.through("feature: add a timer", "claude", "codex")

    def test_a_codex_worker(self):
        self.through("small: fix the login page", "codex", "claude")  # sensitive, so the off list doesn't count

    def test_a_grok_worker(self):
        grok = {"use_for": "features", "first": "grok-4.7 medium", "backup": "sonnet low", "cost": 3}
        self.set_config(routes=dict(PROJECT_CONFIG["routes"], feature=grok))
        self.through("feature: add a timer", "grok", "codex")

    def test_codex_takes_over_what_its_review_found_in_ollama_work(self):
        from test_ollama_workers import LOCAL, SHOW, calls, done, offline
        route = dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL)
        self.set_config(routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.scenario(review=[FOUND, dict(do="finds", findings=[])], codex=["ok"])
        offline(self, [SHOW, calls(("edit_file", dict(path="app.py", old="", new="one\ntwo\n"))), done()])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        state = self.state()
        self.assertEqual([a["tool"] for a in state["attempts"]], ["ollama", "codex"])
        self.assertFalse(self.fix_attempts())
        first, after = state["reviews"]
        self.assertEqual((first["tool"], first["state"], first["handed"]), ("codex", "done", True))
        self.assertEqual(after["tool"], "claude")  # what took over gets its own independent review
        prompt = (self.runs()[0] / "attempt-2.prompt.txt").read_text()
        self.assertIn("app.py:1: problem 1", prompt)
        self.assertIn("+two", prompt)

    def test_findings_left_unanswered_stay_open(self):
        self.scenario(claude=[WORK, fix("Done.\nREVIEW 1: rejected\nCHECKS: pass")], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.outcomes(), ["open", "open"])
        self.assertIn("open: app.py:1 problem 1 Fails: failure 1", out)
        self.assertIn("app.py:2: problem 2", (self.runs()[-1] / "handoff.md").read_text())
        self.check_one_review_one_turn()

    def test_fixed_without_an_edit_is_open_and_needs_no_new_test(self):
        self.scenario(claude=[WORK, fix("REVIEW 1: fixed -- sure\nREVIEW 2: rejected -- no\nCHECKS: pass", ["say", "looked"])], review=[FOUND])
        self.assertEqual(self.run_job()[0], 0)
        self.assertEqual(self.outcomes(), ["open", "rejected"])
        self.assertFalse(self.only()["untested"])

    def test_no_test_after_the_last_fix_is_said(self):
        self.scenario(claude=[WORK, fix(BOTH, ["run", TEST, 0, "1 passed"], ["edit", "app.py", "one\nfixed\n"])], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.only()["untested"])
        self.assertIn(f"check this: {reviewed.UNTESTED}", out)

    def test_a_new_file_in_the_fix_turn_is_not_seen(self):
        self.scenario(claude=[WORK, fix(BOTH, ["edit", "helper.py", "x\n"], ["edit", "app.py", "one\nfixed\n"])], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.only()["unseen"], [{"path": "helper.py", "why": "first changed in the fix turn, after the review"}])
        self.assertIn("1 file not seen", out)

    def test_nothing_found_means_no_fix_turn(self):
        self.scenario(claude=[WORK])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertIn("nothing found", out)
        self.assertEqual(len(self.state()["attempts"]), 1)
        self.assertTrue(self.state()["sensitive"] is False)

    def test_failed_tests_after_the_fix_end_it_without_another_try(self):
        failing = fix(BOTH.replace("CHECKS: pass", "CHECKS: fail"), ["edit", "app.py", "one\nbroken\n"], ["run", TEST, 1, "1 failed"])
        self.scenario(claude=[WORK, failing], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 1, out)
        self.assertEqual((self.state()["status"], self.only()["state"]), ("checks_failed", "done"))
        self.assertEqual(self.outcomes(), ["fixed", "rejected"])
        self.check_one_review_one_turn()
        self.assertEqual(len(self.state()["attempts"]), 2)

    def test_giving_up_ends_it_without_a_stronger_model(self):
        self.scenario(claude=[WORK, fix("RESULT: not finished: too hard\nCHECKS: none")], review=[FOUND])
        self.assertEqual(self.run_job()[0], 1)
        self.assertEqual((self.state()["status"], len(self.state()["attempts"])), ("not_finished", 2))

    def test_tests_that_fail_before_the_review_mean_no_review(self):
        self.scenario(claude=["checks_fail"], codex=["checks_fail"])
        self.run_job()
        self.assertEqual(self.calls("review"), [])
        self.assertNotIn("reviews", self.state())


class TheOtherPlan(ReviewJobs):
    def test_out_before_the_call(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "limits.jsonl").write_text(json.dumps({"tool": "codex", "resets": "in 2 hours", "time": runs.now()}) + "\n")
        self.scenario(claude=[WORK])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertIn("Not reviewed: Codex's plan is out", out)
        self.assertEqual(self.calls("review"), [])

    def test_out_during_the_call(self):
        self.scenario(claude=[WORK], review=["limit"])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.state()["status"], self.only()["skip"]), ("done", "plan"))
        self.assertEqual(len(self.state()["attempts"]), 1)


class CutShort(ReviewJobs):
    def test_a_limit_with_nothing_edited_is_done_with_the_findings_open(self):
        self.scenario(claude=[WORK, {"do": "limit"}], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.state()["status"], self.only()["state"], self.outcomes()), ("done", "done", ["open", "open"]))
        self.assertEqual(self.calls("codex"), [])  # no handover

    def test_an_error_with_nothing_edited_too(self):
        self.scenario(claude=[WORK, "error"], review=[FOUND])
        self.assertEqual(self.run_job()[0], 0)
        self.assertEqual(self.outcomes(), ["open", "open"])

    def test_a_limit_after_an_edit_stops_and_continues_in_the_same_session(self):
        cut = fix(BOTH, ["edit", "app.py", "one\nhalf\n"])
        cut["do"] = "limit_midway"
        self.scenario(claude=[WORK, cut, fix()], review=[FOUND])
        code, out = self.run_job()
        self.assertEqual(code, 1, out)
        self.assertEqual((self.state()["status"], self.only()["state"]), ("limit_stopped", "fixing"))
        self.assertEqual(self.calls("codex"), [])
        code, out = self.baton("continue")
        self.assertEqual(code, 0, out)
        self.assertEqual(len({a["session"] for a in self.state()["attempts"]}), 1)
        self.assertIn("problem 1", self.calls("claude")[-1]["prompt"])
        self.assertEqual((self.only()["state"], self.outcomes()), ("done", ["fixed", "rejected"]))
        self.assertEqual(len(self.calls("review")), 1)


class Stopping(ReviewJobs):
    def reviewing(self):
        self.scenario(claude=[WORK, fix()], review=["hangs", FOUND])
        run_id = self.start_outside()
        reviewer = int(wait_for(lambda: (self.fake / "reviewing").exists() and (self.fake / "reviewing").read_text(), what="the reviewer"))
        return run_id, reviewer

    def then_continues(self, run_id):
        code, out = self.baton("continue", run_id)
        self.assertEqual(code, 0, out)
        self.assertEqual([r["state"] for r in self.state()["reviews"]], ["cut off", "done"])
        self.assertEqual(self.state()["status"], "done")
        self.assertEqual(len(self.fix_attempts()), 1)

    def test_a_stop_during_the_review(self):
        run_id, reviewer = self.reviewing()
        code, out = self.baton("stop")
        self.assertEqual(code, 0, out)
        self.assertEqual(runs.started_at(reviewer), "")
        self.assertEqual((self.state()["status"], self.state()["reviews"][0]["state"]), ("stopped", "cut off"))
        self.then_continues(run_id)

    def test_a_reviewer_left_by_a_crash(self):
        run_id, reviewer = self.reviewing()
        baton = self.saved(run_id)["pid"]
        os.kill(baton, signal.SIGKILL)
        wait_for(lambda: not runs.started_at(baton), what="baton to go")
        run = runs.Run(self.home / "runs" / run_id)
        self.assertIn(reviewer, [p["pid"] for p in jobs.left(run) if p["ours"]])
        self.assertEqual(self.baton("stop", run_id)[0], 0)
        self.assertEqual(runs.started_at(reviewer), "")
        self.assertEqual(self.state()["reviews"][0]["state"], "cut off")
        self.then_continues(run_id)

    def test_continuing_after_a_crash_stops_the_reviewer_first(self):
        run_id, reviewer = self.reviewing()
        os.kill(self.saved(run_id)["pid"], signal.SIGKILL)
        code, out = self.baton("continue", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("its reviewer was still running", out)
        self.assertEqual(runs.started_at(reviewer), "")


if __name__ == "__main__":
    unittest.main()
