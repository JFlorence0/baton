"""`baton stop`: ends a run and its worker, only ever baton's own processes, and leaves the run resumable."""
import json
import os
import signal
import subprocess
import sys
import unittest
from unittest import mock

from app_helpers import AppTest, wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import local_queue, runs  # noqa: E402


def gone(pid):
    return not runs.started_at(pid)


class Stop(AppTest):
    def hanging(self, **step):
        self.scenario(claude=[dict({"do": "hangs"}, **step), "ok"])
        run_id = self.start_outside()
        worker, helper = map(int, wait_for(lambda: (self.fake / "hanging").exists() and (self.fake / "hanging").read_text().split(), what="the worker"))
        return run_id, worker, helper

    def rewrite(self, run_id, **changes):
        path = self.home / "runs" / run_id / "state.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **changes)))

    def test_stops_baton_its_worker_and_what_the_worker_started_then_continues_the_same_session(self):
        run_id, worker, helper = self.hanging()
        baton = self.saved(run_id)["pid"]
        code, out = self.baton("stop")
        self.assertEqual(code, 0, out)
        self.assertIn(f"stopped {run_id}", out)
        for pid in (baton, worker, helper):
            self.assertTrue(gone(pid), pid)
        s = self.saved(run_id)
        self.assertEqual((s["status"], s["attempts"][-1]["outcome"]), ("stopped", "interrupted"))
        self.assertIn("You stopped it", s["message"])
        self.assertEqual(self.baton("wait", run_id)[0], 1)
        code, out = self.baton("continue")
        self.assertEqual(code, 0, out)
        s = self.saved(run_id)
        self.assertEqual((s["status"], len({a["session"] for a in s["attempts"]})), ("done", 1))
        self.assertIn("--resume", self.calls("claude")[-1]["argv"])

    def test_a_worker_that_ignores_the_request_is_still_stopped(self):
        run_id, worker, helper = self.hanging(stubborn=True)
        self.assertEqual(self.baton("stop", run_id)[0], 0)
        self.assertTrue(gone(worker) and gone(helper))
        self.assertEqual(self.saved(run_id)["status"], "stopped")

    def test_a_worker_left_behind_by_a_dead_baton_is_stopped_too(self):
        run_id, worker, _ = self.hanging()
        os.kill(self.saved(run_id)["pid"], signal.SIGKILL)
        self.assertFalse(gone(worker))
        self.assertEqual(self.baton("stop", run_id)[0], 0)
        self.assertTrue(gone(worker))
        self.assertEqual(self.saved(run_id)["status"], "stopped")

    def test_continuing_after_a_crash_stops_the_old_worker_first(self):
        run_id, worker, _ = self.hanging()
        os.kill(self.saved(run_id)["pid"], signal.SIGKILL)
        code, out = self.baton("continue", run_id)
        self.assertEqual(code, 0, out)
        self.assertIn("its last worker was still running", out)
        self.assertTrue(gone(worker))

    def test_another_program_with_the_same_number_is_never_touched(self):
        self.scenario(claude=["ok"])
        self.baton("run", "feature: add a timer to each step")
        run_id = self.state()["id"]
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        atts = self.saved(run_id)["attempts"]
        atts[-1].update(pid=other.pid, pid_started="Mon Dec 1 00:00:00 2025", outcome=None)
        self.rewrite(run_id, status="running", pid=other.pid, pid_started="Mon Dec 1 00:00:00 2025", attempts=atts)
        self.baton("stop", run_id)
        self.assertIsNone(other.poll())
        self.rewrite(run_id, status="running", pid=other.pid, pid_started=None)  # a run from before baton noted it
        code, out = self.baton("stop", run_id)
        self.assertEqual(code, 1)
        self.assertIn("older baton", out)
        self.assertIsNone(other.poll())

    def test_what_it_says_when_there_is_nothing_to_stop(self):
        self.assertEqual(self.baton("stop"), (1, "baton: nothing is running in this project.\n"))
        self.baton("run", "feature: add a timer to each step")
        code, out = self.baton("stop", self.state()["id"])
        self.assertEqual(code, 1)
        self.assertIn("isn't running (done)", out)
        self.assertEqual(self.baton("stop", "nosuchrun")[0], 2)

    def test_a_run_in_another_project_is_not_stopped_from_here(self):
        run_id, worker, _ = self.hanging()
        self.assertEqual(self.baton("stop", run_id, cwd=self.other_project())[0], 2)
        self.assertFalse(gone(worker))

    def test_a_background_job_still_choosing_its_route_can_be_stopped(self):
        self.scenario(codex=[{"do": "sort:feature", "seconds": 30}])
        _, out = self.baton("run", "--background", "add a timer to each step")
        job = out.split("started ")[1].split()[0]
        wait_for(lambda: self.calls("codex"), what="the sorter")
        code, out = self.baton("stop", job)
        self.assertEqual(code, 0, out)
        self.assertIn("before its worker started", out)
        self.assertEqual(self.runs(), [])

    def test_stop_in_local_queue_does_not_launch_a_backup(self):
        from test_ollama_workers import LOCAL, SHOW, done, offline
        offline(self, [SHOW, done()])
        self.set_config(routes={"bulk": dict(use_for="edits", cost=1, first=LOCAL, backup="sonnet medium")},
                        default_route="bulk", sensitive_route="bulk")
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home)), \
                local_queue.Request("other", {}, lambda: None, lambda: False) as other:
            self.assertTrue(other.acquire())
            with self.baton("run", "--route", "bulk", "Edit docs/guide.md", wait=False) as worker:
                wait_for(lambda: self.runs() and local_queue.local(self.state()).get("position") == 2)
                self.assertEqual(self.baton("stop")[0], 0)
                worker.communicate(timeout=10)
        state = self.state()
        self.assertEqual((state["status"], local_queue.local(state)["reason"]), ("stopped", "stopped"))
        self.assertFalse(state["attempts"] or self.calls())


if __name__ == "__main__":
    unittest.main()
