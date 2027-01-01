"""Auto, Prefer Qwen and Fastest, offline: validation, job and chat dispatch, what carries the choice, and queue feedback."""
import json
import subprocess
import time
from unittest import mock

import test_onward
from helpers import BatonTest, FAKES, LOCAL
from test_ollama_chat import ChatPage, LOCAL, QUESTION
from test_ollama_protocol import end, frame, stream
from test_onward import Pretend, block, job, parts
from test_trial import SETTINGS, START

from baton import chats, cli, config, engine, local_queue, preferences, progress, router, runs, tools, trial

PREFER = {"mode": "prefer_qwen", "local_limit_seconds": 180}
PREFER_FLAG = preferences.flags(PREFER)[0]


def row(local, hosted, n=10, **more):
    return dict(dict(type="bulk", route="bulk", files=0, handling="ordinary", window=None, model=LOCAL,
                     hosted_plan="gpt-6-luna medium", attempts=n, finished=n, time=dict(n=n, median=local), hosted_time=dict(n=n, median=hosted)), **more)


class Policy(BatonTest):
    def test_only_known_modes_and_whole_minutes(self):
        self.assertEqual(preferences.validate(None), {"version": 1, "mode": "auto"})
        self.assertEqual(preferences.flags(preferences.validate(None)), [])
        self.assertEqual(preferences.decode(PREFER_FLAG.split("=", 1)[1]), dict(PREFER, version=1))
        for bad in ({}, {"mode": "turbo"}, {"mode": "auto", "flags": ["--reviewed"]}, [], "fastest",
                    *({"mode": "auto", "local_limit_seconds": n} for n in (0, 59, 90, 3660, "60", True, 60.0))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                preferences.validate(bad)

    def test_background_keeps_the_choice(self):
        args = cli.parser().parse_args(["run", PREFER_FLAG, "--background", "--", "task"])
        self.assertIn(PREFER_FLAG, cli.run_argv(args))


class Choice(BatonTest):
    """Which slot a job starts on, without the trial."""

    def setUp(self):
        super().setUp()
        self.set_config(routes={"bulk": {"use_for": "renames", "first": "gpt-6-luna medium", "backup": LOCAL, "cost": 1}},
                        default_route="bulk", sensitive_route="bulk")
        patch = mock.patch.dict("os.environ", self.env())
        patch.start()
        self.addCleanup(patch.stop)
        missing = mock.patch.object(tools, "missing", return_value=None)
        self.missing = missing.start()
        self.addCleanup(missing.stop)
        self.cfg = config.load(self.project)

    def choose(self, mode, key="first", rows=(), want=None, **more):
        choice = dict(route="bulk", task="rename it", touches=[], routing_policy={"mode": mode}, **more)
        with mock.patch.object(preferences, "comparisons", return_value=list(rows)):
            return preferences.for_job(self.cfg, self.project, choice, want or {}, key)

    def test_auto_changes_nothing_and_prefer_takes_the_qwen_backup(self):
        self.assertEqual(self.choose("auto"), ("first", None))
        self.assertEqual(self.choose("prefer_qwen")[0], "backup")

    def test_protections_come_first_and_say_why(self):
        key, note = self.choose("prefer_qwen", sensitive=True)
        self.assertEqual(key, "first")
        self.assertIn("sensitive", note["note"])
        self.missing.side_effect = lambda tool: "Ollama isn't installed" if tool == "ollama" else None
        key, note = self.choose("prefer_qwen")
        self.assertEqual(key, "first")
        self.assertIn("isn't installed", note["note"])

    def test_fastest_needs_evidence_and_avoids_a_slow_qwen(self):
        self.assertEqual(self.choose("fastest", "backup")[0], "first")  # no data: the hosted choice
        self.assertEqual(self.choose("fastest", rows=[row(50, 100, n=9)])[0], "first")
        self.assertEqual(self.choose("fastest", rows=[row(50, 100)])[0], "backup")
        self.assertEqual(self.choose("fastest", "backup", rows=[row(400, 100)])[0], "first")

    def test_fastest_keeps_qwen_when_nothing_hosted_can_run(self):
        self.missing.side_effect = lambda tool: "not installed" if tool == "codex" else None
        self.assertEqual(self.choose("fastest", "backup")[0], "backup")

    def test_a_busy_queue_without_service_times_goes_hosted(self):
        with local_queue.Request("chat:other:m1", {}, lambda: None, lambda: False) as busy:
            self.assertTrue(busy.acquire())
            self.assertEqual(self.choose("fastest", "backup", rows=[row(50, 100)])[0], "first")

    def test_start_range_only_with_ten_observations(self):
        with local_queue.Request("run:ahead", {}, lambda: None, lambda: False) as ahead:
            self.assertTrue(ahead.acquire())
            with local_queue.locked("ollama") as rows:
                rows.append(dict(id="run:me", owner=local_queue.owner()))
            found = (str(self.project), dict(timing=dict(local=dict(work="run|bulk||qwen"))))
            with mock.patch.object(preferences, "_ahead", return_value=found):
                with mock.patch.object(preferences, "service_times", return_value=[60] * 9):
                    self.assertIsNone(preferences.start_range("run:me"))
                with mock.patch.object(preferences, "service_times", return_value=[60] * 10):
                    self.assertEqual(preferences.start_range("run:me"), (60, 60))
            record = dict(timing=dict(local=dict(position=2, queued=time.time(), limit_seconds=180)))
            facts = " ".join(progress.queue_facts(record, "run:me"))
            self.assertIn("Position 2.", facts)
            self.assertIn("of the local time limit left", facts)
            self.assertNotIn("may start", facts)


    def test_another_hosted_models_times_are_not_evidence(self):
        self.assertEqual(self.choose("fastest", "backup", rows=[row(50, 100, hosted_plan="sonnet medium")])[0], "first")

    def test_the_passed_over_qwen_takes_over_when_the_hosted_plan_runs_out(self):
        self.set_config(routes={"bulk": {"use_for": "renames", "first": LOCAL, "backup": "gpt-6-luna medium", "cost": 1}})
        self.cfg = config.load(self.project)
        key, note = self.choose("fastest")
        self.assertEqual((key, note["passed_over"]), ("backup", "first"))
        state = dict(route="bulk", out=["codex"], limits=[], preference=note, attempts=[dict(plan="backup", tool="codex")])
        self.assertEqual(engine.next_choice(self.cfg, state, "backup", True), ("first", None))

    def test_fastest_chat_keeps_qwen_when_the_hosted_slot_cannot_run(self):
        self.set_config(chat={"first": LOCAL, "backup": "gpt-6.2-sol medium"})
        self.missing.side_effect = lambda tool: "not installed" if tool == "codex" else None
        chosen = preferences.for_chat(config.load(self.project), {"first_back": 0},
                                      dict(text="what is a heap", routing_policy=dict(mode="fastest")), None, None)
        self.assertEqual(chosen.get("slot"), "first")
        self.assertNotIn("hosted", chosen)

    def test_each_request_ahead_is_timed_by_its_own_kind_of_work(self):
        records = {"short": "run|bulk||qwen", "long": "chat|reading||qwen"}
        with local_queue.locked("ollama") as rows:
            rows.extend(dict(id=i, owner=local_queue.owner()) for i in (*records, "me"))
        times = {"run|bulk||qwen": [10] * 10, "chat|reading||qwen": [600] * 10}
        with mock.patch.object(preferences, "_ahead", side_effect=lambda r: (
                str(self.project), dict(timing=dict(local=dict(work=records[r["id"]]))))):
            with mock.patch.object(preferences, "service_times", side_effect=lambda project, work: times[work]):
                self.assertEqual(preferences.start_range("me"), (610, 610))
            with mock.patch.object(preferences, "service_times", side_effect=lambda project, work: times[work] if "run" in work else []):
                self.assertIsNone(preferences.start_range("me"))


class TrialJob(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(qwen_trial=SETTINGS)
        (self.project / "docs").mkdir()
        for patch in (mock.patch.dict("os.environ", self.env(), clear=True),
                      mock.patch("os.getcwd", return_value=str(self.project.resolve())),
                      mock.patch.object(runs, "started_at", return_value="test process"),
                      mock.patch.object(trial, "now", return_value=START),
                      mock.patch.object(trial, "start_shadow")):
            patch.start()
            self.addCleanup(patch.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.scenario(codex=["ok"], claude=["ok"])

    def test_fastest_without_evidence_keeps_an_eligible_job_hosted(self):
        cfg = config.load(self.project)
        choice = router.choose("Update the introduction in docs/intro.md", cfg, "feature")
        choice.update(sorter_sensitive=False, touches=["docs/intro.md"], routing_policy=preferences.validate({"mode": "fastest"}))
        with mock.patch.object(tools, "missing", return_value=None):
            self.assertEqual(engine.start(cfg, self.project, choice), 0)
        state = self.state()
        self.assertEqual([a["tool"] for a in state["attempts"]], ["claude"])
        self.assertTrue(state["preference"]["skip_local"])
        self.assertEqual(state["routing_policy"]["mode"], "fastest")


class Carried(Pretend):
    def asked(self, text, reply):
        self.chats.add(self.chat, "you", text=text, direct=False, routing_policy=preferences.validate(PREFER))
        self.answers(reply)

    def test_queued_and_dispatched_jobs_keep_the_message_choice(self):
        self.says(parts("a") + job("a"))
        self.assertNotIn(preferences.FLAG, str(self.sent))
        self.asked("more", parts("a", "b") + job("b"))
        self.assertIn(PREFER_FLAG, self.step("b")["flags"])
        self.assertIn(PREFER_FLAG, self.sent[-1])

    def test_a_plans_parts_keep_the_planning_runs_choice(self):
        self.says("ok")
        self.asked("plan it", block("job", task="plan the split", touches=[], plan_first=True))
        self.assertIn(PREFER_FLAG, self.sent[0])
        self.chats.add(self.chat, "you", text="unrelated", direct=False)  # Auto, while the plan is being written
        folder = self.home / "runs" / self.chat["steps"][0]["job"]
        folder.mkdir(parents=True)
        (folder / "plan.md").write_text("## Parts\nguest, invite\n")
        plan = json.dumps(test_onward.Plans.PLAN)
        self.ends("plan the split", plan_only=True, routing_policy=preferences.validate(PREFER),
                  answer=f"## Parts\nguest, invite\n```baton-plan\n{plan}\n```\nRESULT: finished")
        self.assertIn("--plan", self.sent[-1])
        self.assertIn(PREFER_FLAG, self.sent[-1])
        self.assertTrue(all(PREFER_FLAG in s["flags"] for s in self.chat["steps"][1:]))

    def test_a_follow_up_takes_the_choice_of_what_led_to_it(self):
        self.says("ok")
        self.onward.nudge(self.chat, "the plan", [], "Plan.", preferences.validate(PREFER))
        self.onward.nudge(self.chat, "another", [], "Other.")
        self.chats.add(self.chat, "you", text="unrelated", direct=False)
        self.chat["busy"] = None
        self.onward.answer_again(self.chat)
        self.assertEqual(self.kinds("nudge")[-1]["routing_policy"]["local_limit_seconds"], 180)
        self.assertEqual([n["text"] for n in self.chat["nudges"]], ["another"])


class Composer(ChatPage):
    settings = {"chat": {"first": "gpt-6.2-sol medium", "backup": LOCAL}}

    def test_direct_job_carries_the_choice_and_bad_ones_are_refused(self):
        with self.assertRaises(chats.No):
            self.say("rename it", direct=True, policy={"mode": "turbo"})
        self.assertFalse(self.page.chats.all)
        chat = self.say("rename it", direct=True, policy=PREFER)
        saved = self.page.chats.all[chat]
        self.assertIn(PREFER_FLAG, self.spawn.call_args.args[0])
        self.assertEqual(saved["messages"][0]["routing_policy"]["local_limit_seconds"], 180)
        self.open_page()  # a restart reads the same choice
        self.assertIn(PREFER_FLAG, self.page.chats.all[chat]["messages"][-1]["flags"])
        self.assertEqual(self.view(chat)["messages"][0]["routing_policy"]["mode"], "prefer_qwen")

    def test_prefer_qwen_asks_the_local_backup_first(self):
        self.simulate(stream(frame("Local answer."), end(prompt_eval_count=10, eval_count=5)))
        chat = self.say(QUESTION, policy=PREFER)
        self.assertEqual(self.ended(chat)[-1]["text"], "Local answer.")
        saved = self.page.chats.all[chat]
        self.assertTrue(saved["messages"][0]["timing"]["local"]["work"].startswith("chat|reading||"))
        saved["first_back"] = time.time() + 1000  # the hosted first choice hit its limit
        self.simulate(stream(frame("cut off")))
        self.say(QUESTION, chat=chat, policy=PREFER)
        # Only Qwen's failure is reported. Asking the hosted model would have ended in another note here.
        self.assertIn("incomplete stream", self.ended(chat)[-1]["text"])
        self.assertEqual([a["tool"] for a in saved["messages"][-2]["attempts"]], ["ollama"])

    def test_fastest_without_evidence_answers_hosted(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Hosted answer."])
        self.set_config(chat={"first": LOCAL, "backup": "gpt-6.2-sol medium"})
        chat = self.say(QUESTION, policy={"mode": "fastest"})
        shown = self.ended(chat)
        self.assertEqual(shown[-1]["text"], "Hosted answer.")
        self.assertIn("Fastest chose the hosted chat", shown[0]["preference_note"])


class TrialComposer(ChatPage):
    settings = {"qwen_trial": SETTINGS, "simple_chat": LOCAL}

    def setUp(self):
        clock = mock.patch.object(trial, "now", return_value=START)
        clock.start()
        self.addCleanup(clock.stop)
        super().setUp()
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Hosted answer."])

    def test_fastest_skips_an_eligible_trial_question_without_evidence(self):
        chat = self.say(QUESTION, policy={"mode": "fastest"})
        self.assertEqual(self.ended(chat)[-1]["text"], "Hosted answer.")
        turn =self.page.chats.all[chat]["messages"][0]
        self.assertNotIn("qwen_trial", turn)
        self.assertEqual([a["tool"] for a in turn["attempts"]], ["claude"])

    def test_prefer_qwen_cannot_widen_the_trial(self):
        chat = self.say("go ahead and fix the login", policy=PREFER)
        shown = self.ended(chat)
        self.assertEqual(shown[-1]["text"], "Hosted answer.")
        self.assertIn("Prefer Qwen couldn't be used", shown[0]["preference_note"])
