"""The local_run record: which model ran, how fast, how it ended and who took over. Offline."""
import contextlib
import io
import json
from unittest import mock

from helpers import FAKES, LOCAL, LOCAL_MODEL, PROJECT_CONFIG
from test_ollama_chat import ChatPage
from test_ollama_protocol import MODEL, SHOW, end, frame, read, stream
from test_trial_workers import TARGET, TrialWorkers

from baton import chats, config, engine, jobs, local_log, local_queue, proof, runs

MARKER = "zebra-marker-7141"


def answer(text, **counts):
    return stream(frame(text), end(prompt_eval_count=100, **counts))


class Records(TrialWorkers):
    """Borrows the trial job fixture; its own tests are not run again here."""

    def logged(self, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.job(*args, **kwargs)
        return code, out.getvalue()

    def shown(self):
        [folder] = self.runs()
        return proof.show(runs.Run(folder), config.load(self.project))

    def local_lines(self, out):
        return [line for line in out.splitlines() if line.startswith("baton: local model ")]

    def assert_private(self, record, lines):
        self.assertNotIn(MARKER, json.dumps(record) + "".join(lines))

    def test_finished_job(self):
        (self.project / TARGET).write_text(MARKER)
        edit = read(dict(path=TARGET, old=MARKER, new="A clear introduction."), name="edit_file")
        step = [SHOW, stream(frame(tool_calls=[edit]), end(prompt_eval_count=100, eval_count=25,
                                                          eval_duration=500_000_000)),
                answer("RESULT: finished " + MARKER, eval_count=100, eval_duration=2_000_000_000)]
        self.local.append(step)
        self.scenario(review=[self.score()])
        code, out = self.logged(TASK_WITH_MARKER)
        self.assertEqual(code, 0, out)
        [att] = self.state()["attempts"]
        record = att["local_run"]
        self.assertEqual(att["generation"], dict(tokens=125, seconds=2.5, tokens_per_second=50.0))
        self.assertEqual(record["tokens_per_second"], 50.0)
        self.assertEqual({k: record[k] for k in ("model", "thinking", "result", "fell_back", "fallback_to", "fallback_reason")},
                         dict(model=LOCAL_MODEL, thinking="low", result="done", fell_back=False,
                              fallback_to=None, fallback_reason=None))
        self.assertGreaterEqual(record["seconds"], 0)
        [line] = self.local_lines(out)
        self.assertIn(LOCAL_MODEL, line)
        self.assertTrue(line.endswith("50 tokens/s · done"), line)
        self.assert_private(record, [line])
        said = self.shown()
        self.assertIn("(thinking low)", said)
        self.assertNotIn("model defaults", said)
        self.assertIn("local model " + local_log.figures(record), said)

    def test_failed_job_that_fell_back(self):
        (self.project / TARGET).write_text(MARKER)
        self.local.append([SHOW, answer("RESULT: not finished: " + MARKER, eval_count=50,
                                        eval_duration=1_000_000_000)])
        self.scenario(codex=["ok"], review=[self.score(usable_as_is=False, reason=MARKER, correction=MARKER)])
        code, out = self.logged(TASK_WITH_MARKER)
        self.assertEqual(code, 0, out)
        local, hosted = self.state()["attempts"]
        record = local["local_run"]
        self.assertNotIn("local_run", hosted)
        self.assertEqual((record["tokens_per_second"], record["result"], record["fell_back"]),
                         (50.0, "not_finished", True))
        self.assertEqual(record["fallback_to"], f"{hosted['model']} {hosted['effort']}")
        self.assertEqual(record["fallback_reason"], "Qwen not finished")  # without the worker's own words
        [line] = self.local_lines(out)
        self.assertIn("50 tokens/s · not finished", line)
        self.assert_private(record, [line])
        self.assertIn(f"fell back to {record['fallback_to']}: Qwen not finished", self.shown())

    def test_hosted_launch_that_failed_does_not_hide_the_fallback(self):
        hosted = dict(tool="codex", plan="first")  # saved, but never launched
        local = dict(tool="ollama", outcome="needs_decision", role="worker",
                     local_run=local_log.start(dict(model=LOCAL_MODEL), config.load(self.project)))
        state = dict(attempts=[local, hosted, dict(hosted)])
        local_log.took_over(state, dict(model="gpt-6-luna", effort="medium"))
        self.assertEqual((local["local_run"]["fell_back"], local["local_run"]["fallback_reason"]),
                         (True, "Qwen stopped for a decision"))
        queue = dict(after=0, ended=1, reason="queue_expired", fell_back=False)
        state = dict(attempts=[hosted, dict(hosted)], timing=dict(local=queue))
        local_log.took_over(state, dict(model="gpt-6-luna", effort="medium"))
        self.assertEqual((queue["fell_back"], queue["fallback_reason"]), (True, local_queue.LIMIT))

    def test_resumed_job_records_missing_requirement_as_the_fallback_reason(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL)
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.local.append([SHOW, answer(f"MISSING: permission for {MARKER}", eval_count=30,
                                        eval_duration=500_000_000)])
        self.scenario(codex=["ok"])
        code, out = self.logged()
        self.assertEqual(code, 1, out)
        [local] = self.state()["attempts"]
        self.assertEqual(local["local_run"]["result"], "missing")
        self.assertFalse(local["local_run"]["fell_back"])

        [folder] = self.runs()
        with mock.patch.object(jobs, "stop_worker", return_value=False), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(engine.resume(config.load(self.project), runs.Run(folder)), 0)
        local, hosted = self.state()["attempts"]
        record = local["local_run"]
        self.assertTrue(record["fell_back"])
        self.assertEqual(record["fallback_to"], f"{hosted['model']} {hosted['effort']}")
        reason = "the local model stopped because a requirement was missing"
        self.assertEqual(record["fallback_reason"], reason)
        self.assertIn(f"fell back to {record['fallback_to']}: {reason}", self.shown())
        self.assert_private(record, self.local_lines(out))

    def test_handoff_uses_the_runner_diagnostic_without_copying_error_output(self):
        plan = dict(model="gpt-6-luna", effort="medium")
        for diagnostic, reason in ((None, "Qwen error"), ("connection failed", "Qwen error: connection failed")):
            with self.subTest(diagnostic=diagnostic):
                local = dict(tool="ollama", outcome="error", diagnostic=diagnostic,
                             handoff=f"Qwen error: Ollama {LOCAL_MODEL} at http://127.0.0.1:11434: {MARKER}",
                             local_run=local_log.start(dict(model=LOCAL_MODEL), config.load(self.project)))
                local_log.took_over(dict(attempts=[local, dict(tool="codex")]), plan)
                self.assertEqual(local["local_run"]["fallback_reason"], reason)
                self.assert_private(local["local_run"], [])

    def test_a_queue_record_has_the_model_before_the_wait_is_over(self):
        saved = []
        record = dict(attempts=[])
        details = local_log.queued(dict(model=LOCAL_MODEL), config.load(self.project))
        request = local_queue.Request("chat:test", record, lambda: saved.append(json.dumps(record)),
                                      lambda: bool(saved), details=details)
        with mock.patch.object(local_queue, "live", return_value=True):
            with local_queue.locked("ollama") as rows:
                rows.append(dict(id="ahead"))
            self.assertFalse(request.acquire())
        first = json.loads(saved[0])["timing"]["local"]
        self.assertEqual((first["model"], first["thinking"], first["fell_back"]), (LOCAL_MODEL, "low", False))

    def test_unusable_counts_never_fail_an_answer(self):
        for number, counts in enumerate((dict(eval_count=-1), dict(eval_count=None), dict(eval_count="7"),
                                         dict(eval_count=True),
                                         dict(eval_count=1, eval_duration=10 ** 400))):
            with self.subTest(counts=counts):
                self.local.append(self.step(old="A clear introduction." * bool(number)))
                self.local[-1][-1] = answer("RESULT: finished", **dict(dict(eval_duration=5), **counts))
                self.scenario(review=[self.score()])
                code, out = self.logged()
                self.assertEqual(code, 0, out)
                self.assertIn("speed unknown · done", self.local_lines(out)[0])

    def test_wait_limit_before_the_local_model_started(self):
        self.scenario(codex=["ok"])
        with mock.patch.object(local_queue.Request, "acquire", expired):
            code, out = self.logged()
        self.assertEqual(code, 0, out)
        state = self.state()
        [hosted] = state["attempts"]
        info = state["timing"]["local"]
        self.assertEqual((info["model"], info["fell_back"], info["fallback_reason"]),
                         (LOCAL_MODEL, True, local_queue.LIMIT))
        self.assertEqual(info["fallback_to"], f"{hosted['model']} {hosted['effort']}")
        self.assertIn(f"local model {LOCAL_MODEL} never started · fell back to", self.shown())

    def test_old_record_still_shows(self):
        self.local.append(self.step())
        self.scenario(review=[self.score()])
        self.logged()
        [folder] = self.runs()
        run = runs.Run(folder)
        for att in run.state["attempts"]:
            del att["local_run"]
            att.pop("generation", None)
        said = proof.show(run, config.load(self.project))
        self.assertIn("(thinking not recorded)", said)
        self.assertNotIn("tokens/s", said)


TASK_WITH_MARKER = f"Update the introduction in {TARGET} about {MARKER}"


def expired(request):
    """The queue's own answer when the wait limit passes, without the wait."""
    request.info = request.timing.setdefault("local", dict(version=1, id=request.identity, queued=0, after=0))
    request.info.update(request.details)
    request.reason, request.info["bypass"] = "queue_expired", True
    return False


for name in [n for n in vars(TrialWorkers) if n.startswith("test_")]:
    setattr(Records, name, None)
del TrialWorkers


class Chats(ChatPage):
    def setUp(self):
        super().setUp()
        self.cloud.side_effect = lambda tool: str(FAKES / tool)

    def attempts(self, chat):
        [turn] = [m for m in self.page.chats.all[chat]["messages"] if m["kind"] == "you"]
        return turn["attempts"]

    def test_interrupted_chat_keeps_its_result_without_inventing_a_duration(self):
        attempt = dict(n=1, tool="ollama", model=MODEL, effort="default", timing=dict(started=1),
                       local_run=local_log.start(dict(model=MODEL), config.load(self.project)))
        chats.interrupted_call({}, dict(id=1, attempts=[attempt]), at=10)
        self.assertEqual((attempt["local_run"]["result"], attempt["local_run"]["seconds"]), ("interrupted", None))

    def test_speed_and_a_missing_speed(self):
        for counts, speed in ((dict(eval_count=30, eval_duration=500_000_000), 60.0), (dict(eval_count=30), None),
                              (dict(eval_count=30, eval_duration=-1), None)):
            with self.subTest(counts=counts):
                self.simulate(answer("Peas.", **counts))
                chat = self.say("Read the recipe")
                self.ended(chat)
                [attempt] = self.attempts(chat)
                record = attempt["local_run"]
                self.assertEqual((record["model"], record["result"], record["tokens_per_second"], record["fell_back"]),
                                 (MODEL, "said", speed, False))

    def test_explanation_that_baton_rejected(self):
        why = "Qwen did not cite project lines"
        local = dict(tool="ollama", outcome="error", role="chat", rejected=why, error="a protocol diagnostic",
                     local_run=local_log.start(dict(model=MODEL), config.load(self.project)))
        turn = dict(attempts=[local, dict(tool="claude")])
        local_log.took_over(turn, dict(model="sonnet", effort="low"), chat=True)
        self.assertEqual(local["local_run"]["fallback_reason"], why)

    def test_chat_that_fell_back(self):
        self.scenario(chat=["From the cloud."])
        self.set_config(chat={"first": "sonnet low", "backup": f"ollama:{MODEL} default"})
        (self.project / "recipe").write_text(MARKER)
        self.simulate("disconnect")
        # Preferring the local model asks it first, with the hosted choice behind it.
        chat = self.say("what is the recipe called " + MARKER, policy={"mode": "prefer_qwen", "local_limit_seconds": 180})
        self.ended(chat)
        local, hosted = self.attempts(chat)
        record = local["local_run"]
        self.assertEqual((record["result"], record["fell_back"], record["fallback_to"]),
                         ("error", True, f"{hosted['model']} {hosted['effort']}"))
        self.assertTrue(record["fallback_reason"])
        self.assertLessEqual(len(record["fallback_reason"]), 300)
        self.assertNotIn(MARKER, json.dumps(record))
        self.assertNotIn("local_run", hosted)

    def test_chat_that_fell_back_from_the_queue(self):
        self.scenario(chat=["From the cloud."])
        self.set_config(chat={"first": "sonnet low", "backup": f"ollama:{MODEL} default"})
        with mock.patch.object(local_queue.Request, "acquire", expired):
            chat = self.say("what is the recipe called",
                            policy={"mode": "prefer_qwen", "local_limit_seconds": 180})
            self.ended(chat)
        [turn] = [m for m in self.page.chats.all[chat]["messages"] if m["kind"] == "you"]
        [hosted] = turn["attempts"]
        queue = turn["timing"]["local"]
        self.assertEqual((queue["model"], queue["fell_back"], queue["fallback_reason"]),
                         (MODEL, True, local_queue.LIMIT))
        self.assertEqual(queue["fallback_to"], f"{hosted['model']} {hosted['effort']}")
        self.assertNotIn("started", queue)


for name in [n for n in vars(ChatPage) if n.startswith("test_")]:
    setattr(Chats, name, None)
del ChatPage
