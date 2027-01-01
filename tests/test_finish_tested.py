"""Manual completion through the page action, with temporary projects and fake workers."""
from unittest import mock

from baton import app, chats, dots, jobs, posttests, runs, watch
from test_onward import Pretend, job, parts


class FinishTested(Pretend):
    def setUp(self):
        super().setUp()
        self.page = app.App.__new__(app.App)
        self.page.settings = {"project": str(self.project.resolve()), "seen": dots.saved(None)}
        self.page.chats, self.page.watch = self.chats, self.watch
        for patch in (mock.patch.object(runs, "started_at", return_value="fake worker start"),
                      mock.patch.object(jobs, "_table", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def plan(self):
        self.says(parts("first", "second") + job("first") + job("second", after=["first"]))
        self.begins("first")
        run = self.watch.run(self.job_of("first"), self.page.project)
        run.state["pid_started"] = runs.started_at(run.state["pid"])
        run.state["tasks"] = {"list": [{"text": f"Task {n}", "is": "done"} for n in range(5)]}
        run.state["attempts"] = [dict(n=1, plan="first", started=run.state["started"], tool="codex", model="test", effort="low",
                                      now="Running the final command", files=[], messages=[], tests=[], actions=[], blocked=[],
                                      tokens={"input": 0, "output": 0, "cached": 0})]
        run.write_state()
        return run

    def offer(self, run):
        return self.page.job({"id": run.id})["card"]["finish_test"]

    def finish(self, offer, **overrides):
        body = dict(project=self.page.project, job=offer["job"], part=offer["part"],
                    revision=offer["revision"], confirmed=True)
        return self.page.act("api/job/finish-tested", body | overrides)

    def fake_stop(self, run):
        run.state.update(status="stopped", message="Stopped by you.")
        run.state["attempts"][-1].update(outcome="interrupted", detail="stopped by you")
        run.write_state()
        return True, "Stopped by you."

    def test_working_part_settles_before_the_scheduler_sees_stop(self):
        run = self.plan()
        run.state["attempts"][-1]["tests"] = [dict(command="python3 -m unittest", failed=True, before_edits=False,
                                                   found={"failed": 1, "names": ["test_example"]})]
        run.write_state()
        changed = self.project / "edit.txt"
        changed.write_text("Keep the worker's edit")
        offer = self.offer(run)
        shown = self.page.chat({"id": self.chat["id"]})
        self.assertEqual(shown["parts"]["parts"][0]["finish_test"], offer)
        self.assertEqual(shown["cards"][run.id]["finish_test"], offer)
        self.assertEqual(offer["doing"], "Running the final command")
        self.assertGreater(offer["last"], 0)
        self.assertEqual(self.started(), ["first"])
        with mock.patch.object(jobs, "stop", side_effect=self.fake_stop) as stop:
            self.finish(offer)
            self.assertEqual(stop.call_args.args[0].id, run.id)
        self.assertEqual(self.step("first")["state"], "done")
        self.restart()
        self.page.chats, self.page.watch = self.chats, self.watch
        self.assertEqual(self.started(), ["first", "second"])
        self.assertFalse(any(item.get("skipped") for m in self.chat["messages"] for item in m.get("failed", [])))
        self.assertEqual(changed.read_text(), "Keep the worker's edit")
        saved = runs.Run(run.dir)
        self.assertEqual(saved.state["status"], "stopped")
        self.assertEqual(saved.state["attempts"][-1]["outcome"], "interrupted")
        c = self.watch.card(saved)
        self.assertEqual(c["test_history"][0]["source"], "user")
        self.assertEqual(c["test_history"][0]["outcome"], "passed")
        self.assertEqual(c["tests"]["state"], "failed")
        self.assertIsNone(c["test_history"][0]["exit"])
        self.assertIsNone(self.page.job({"id": run.id})["card"]["finish_test"])

    def test_unconfirmed_stop_leaves_part_and_dependencies_waiting(self):
        run = self.plan()
        with mock.patch.object(jobs, "stop", return_value=(False, "The worker is still running.")):
            with self.assertRaisesRegex(chats.No, "worker is still running"):
                self.finish(self.offer(run))
        self.tick()
        self.assertEqual(self.started(), ["first"])
        self.assertEqual(self.step("first")["state"], "going")
        self.assertIsNone(self.chat["parts"]["parts"][0]["set"])
        self.assertFalse((run.dir / "test-results").exists())

    def test_confirmation_and_current_job_are_required(self):
        run = self.plan()
        offer = self.offer(run)
        with mock.patch.object(jobs, "stop_fully") as stop:
            for change in ({"confirmed": False}, {"part": "1/p2"}, {"revision": []}, {"project": "/other"}):
                with self.subTest(change=change), self.assertRaises(chats.No):
                    self.finish(offer, **change)
            stop.assert_not_called()

    def test_already_stopped_job_without_a_part_keeps_its_exact_state(self):
        run = runs.Run.create(self.project.resolve(), "Work outside a chat", "feature", "explicit")
        run.state.update(status="stopped", pid=None, message="Stopped earlier")
        run.write_state()
        before = (run.dir / "state.json").read_bytes()
        offer = self.offer(run)
        self.assertIsNone(offer["part"])
        self.assertFalse(offer["tick"])
        with mock.patch.object(jobs, "stop") as stop:
            self.finish(offer)
            stop.assert_not_called()
        self.assertEqual((run.dir / "state.json").read_bytes(), before)
        with self.assertRaises(chats.No):
            self.finish(offer)
        self.assertEqual(len(posttests.history(run, posttests.mark(run))), 1)

    def test_local_descendants_must_be_confirmed_gone_even_after_stop(self):
        run = self.plan()
        run.state["attempts"][-1]["local_session"] = "fake-session"
        run.write_state()
        with mock.patch.object(jobs, "stop", side_effect=self.fake_stop), mock.patch.object(jobs, "local_gone", return_value=False):
            with self.assertRaisesRegex(chats.No, "subprocess may still be running"):
                self.finish(self.offer(run))
        self.assertIsNone(self.chat["parts"]["parts"][0]["set"])
        self.assertFalse((run.dir / "test-results").exists())
        self.restart()
        self.assertEqual(self.started(), ["first"])
        self.assertFalse(self.step("second").get("left"))
        self.page.chats, self.page.watch = self.chats, self.watch
        with mock.patch.object(jobs, "local_gone", return_value=True):
            self.finish(self.offer(run))
        self.tick()
        self.assertEqual(self.started(), ["first", "second"])

    def test_finished_interruption_keeps_its_outcome_and_clears_attention(self):
        run = runs.Run.create(self.project.resolve(), "Interrupted work", "feature", "explicit")
        run.state.update(status="interrupted", pid=None)
        run.write_state()
        self.assertTrue(watch.needs_you(run, "interrupted"))
        self.finish(self.offer(run))
        self.assertEqual(runs.Run(run.dir).state["status"], "interrupted")
        self.assertFalse(watch.needs_you(run, "interrupted"))
        self.assertEqual(self.page.job({"id": run.id})["dot"]["kind"], "off")
