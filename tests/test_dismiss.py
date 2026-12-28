"""`baton dismiss`: off the dashboard's "Needs you" box, still in the history."""
import json
import os
import unittest

from helpers import BatonTest


class DismissTest(BatonTest):
    def runs_ending(self, *steps):
        """One run per step, oldest first. Returns their ids."""
        self.scenario(claude=list(steps))
        ids = []
        for n in range(len(steps)):
            self.baton("run", f"feature: task number {n}")
            ids.append(self.state()["id"])
        return ids

    def saved(self, run_id):
        return json.loads((self.home / "runs" / run_id / "state.json").read_text())

    def rewrite(self, run_id, **changes):
        path = self.home / "runs" / run_id / "state.json"
        path.write_text(json.dumps(dict(self.saved(run_id), **changes)))

    def test_dismiss_marks_the_run_and_keeps_its_status_and_history(self):
        [run_id] = self.runs_ending("error")
        before = self.saved(run_id)
        _, stats = self.baton("stats")
        code, out = self.baton("dismiss", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn(f"dismissed: {run_id} (error): task number 0", out)
        self.assertIn("Run `baton dashboard` again", out)
        after = self.saved(run_id)
        self.assertTrue(after.pop("dismissed"))
        self.assertEqual(after, before)  # nothing else changed, `updated` included
        self.assertEqual(self.baton("stats")[1], stats)
        _, status = self.baton("status")
        self.assertIn(run_id, status)
        self.assertIn("error", status)
        self.assertIn(run_id, self.baton("usage")[1])
        _, show = self.baton("show", run_id)
        self.assertIn(f"baton dismiss --undo {run_id}", show)

    def test_several_ids_by_prefix_and_from_another_project(self):
        first, second = self.runs_ending("error", "needs_decision")
        self.rewrite(first, id="aaaaaa-first", project="/elsewhere")
        (self.home / "runs" / first).rename(self.home / "runs" / "aaaaaa-first")
        code, out = self.baton("dismiss", "aaaaaa", second)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.saved("aaaaaa-first")["dismissed"])
        self.assertTrue(self.saved(second)["dismissed"])

    def test_an_interrupted_run_can_be_dismissed(self):
        [run_id] = self.runs_ending("ok")
        self.rewrite(run_id, status="running", pid=999999)
        code, out = self.baton("dismiss", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("(interrupted)", out)

    def test_one_bad_id_dismisses_none(self):
        failed, finished, live = self.runs_ending("error", "ok", "error")
        self.rewrite(live, status="running", pid=os.getpid(), pid_started=None)
        for bad, code_wanted, says in ((finished, 1, "finished normally, so there's nothing to dismiss"),
                                       (live, 1, "is still running"),
                                       ("nosuchrun", 2, "no run 'nosuchrun'"),
                                       (failed[:5], 2, f"no run '{failed[:5]}'")):
            code, out = self.baton("dismiss", failed, bad)
            self.assertEqual(code, code_wanted, out)
            self.assertIn(says, out)
            self.assertIn("nothing was dismissed", out)
            self.assertNotIn("dismissed", self.saved(failed))

    def test_an_ambiguous_prefix_is_refused(self):
        first, second = self.runs_ending("error", "error")
        for old, new in ((first, "aaaaaa-one"), (second, "aaaaaa-two")):
            self.rewrite(old, id=new)
            (self.home / "runs" / old).rename(self.home / "runs" / new)
        code, out = self.baton("dismiss", "aaaaaa")
        self.assertEqual(code, 2, out)
        self.assertIn("matches more than one run", out)
        self.assertNotIn("dismissed", self.saved("aaaaaa-one"))

    def test_undo(self):
        [run_id] = self.runs_ending("error")
        self.baton("dismiss", run_id)
        code, out = self.baton("dismiss", "--undo", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("brought back", out)
        self.assertNotIn("dismissed", self.saved(run_id))
        code, out = self.baton("dismiss", "--undo", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("nothing to undo", out)

    def test_plain_continue_skips_dismissed_runs(self):
        older, newer = self.runs_ending("error", "error")
        self.baton("dismiss", newer)
        self.scenario(claude=["ok"])
        code, out = self.baton("continue")
        self.assertEqual(code, 0, out)
        self.assertIn("continuing run " + older, out)
        code, out = self.baton("continue")
        self.assertEqual(code, 1, out)
        self.assertIn("nothing unfinished", out)
        self.assertIn("Dismissed runs are skipped", out)

    def reminder(self):
        _, out = self.baton("status")
        return [line for line in out.splitlines() if line.startswith("waiting for you:")]

    def test_the_status_reminder_skips_dismissed_runs(self):
        older, newer = self.runs_ending("needs_decision", "needs_decision")
        self.assertIn(newer, self.reminder()[0])
        self.baton("dismiss", newer)
        self.assertIn(older, self.reminder()[0])
        self.baton("dismiss", older)
        self.assertEqual(self.reminder(), [])
        _, out = self.baton("status")  # still listed, with their real status
        for run_id in (older, newer):
            [line] = [line for line in out.splitlines() if line.startswith(run_id)]
            self.assertIn("needs_decision", line)
        self.baton("dismiss", "--undo", newer)
        self.assertIn(newer, self.reminder()[0])
        self.scenario(claude=["needs_decision"])
        self.baton("continue", older, "go on")
        self.assertNotIn("dismissed", self.saved(older))
        self.baton("dismiss", newer)
        self.assertIn(older, self.reminder()[0])

    def test_continue_by_id_clears_the_dismissal(self):
        [run_id] = self.runs_ending("error")
        self.baton("dismiss", run_id)
        self.scenario(claude=["error", "error"])
        code, out = self.baton("continue", run_id)
        self.assertIn("continuing run " + run_id, out)
        self.assertEqual(self.saved(run_id)["status"], "error")
        self.assertNotIn("dismissed", self.saved(run_id))


if __name__ == "__main__":
    unittest.main()
