"""Offline Qwen correction, with the real native loop, isolated worker and fake providers."""
import json
import os
import signal
import socket
import subprocess
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from fakes import ollama as transport
from helpers import BatonTest, LOCAL
from test_ollama_workers import MODEL, SHOW, calls, done
from test_ollama_protocol import end, frame, read, stream
from test_trial import SETTINGS, START
import test_trial_workers as fixture

from baton import config, engine, jobs, local_queue, ollama, pilot, qwen_failures, qwen_repair, router, runs, shortcuts, tools, trial, workers

PATH = "docs/intro.md"
EDIT = dict(path=PATH, old="original literal", new="updated literal")
CALL = calls(("edit_file", EDIT))
FINISH = done("RESULT: finished")


class Project(BatonTest):
    patch = fixture.TrialWorkers.patch

    def setUp(self):
        super().setUp()
        self.project = self.project.resolve()
        self.file = self.project / PATH
        self.file.parent.mkdir()
        self.file.write_bytes(b"An original literal.\r\n")
        self.file.chmod(0o640)
        self.set_config(qwen_trial=dict(SETTINGS, quick_repair=True, bulk_paths=["docs/"]))
        self.patch(mock.patch.dict("os.environ", self.env(), clear=True))
        self.clock = self.patch(mock.patch.object(trial, "now", return_value=START))
        self.cfg = config.load(self.project)
        self.exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[PATH],
                                                                    old=EDIT["old"], new=EDIT["new"]))
        self.plan = config.plan(LOCAL, self.cfg)
        self.scope = dict(task_type="bulk", targets=[PATH])
        self.choice = router.choose(shortcuts.task(self.exact), self.cfg, "bulk")
        self.choice.update(exact_replacement=self.exact, touches=[PATH], sorter_sensitive=False,
                           routing_policy=dict(mode="auto", local_limit_seconds=60))


class Policy(Project):
    def test_strict_switch(self):
        for value in (1, 0, "true", "false", [], {}, None):
            self.set_config(qwen_trial=dict(SETTINGS, quick_repair=value))
            with self.assertRaisesRegex(config.ConfigError, "quick_repair"):
                config.load(self.project)

    def test_first_plain_full_grade_only(self):
        event = trial.begin(self.cfg, "worker", "bulk", "id", attempt=1)
        request = SimpleNamespace(deadline=62, clock=lambda: 2, cancelled=lambda: False)
        state = dict(self.choice, attempts=[], project=str(self.project))
        run = SimpleNamespace(id="id", state=state)

        def decide():
            return qwen_repair.decide(run, self.cfg, "trial", self.plan, event, self.scope, request)

        for key, value in (("attempts", [{}]), ("repairs", "id"), ("repair", "linked"), ("pictures", ["x"]),
                           ("answers", [{"answer": "again"}]), ("plan_text", "plan"), ("part_of_plan", "id"),
                           ("plan_only", True), ("sensitive", True), ("sorter_sensitive", True), ("task", "free"),
                           ("routing_policy", {}), ("touches", ["unapproved"]), ("route", "feature")):
            with self.subTest(key=key), mock.patch.dict(state, {key: value}):
                self.assertIsNone(decide())
        for change in (dict(attempt=2), dict(source_id="other"), dict(task_type="docs"), dict(model="other"),
                       dict(pilot={}), dict(reviewer=dict(status="unsampled")), dict(outcome="done")):
            with mock.patch.dict(event, change):
                self.assertIsNone(decide())
        for changes in (dict(sampled_review=True), dict(bulk_paths=[])):
            with mock.patch.dict(self.cfg["qwen_trial"], changes):
                self.assertIsNone(decide())
        for key, value in (("deadline", None), ("deadline", float("inf")), ("cancelled", lambda: True)):
            with mock.patch.object(request, key, value):
                self.assertIsNone(decide())
        self.clock.return_value = START + timedelta(days=30)
        self.assertIsNone(decide())
        self.clock.return_value = START
        self.assertEqual(decide().deadline, 62)
        self.assertIsNone(decide())
        self.cfg["qwen_trial"]["quick_repair"] = False
        self.assertEqual(qwen_repair.allocation(json.loads(json.dumps(event))), "repair")
        self.cfg["qwen_trial"]["sampled_review"] = True
        self.assertFalse(pilot.decide(run, self.cfg, dict(trial=event), ""))

    def test_wait_debits_original_deadline_and_parent_cannot_restart_clock(self):
        now = 0
        with local_queue.Request("first", {}, lambda: None, lambda: False) as first:
            self.assertTrue(first.acquire())

            def wait(_):
                nonlocal now
                now = 53
                first.leave()

            with local_queue.Request("second", self.choice, lambda: None, lambda: False,
                                     clock=lambda: now, sleep=wait) as req:
                self.assertTrue(req.acquire())
                policy = qwen_repair.Policy(True, req.deadline, 100)
                repair = qwen_repair.Exchange(policy, lambda: True, lambda: False, clock=req.clock)
                event = dict(quick_repair=dict(version=1, **policy.rules()))
                messages = []
                self.assertTrue(repair.consider("RESULT: finished", True, messages.append))
                now = 57  # pipe and event processing consume part of the same allowance
                for m in messages:
                    qwen_repair.receive(event, m, req)
                self.assertEqual((req.deadline, req.correction_deadline, req.remaining()), (60, 60, 3))
                with self.assertRaises(ValueError):
                    qwen_repair.receive(event, messages[-1], req)
                now = 60
                with self.assertRaises(TimeoutError):
                    repair.guard()


class Native(Project):
    def invoke(self, *responses, deadline=60, trial_end=100, on_event=None):
        policy = qwen_repair.Policy(True, deadline, trial_end)
        cmd = tools.worker_command(self.plan, self.project, self.fake, self.cfg, worker_scope=self.scope,
                                   exact=self.exact, repair=policy)
        self.now, self.events = 0, []
        schemas, dispatch = ollama.reader_tools(self.project, self.home, False, cmd[-2:])
        dispatch.repair.clock = lambda: self.now
        trace = self.fake / "http"
        trace.write_text("")

        def send(m):
            self.events.append(m)
            if on_event:
                on_event(m)

        with mock.patch.object(socket, "create_connection", transport.Socket), \
                mock.patch.object(transport, "trace", trace), \
                mock.patch.object(transport, "replies", iter([SHOW, *responses]), create=True):
            try:
                ollama.run(ollama.Settings.parse(cmd[3]), MODEL, "request", schemas=schemas, dispatch=dispatch,
                           repair=dispatch.repair, send=send)
            finally:
                self.sent = [json.loads(line)[1] for line in trace.read_text().splitlines()][1:]
                self.stages = [m["stage"] for m in self.events if m["type"] == "ollama.repair"]

    def test_same_conversation_and_one_terminal_response(self):
        self.invoke(calls(("read_file", dict(path=PATH))), FINISH, CALL, FINISH)
        first, second, correction, final = self.sent
        self.assertEqual(correction["messages"][:-2], second["messages"])
        self.assertEqual(correction["messages"][-2:], [dict(role="assistant", content="RESULT: finished"),
                                                      dict(role="user", content=qwen_repair.INSTRUCTION)])
        self.assertEqual([t["function"]["name"] for t in correction["tools"]], ["edit_file"])
        self.assertNotIn("tools", final)
        self.assertEqual(first["options"], final["options"])
        self.assertEqual(self.stages, ["initial", "started"])
        self.assertEqual(sum(m["type"] == "turn.completed" for m in self.events), 1)
        self.assertEqual(self.events[-1]["usage"]["output_tokens"], 36)

    def test_expiry_and_context_or_round_exhaustion(self):
        for deadline, trial_end in ((4.999, 100), (60, 0), (60, 4)):
            self.invoke(FINISH, deadline=deadline, trial_end=trial_end)
            self.assertNotIn("started", self.stages)
        with mock.patch.object(ollama, "MAX_ROUNDS", 1):
            self.invoke(FINISH)
            self.assertEqual(self.stages, ["initial"])
        settings = ollama.Settings(**config.local_settings(self.cfg, MODEL))
        self.invoke(stream(frame("RESULT: finished"), end(prompt_eval_count=ollama.room(settings, 0), eval_count=0)))
        self.assertNotIn("started", self.stages)
        self.invoke(FINISH, CALL, FINISH, deadline=5)
        self.assertEqual(self.stages, ["initial", "started"])
        self.assertEqual(next(m["deadline"] for m in self.events if m.get("stage") == "started"), 5)

    def test_none_of_these_answers_can_trigger_an_edit(self):
        for text in ("done", "RESULT: finished?", "RESULT: finished\nRESULT: not finished",
                     "RESULT: finished\nSUMMARY: I cannot help", "I refuse.\nRESULT: finished",
                     "RESULT: finished\nSUMMARY: The introduction has the new wording.",
                     "RESULT: finished\nSUMMARY: No change was made.", "RESULT: finished\nSUMMARY: Couldn't get it updated.",
                     "RESULT: finished\nSUMMARY: The wording can be updated.", "RESULT: finished\nSUMMARY: It was already updated.",
                     "RESULT: finished\nSUMMARY: Updated part of it, but the edit was refused.",
                     "RESULT: finished\nSUMMARY: Updated the wording.\nI left one line.",
                     "RESULT: finished\nCHECKS: fail", "RESULT: finished\nCHECKS: pass",
                     "RESULT: finished\nMISSING: credentials", "NEEDS_DECISION: allow?"):
            with self.subTest(text=text):
                self.invoke(done(text))
                self.assertFalse(self.stages)
        self.invoke(stream(frame("RESULT: finished", refusal="no"), end()))
        self.assertFalse(self.stages)
        with self.assertRaises(ollama.Error):
            self.invoke(stream(frame("RESULT: finished")))
        self.assertFalse(self.stages)

    def test_the_requested_one_sentence_summary_qualifies(self):
        for summary in ("Updated the wording in the introduction.", "Replaced \"do not\" with 'never' in docs/no.md.",
                        "The introduction now has the new wording.", "Done."):
            with self.subTest(summary=summary):
                self.set_original()
                self.invoke(done(f"RESULT: finished\nSUMMARY: {summary}\nCHECKS: none"), CALL,
                            done("RESULT: finished\nSUMMARY: Replaced the text. Nothing else was changed.\nCHECKS: none"))
                self.assertEqual(self.stages, ["initial", "started"])
                self.assertEqual(self.file.read_text(), "An updated literal.")

    def test_a_refused_correction_runs_nothing_and_counts_its_usage(self):
        for refused in (frame("No.", refusal="no"), frame(tool_calls=[read(EDIT, name="edit_file")], refusal="no")):
            with self.assertRaisesRegex(ollama.Error, "refused"):
                self.invoke(FINISH, stream(refused, end(prompt_eval_count=50, prompt_eval_cached_count=20, eval_count=7)), CALL, FINISH)
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.file.read_text(), "An original literal.\n")
            first, second = [m["usage"] for m in self.events if m["type"] == "ollama.usage"]
            self.assertEqual({k: second[k] - first[k] for k in first},
                             dict(input_tokens=50, cached_input_tokens=20, output_tokens=7))

    def test_prior_failed_read_refused_or_successful_edit_never_retried(self):
        for step in (calls(("read_file", dict(path="other.md"))),
                     calls(("save_progress", dict(file="tasks.md", content="- [✗] Failed"))),
                     calls(("edit_file", dict(EDIT, path="other.md"))),
                     calls(("edit_file", dict(EDIT, old="wrong"))), CALL):
            self.invoke(step, FINISH)
            self.assertFalse(self.stages)
            self.assertEqual(len(self.sent), 2)

    def test_unchanged_bytes_with_new_fingerprint_or_changed_input(self):
        self.file.chmod(0o600)
        self.invoke(FINISH)
        self.assertFalse(self.stages)
        self.file.chmod(0o640)
        self.file.write_text("A different original literal.")
        self.invoke(FINISH)
        self.assertFalse(self.stages)

    def test_new_change_after_offer_blocks_publication(self):
        def change(m):
            if m.get("stage") == "started":
                self.file.write_text("Someone else's original literal.")

        with self.assertRaises(ollama.Error):
            self.invoke(FINISH, CALL, FINISH, on_event=change)
        self.assertEqual(self.file.read_text(), "Someone else's original literal.")
        self.assertEqual(len(self.sent), 2)

    def test_no_other_tool_batch_or_wrong_arguments(self):
        for wrong in (calls(("read_file", dict(path=PATH))), calls(("edit_file", EDIT), ("edit_file", EDIT)),
                      calls(("edit_file", dict(EDIT, path="other.md"))), calls(("edit_file", dict(EDIT, new="wrong"))),
                      calls(("save_progress", dict(file="note.md", content="wrong"))),
                      calls(("edit_file", dict(EDIT, extra="bad"))), FINISH):
            with self.assertRaises(ollama.Error):
                self.invoke(FINISH, wrong, CALL, FINISH)
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.file.read_text(), "An original literal.\n")
        with self.assertRaises(ollama.Error):
            self.invoke(FINISH, CALL, CALL, FINISH)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(sum(m["type"] == "item.started" for m in self.events), 1)

    def test_invalid_calls_and_empty_answers_never_lead_to_or_extend_a_correction(self):
        for invalid in (done(" "), calls(("edit_file", dict(EDIT, old=42))),
                        calls(("read_file", dict(path=PATH, start="1")))):
            with self.subTest(prefix=0, invalid=invalid):
                # Every Qwen request may resubmit these, but the attempt then no longer qualifies.
                self.set_original()
                self.invoke(invalid, FINISH, CALL, FINISH)
                self.assertFalse(self.stages)
                self.assertEqual(len(self.sent), 2)
                self.assertNotIn(qwen_repair.INSTRUCTION, json.dumps(self.sent))
                self.assertIn(EDIT["old"], self.file.read_text())
            for prefix in ([FINISH], [FINISH, CALL]):
                with self.subTest(prefix=len(prefix), invalid=invalid):
                    self.set_original()
                    with self.assertRaises(ollama.Error):
                        self.invoke(*prefix, invalid, FINISH, CALL, FINISH)
                    self.assertEqual(len(self.sent), len(prefix) + 1)
                    self.assertIn(EDIT["new"] if len(prefix) == 2 else EDIT["old"], self.file.read_text())

    def test_cancellation_timeout_or_crash_at_each_boundary(self):
        for stage in ("initial", "started", "item.started", "item.completed"):
            for reason in ("stop", "timeout", "crash"):
                with self.subTest(stage=stage, reason=reason):
                    self.set_original()

                    def interrupt(m):
                        if m.get("stage", m["type"]) == stage:
                            if reason == "crash":
                                raise BrokenPipeError
                            if reason == "stop":
                                (self.fake / "stop").touch()
                            else:
                                self.now = 20

                    with self.assertRaises(OSError):
                        self.invoke(FINISH, CALL, FINISH, on_event=interrupt)
                    self.assertFalse(any(m["type"] == "turn.completed" for m in self.events))
                    expected = EDIT["new"] if stage == "item.completed" else EDIT["old"]
                    self.assertIn(expected, self.file.read_text())

    def set_original(self):
        (self.fake / "stop").unlink(missing_ok=True)
        self.file.write_text("An original literal.")
        self.exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[PATH],
                                                                    old=EDIT["old"], new=EDIT["new"]))


class Jobs(Project):
    worker_command = fixture.TrialWorkers.worker_command
    score = fixture.TrialWorkers.score

    def setUp(self):
        super().setUp()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.patch(mock.patch("os.getcwd", return_value=str(self.project)))
        self.patch(mock.patch.object(runs, "started_at", return_value="test process"))
        self.patch(mock.patch.object(trial, "start_shadow"))
        self.local, self.launches = [], 0
        self.patch(mock.patch.object(tools, "worker_command", side_effect=self.worker_command(tools.worker_command)))

    def job(self, *responses, score=None):
        # A hosted exact replacement uses the fake provider's read-only chat mode.
        self.scenario(review=[score or self.score()], chat=["ok"])
        self.local.append([SHOW, FINISH, *responses])
        return engine.start(self.cfg, self.project, self.choice)

    def test_verified_once_and_one_event_without_literals(self):
        with mock.patch.object(local_queue, "writer", wraps=local_queue.writer) as writer, \
                mock.patch.object(local_queue, "supervise", wraps=local_queue.supervise) as queue, \
                mock.patch.object(workers, "attempt", wraps=workers.attempt) as attempt:
            self.assertEqual(self.job(CALL, FINISH), 0)
        self.assertEqual((writer.call_count, queue.call_count, attempt.call_count, self.launches), (1, 1, 1, 1))
        state = self.state()
        [att] = state["attempts"]
        event = att["trial"]
        saved = event["quick_repair"]
        self.assertEqual((saved["initial_failure"], saved["allocation"], saved["outcome"]),
                         ("missing_exact_edit", "repair", "verified"))
        self.assertEqual(saved["correction_deadline"], saved["started"] + 20)
        self.assertLessEqual(saved["correction_deadline"], saved["deadline"])
        self.assertEqual(att["messages"], ["RESULT: finished"])
        self.assertEqual(att["tokens"], dict(input=230, cached=60, output=28))
        self.assertTrue(att["exit_confirmed"] and att["counted"])
        self.assertEqual(att["verification"]["outcome"], "passed")
        self.assertEqual(self.file.read_bytes(), b"An updated literal.\r\n")
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o640)
        self.assertEqual([c["tool"] for c in self.calls()], ["review"])
        self.assertEqual(event["judgment"]["total"], 9)
        self.assertNotIn("pilot", event)
        [row] = qwen_failures.observe([state, state], [])
        self.assertEqual((row["check"], row["repair_outcome"], row["final_result"]),
                         ("missing_exact_edit", "verified", "finished"))
        log = (self.runs()[-1] / "events.jsonl").read_text()
        stages = [json.loads(json.loads(line)["event"]).get("stage") for line in log.splitlines()]
        self.assertEqual(list(filter(None, stages)), ["initial", "started", "result"])
        for literal in (EDIT["old"], EDIT["new"]):
            self.assertNotIn(literal, log + json.dumps([row, saved]))

    def test_default_control_immediately_hands_off(self):
        del self.cfg["qwen_trial"]["quick_repair"]
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        saved = local["trial"]["quick_repair"]
        self.assertEqual(saved["allocation"], "control")
        self.assertNotIn("started", saved)
        self.assertEqual((len(local["responses"]), hosted["tool"]), (1, "codex"))
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])
        self.assertEqual(self.file.read_text(), "An updated literal.\n")

    def test_failure_keeps_acknowledged_edit_for_takeover(self):
        self.assertEqual(self.job(CALL, "disconnect"), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["quick_repair"]["outcome"], "failed")
        self.assertEqual(local["files"], [PATH])
        self.assertEqual(hosted["files"], [])
        self.assertEqual(self.file.read_text(), "An updated literal.\n")
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])

    def test_no_second_correction_or_grade(self):
        self.assertEqual(self.job(FINISH, CALL, FINISH), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((len(local["responses"]), self.launches), (2, 1))
        self.assertEqual(local["trial"]["quick_repair"]["outcome"], "failed")
        self.assertEqual(hosted["files"], [PATH])
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])

    def test_verified_result_still_requires_passing_grade(self):
        self.assertEqual(self.job(CALL, FINISH, score=self.score(usable_as_is=False)), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["quick_repair"]["outcome"], "verified")
        self.assertEqual((local["outcome"], hosted["tool"]), ("not_finished", "codex"))
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])

    def test_required_review_and_grade_still_combined(self):
        self.cfg["review"].update(on=True, on_for=["bulk"])
        self.assertEqual(self.job(CALL, FINISH, score=self.score(findings=[])), 0)
        state = self.state()
        [att] = state["attempts"]
        [review] = state["reviews"]
        self.assertEqual(review["trial_event_id"], att["trial"]["event_id"])
        self.assertEqual(att["trial"]["judgment"]["total"], 9)
        self.assertEqual(len(self.calls("review")), 1)

    def test_parent_stops_silent_correction_on_shorter_deadline(self):
        original = local_queue.stream

        def silent(proc, prompt, request, att):
            for line in original(proc, prompt, request, att):
                yield line
                if json.loads(line).get("stage") == "started":
                    self.assertLess(request.correction_deadline, request.deadline)
                    request.clock = lambda: request.correction_deadline

        with mock.patch.object(local_queue, "stream", silent):
            self.assertEqual(self.job("hang"), 0)
        local, hosted = self.state()["attempts"]
        self.assertTrue(local["exit_confirmed"])
        self.assertEqual(local["trial"]["quick_repair"]["outcome"], "timed_out")
        self.assertEqual(local["tokens"], dict(input=70, cached=30, output=10))
        self.assertEqual(hosted["files"], [PATH])
        self.assertEqual(len(self.calls("review")), 1)

    def test_stop_after_publication_does_not_launch_successor_or_replay(self):
        original = local_queue.stream

        def stop(proc, prompt, request, att):
            for line in original(proc, prompt, request, att):
                yield line
                if att["files"]:
                    (self.runs()[-1] / "stop").touch()

        with mock.patch.object(local_queue, "stream", stop):
            self.assertEqual(self.job(CALL, "hang"), 1)
        [att] = self.state()["attempts"]
        self.assertTrue(att["exit_confirmed"])
        self.assertEqual(att["trial"]["quick_repair"]["outcome"], "interrupted")
        self.assertFalse(self.calls())
        self.assertEqual(self.file.read_text(), "An updated literal.\n")
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1])), 0)
        self.assertEqual(self.launches, 1)
        self.assertEqual(self.state()["attempts"][1]["files"], [])

    def at(self, stage, act):
        """Run act once the supervisor has saved this stage's event."""
        original = local_queue.stream

        def stream(proc, prompt, request, att):
            for line in original(proc, prompt, request, att):
                yield line
                message = json.loads(line)
                if message.get("stage", message["type"]) == stage:
                    act()

        return mock.patch.object(local_queue, "stream", stream)

    def writers(self):
        return [row for file in (self.home / "local").glob("writers-*.json") for row in json.loads(file.read_text())]

    def test_stop_before_the_edit_is_interrupted_without_a_grade_or_successor(self):
        for stage in ("initial", "started"):
            with self.subTest(stage=stage):
                with self.at(stage, lambda: (self.runs()[-1] / "stop").touch()):
                    self.assertEqual(self.job("hang"), 1)
                [att] = self.state()["attempts"]
                self.assertTrue(att["exit_confirmed"])
                self.assertEqual(att["trial"]["quick_repair"]["outcome"], "interrupted")
                self.assertFalse(self.calls())
                self.assertFalse(self.writers())
                self.assertEqual(self.file.read_bytes(), b"An original literal.\r\n")

    def test_stop_seen_first_by_the_runner_is_not_a_failed_correction(self):
        run = SimpleNamespace(dir=self.fake, log_event=mock.Mock())
        for stopped, outcome in ((False, "failed"), (True, "interrupted")):
            if stopped:
                (self.fake / "stop").touch()
            saved = dict(initial_failure="missing_exact_edit", eligible=True, allocation="repair", started=1)
            qwen_repair.finish(run, dict(n=1, outcome="error", exit_confirmed=True, trial=dict(quick_repair=saved)))
            self.assertEqual(saved["outcome"], outcome)

    def crash(self, stage, *responses):
        """Kill the Baton that supervises the job, so nothing of its own cleans up. Its saved attempt."""
        def die(*_):
            os.kill(os.getpid(), signal.SIGKILL)

        baton = os.fork()  # with this test's fakes
        if not baton:
            try:
                with self.at(stage, die) if stage != "grade" else mock.patch.object(engine, "trial_result", die):
                    self.job(*responses)
            finally:
                os._exit(1)
        until = time.monotonic() + 30
        while (ended := os.waitpid(baton, os.WNOHANG)) == (0, 0):
            if time.monotonic() > until:
                os.kill(baton, signal.SIGKILL)
            time.sleep(.02)
        self.assertEqual(ended[1], signal.SIGKILL)
        self.assertLess(time.monotonic(), until)
        [att] = self.state()["attempts"]
        self.addCleanup(jobs.stop_worker, dict(att))
        saved = att["trial"]["quick_repair"]
        self.assertEqual((saved["initial_failure"], saved["allocation"]), ("missing_exact_edit", "repair"))
        self.assertEqual("started" in saved, stage != "initial")
        self.assertEqual(saved.get("outcome"), "verified" if stage == "grade" else None)
        self.assertEqual(self.state()["status"], "running")
        return att

    def slot_is_free(self):
        with local_queue.locked("ollama") as rows:
            return not any(map(local_queue.live, rows))

    def resume(self, **how):
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1]), **how), 0)
        self.assertEqual(self.launches, 0)  # only the Baton that was killed started Qwen: nothing is replayed
        self.assertTrue(self.slot_is_free())
        self.assertFalse(self.writers())
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(self.file.read_bytes(), b"An updated literal.\r\n")
        return self.state()["attempts"]

    def test_killed_when_the_omission_is_found(self):
        self.crash("initial", "hang")
        local, hosted = self.resume()
        self.assertEqual(local["trial"]["quick_repair"]["outcome"], "interrupted")
        self.assertEqual(hosted["files"], [PATH])

    def test_killed_during_the_correction_leaves_slot_and_files_with_the_live_runner(self):
        for stage, responses, left in (("started", ["hang"], [PATH]), ("item.completed", [CALL, "hang"], [])):
            with self.subTest(stage=stage):
                self.set_original()
                att = self.crash(stage, *responses)
                self.assertFalse(jobs.local_gone(att))
                self.assertFalse(self.slot_is_free())
                with local_queue.Request("other", {}, lambda: None, lambda: bool(waited), sleep=lambda _: waited.append(1)) as other:
                    waited = []
                    self.assertFalse(other.acquire())
                [row] = self.writers()
                self.assertTrue(local_queue.occupied(row))
                during = []
                launch = tools.launch

                def hosted_only_after_exit(*args, **kwargs):
                    during.append(jobs.local_gone(att))
                    return launch(*args, **kwargs)

                with mock.patch.object(tools, "launch", side_effect=hosted_only_after_exit):
                    local, hosted = self.resume()
                self.assertTrue(during and all(during))
                self.assertEqual(local["trial"]["quick_repair"]["outcome"], "interrupted")
                self.assertEqual(hosted["files"], left)
                (self.fake / "calls.jsonl").unlink()

    def test_killed_before_the_grade_still_gets_just_that_grade(self):
        self.crash("grade", CALL, FINISH)
        [att] = self.resume()
        self.assertEqual((att["outcome"], att["trial"]["outcome"], att["trial"]["judgment"]["total"]), ("done", "done", 9))
        self.assertEqual(self.state()["status"], "done")
        self.assertEqual([c["tool"] for c in self.calls()], ["review"])

    def test_killed_before_a_failing_grade_hands_over(self):
        self.score = lambda **_: fixture.TrialWorkers.score(self, usable_as_is=False)
        self.crash("grade", CALL, FINISH)
        local, hosted = self.resume()
        self.assertEqual((local["outcome"], hosted["tool"]), ("not_finished", "codex"))

    def test_killed_before_the_grade_and_changed_by_someone_else_pauses(self):
        self.crash("grade", CALL, FINISH)
        self.file.write_text("Someone else's text.")
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1])), 1)
        self.assertTrue(self.state()["handoff_blocked"])
        self.assertEqual(self.file.read_text(), "Someone else's text.")
        self.assertFalse(self.calls("chat"))

    def test_killed_before_the_grade_and_told_something_new_is_not_called_done(self):
        self.crash("grade", CALL, FINISH)
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1]), answer="Also check the tone."), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["outcome"], hosted["tool"], self.launches), ("interrupted", "codex", 0))
        self.assertFalse(self.calls("review"))

    def set_original(self):
        self.file.write_bytes(b"An original literal.\r\n")
        self.choice["exact_replacement"] = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[PATH],
                                                                                          old=EDIT["old"], new=EDIT["new"]))

    def test_lost_edit_acknowledgment_preserves_bytes_and_pauses(self):
        original = local_queue.stream

        def lost(proc, prompt, request, att):
            for line in original(proc, prompt, request, att):
                message = json.loads(line)
                if message.get("type") != "item.completed":
                    yield line

        with mock.patch.object(local_queue, "stream", lost):
            self.assertEqual(self.job(CALL, "disconnect"), 1)
        state = self.state()
        [att] = state["attempts"]
        self.assertTrue(state["handoff_blocked"])
        self.assertEqual(att["cut_off_edits"], [PATH])
        self.assertEqual(self.file.read_text(), "An updated literal.\n")
        self.assertFalse(self.calls("chat"))
        self.assertEqual(self.launches, 1)

    def test_unconfirmed_exit_retains_writer_and_blocks_handoff(self):
        with mock.patch.object(jobs, "processes", side_effect=OSError):
            self.assertEqual(self.job(CALL, FINISH), 1)
        state = self.state()
        self.assertTrue(state["handoff_blocked"])
        [att] = state["attempts"]
        self.assertFalse(att.get("exit_confirmed"))
        self.assertFalse(self.calls())
        [writers] = (self.home / "local").glob("writers-*.json")
        self.assertEqual(json.loads(writers.read_text())[0]["id"], state["id"])
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1])), 0)
        self.assertEqual(self.launches, 1)
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])
