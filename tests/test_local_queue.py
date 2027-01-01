"""The local scheduler has no server or provider dependency."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import footprint, jobs, local_queue as queue, runs, trial


class Queue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(mock.patch.dict(os.environ, BATON_HOME=temp.name, BATON_RUN_ID=""))
        self.enterContext(mock.patch.object(runs, "_next", None))
        self.wall, self.elapsed = 100, 0
        self.record = dict(task="private sentinel", routing_policy=dict(local_limit_seconds=60))

    def request(self, identity, record=None, **kwargs):
        return queue.Request(identity, self.record if record is None else record, lambda: None, lambda: False,
                             clock=lambda: self.elapsed, now=lambda: self.wall, **kwargs)

    def test_wait_and_run_spend_one_balance_even_across_a_wall_clock_jump(self):
        with self.request("first", {}) as first:
            self.assertTrue(first.acquire())

            def advance(_):
                self.elapsed += 42
                self.wall -= 7
                first.leave()

            with self.request("second", sleep=advance) as second:
                self.assertTrue(second.acquire())
                self.assertEqual(second.remaining(), 18)
                self.elapsed += 18
                self.assertEqual(second.remaining(), 0)

    def test_queue_expiration_is_durable_and_private(self):
        with self.request("first", {}) as first:
            self.assertTrue(first.acquire())
            with self.request("second", sleep=lambda _: setattr(self, "elapsed", 60)) as second:
                self.assertFalse(second.acquire())
            self.assertTrue(queue.local(self.record)["bypass"])
            self.assertNotIn("attempts", self.record)
            self.assertEqual(queue.local(self.record)["reason"], "queue_expired")
            path = runs.home() / "local" / "ollama.json"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("sentinel", path.read_text())
        with self.request("second") as restart:
            self.assertFalse(restart.acquire())
        self.assertFalse(queue.foreground())

    def test_restart_charges_queue_and_reclaims_a_reused_pid(self):
        with queue.locked("ollama") as rows:
            rows.append(dict(id="old", owner=dict(pid=os.getpid(), started="mac:old")))
        self.record["timing"] = dict(local=dict(queued=52, remaining=35, limit_seconds=60))
        with self.request("job") as request:
            self.assertTrue(request.acquire())
            self.assertEqual(request.remaining(), 12)
            with self.request("job", {}) as duplicate:
                self.assertFalse(duplicate.acquire())
                self.assertEqual(duplicate.reason, "duplicate")

    def test_shadow_yields_without_a_ticket(self):
        shadow = trial.Shadow({}, "private sentinel", runs.home() / "stop")
        self.assertFalse(shadow.cancelled())
        with self.request("foreground") as request:
            self.assertTrue(request.acquire())
            self.assertTrue(shadow.cancelled())
            with queue.locked("ollama") as rows:
                self.assertEqual([row["id"] for row in rows], ["foreground"])

    def test_competing_processes_keep_order_after_head_crashes(self):
        script = """
import sys
from baton import local_queue
with local_queue.Request(sys.argv[1], {}, lambda: None, lambda: False) as req:
    assert req.acquire()
    print('ready', flush=True)
    sys.stdin.readline()
"""
        def child(name):
            p = subprocess.Popen([sys.executable, "-c", script, name], cwd=ROOT, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
            self.addCleanup(p.communicate)
            self.addCleanup(p.kill)
            until = time.monotonic() + 5
            while time.monotonic() < until:
                with queue.locked("ollama") as rows:
                    if any(row["id"] == name for row in rows):
                        return p
                time.sleep(.02)
            self.fail("never queued")

        first, second, third = map(child, ("a", "b", "c"))
        with queue.locked("ollama") as rows:
            self.assertEqual([row["id"] for row in rows], ["a", "b", "c"])
        first.kill()
        first.wait()
        until = time.monotonic() + 5
        while time.monotonic() < until:
            with queue.locked("ollama") as rows:
                if len(rows) == 2:
                    self.assertEqual(rows[0]["id"], "b")
                    break
            time.sleep(.02)
        else:
            self.fail("the next waiter didn't reclaim the slot")
        self.assertEqual(second.communicate("\n", timeout=5)[0], "ready\n")
        self.assertEqual(third.communicate("\n", timeout=5)[0], "ready\n")
        self.assertFalse(queue.foreground())

    def test_writer_scope_survives_queue_release_and_blocks_second_continuation(self):
        one, two = [runs.Run.create(runs.home(), "edit", "bulk", "", timing={"version": 1}) for _ in range(2)]
        for run in (one, two):
            run.state["touches"] = ["docs/guide.md"]
            run.write_state()
        stale = runs.Run(one.dir)
        script = """
import sys
from baton import local_queue, runs
with local_queue.writer(runs.Run(sys.argv[1]), False):
    print('handed over')
"""
        with one.claim() as acquired, queue.writer(one, True):
            self.assertTrue(acquired)
            with stale.claim() as second:
                self.assertFalse(second)
            with self.request("one") as request:
                self.assertTrue(request.acquire())
            one.write_state()
            self.assertFalse(queue.foreground())
            p = subprocess.Popen([sys.executable, "-c", script, str(two.dir)], cwd=ROOT,
                                 stdout=subprocess.PIPE, text=True)
            self.addCleanup(p.communicate)
            self.addCleanup(p.kill)
            until = time.monotonic() + 5
            while not runs.Run(two.dir).state["timing"].get("waits") and time.monotonic() < until:
                time.sleep(.02)
            timing = runs.Run(two.dir).state["timing"]
            self.assertEqual(timing["waits"][0]["reason"], "files")
            self.assertNotIn("local", timing)
            self.assertIsNone(p.poll())
        waiting, handed = p.communicate(timeout=5)[0].splitlines()
        self.assertIn(f"waiting for run {one.id}", waiting)
        self.assertEqual(handed, "handed over")
        with stale.claim() as acquired:
            self.assertFalse(acquired)

    def runner(self, script, request):
        proc = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        return proc, dict(pid=proc.pid, local_session=request.launched(proc.pid, self.wall))

    def test_silent_runner_and_test_descendant_confirmed_gone_before_departure(self):
        script = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
print(child.pid, flush=True)
time.sleep(30)
"""
        with self.request("test") as request:
            self.assertTrue(request.acquire())
            proc, att = self.runner(script, request)
            output = queue.stream(proc, "run", request, att)
            child = int(next(output))
            self.assertTrue(jobs.terminal_start(child))
            self.elapsed = 60
            self.assertEqual(list(output), [])
            self.assertTrue(att["exit_confirmed"])
            self.assertEqual(request.reason, "runtime_expired")
            self.assertFalse(jobs.terminal_start(child))
            self.assertIsNotNone(proc.poll())

    def test_completion_wins_racing_expiry_and_final_event_drains(self):
        with self.request("done") as request:
            self.assertTrue(request.acquire())
            proc, att = self.runner("print('final')", request)
            self.assertEqual(proc.wait(timeout=5), 0)
            self.elapsed = 60
            self.assertEqual(list(queue.stream(proc, "run", request, att)), ["final\n"])
            self.assertTrue(att["exit_confirmed"])
            self.assertIsNone(request.reason)

    def test_reused_leader_or_incomplete_process_table_cannot_confirm_exit(self):
        att = dict(pid=os.getpid(), local_session="mac:reused")
        with mock.patch.object(jobs, "signal_process") as send:
            self.assertFalse(jobs.stop_worker(att))
            self.assertFalse(jobs.local_gone(att))
            with mock.patch.object(jobs, "processes", side_effect=OSError):
                self.assertFalse(jobs.local_gone(att))
            send.assert_not_called()

    def test_restoring_known_bytes_allows_handoff_without_erasing_the_gap(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        target = project / "guide.md"
        target.write_text("Original")
        run = runs.Run.create(project, "edit", "bulk", "")
        footprint.begin(run)
        att = dict(local_session="session", exit_confirmed=True, files=[target.name], actions=[])
        run.state["attempts"].append(att)
        target.write_text("Completed edit")
        footprint.saw(run, att, [target.name])
        footprint.end(run)
        target.write_text("Another change")
        footprint.resumed(run)
        self.assertIn("uncertain", footprint.transfer_problem(run, att))
        target.write_text("Completed edit")
        self.assertIsNone(footprint.transfer_problem(run, att))
        self.assertIn(target.name, footprint.usable(run).between[0]["files"])

    def test_unacknowledged_edit_is_retained_without_claiming_ownership(self):
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        target = project / "guide.md"
        target.write_text("Original")
        run = runs.Run.create(project, "edit", "bulk", "")
        footprint.begin(run)
        att = dict(local_session="session", exit_confirmed=True, files=[], actions=[])
        run.state["attempts"].append(att)
        footprint.began(run, att, [target.name])
        target.write_text("Unconfirmed change")
        footprint.cut_off(run, att)
        self.assertEqual(att["cut_off_edits"], [target.name])
        self.assertTrue(att["after"][target.name]["mixed"])
        self.assertIn("uncertain", footprint.transfer_problem(run, att))
        run.reviewed_files = att.pop("pending_files")
        self.assertIsNone(footprint.transfer_problem(run, att))
        self.assertTrue(att["after"][target.name]["mixed"])
        self.assertEqual(target.read_text(), "Unconfirmed change")
        target.write_text("Changed again")
        self.assertIn("uncertain", footprint.transfer_problem(run, att))
        self.assertFalse(footprint.safe_local_path(run, "../unsafe/"))
        (project / "link").symlink_to(project)
        self.assertFalse(footprint.safe_local_path(run, "link/"))
