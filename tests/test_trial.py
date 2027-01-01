"""Opt-in Qwen settings and offline Codex judgments."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from helpers import LOCAL, ROOT
from test_review import ReviewTest

sys.path.insert(0, str(ROOT))
from baton import config, prompts, review, runs, trial  # noqa: E402

START = datetime(2026, 12, 31, tzinfo=timezone.utc)
SETTINGS = {"starts_at": "2026-12-31T00:00:00Z", "writing_paths": ["README.md", "docs/", "blog/"],
            "frontend_paths": ["frontend/src/components/", "frontend/src/styles/"]}
GOOD = dict(correctness=3.5, evidence=2, completeness=1.5, scope=2, reason="Cites the script.",
            correction=None, usable_as_is=True, handoff_appropriate=None, problem="none")


class Configuration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def load(self, settings, **other):
        (self.project / config.PROJECT_FILE).write_text(json.dumps(dict(other, qwen_trial=settings)))
        return config.load(self.project)

    def test_explicit_project_only_and_cached_clock(self):
        self.assertIsNone(json.loads(config.EXAMPLE.read_text())["qwen_trial"])
        default = config.load(self.project)
        self.assertIsNone(default["qwen_trial"])
        self.assertFalse(trial.active(default, START))
        cfg = self.load(SETTINGS)
        self.assertEqual(cfg["qwen_trial"], SETTINGS)
        for key in ("routes", "simple_chat", "chat", "review", "refuse"):
            self.assertEqual(cfg[key], default[key])
        end = datetime(2027, 1, 30, tzinfo=timezone.utc)
        tick = timedelta(microseconds=1)
        with mock.patch.object(trial, "now", side_effect=[START - tick, START, end - tick, end, end + tick]):
            self.assertEqual([trial.active(cfg) for _ in range(4)], [False, True, True, False])
            self.assertFalse(trial.active(self.load(SETTINGS, review={"on": False})))
        self.assertFalse(trial.active(self.load(None), START))
        self.assertTrue(trial.active(self.load(dict(SETTINGS, writing_paths=[], frontend_paths=[])), START))

    def test_strict_object_and_utc(self):
        for more in ({"bulk_paths": ["docs/"]}, {"code_paths": []}, {"bulk_paths": ["docs/"], "code_paths": ["src/app.py"]}):
            self.assertEqual(self.load(dict(SETTINGS, **more))["qwen_trial"], dict(SETTINGS, **more))
        for wrong in (False, [], "yes", {}, dict(SETTINGS, days=31), dict(starts_at=SETTINGS["starts_at"]),
                      dict(starts_at=SETTINGS["starts_at"], bulk_paths=[], code_paths=[])):
            with self.assertRaisesRegex(config.ConfigError, "qwen_trial", msg=wrong):
                self.load(wrong)
        for on in (True, False):
            self.assertIs(self.load(dict(SETTINGS, sampled_review=on))["qwen_trial"]["sampled_review"], on)
        for wrong in (None, 1, 0, "true", [], {"on": True}):
            with self.assertRaisesRegex(config.ConfigError, "sampled_review", msg=wrong):
                self.load(dict(SETTINGS, sampled_review=wrong))
        for start in (None, 0, True, "", "2026-12-31", "2026-12-31T00:00:00", "2026-12-31T00:00:00-08:00",
                      "2026-02-29T00:00:00Z", "2026-12-31 00:00:00Z", "9999-12-31T00:00:00Z"):
            with self.assertRaisesRegex(config.ConfigError, "starts_at", msg=start):
                self.load(dict(SETTINGS, starts_at=start))
        cfg = self.load(dict(SETTINGS, starts_at="2026-12-31T00:00:00.001+00:00"))
        self.assertFalse(trial.active(cfg, START))
        self.assertTrue(trial.active(cfg, START + timedelta(milliseconds=1)))

    def test_paths(self):
        for key in ("writing_paths", "frontend_paths", "bulk_paths", "code_paths"):
            for paths in ("docs/", None, [1], [""], ["/etc/"], ["../"], ["docs/../src"], ["src//x"], ["docs//"],
                          ["docs/./a"], [".git/"], ["src/.env"], ["~/"], ["C:/file"], ["src\\foo"], ["x\0"], ["x\n"],
                          ["*.md"], ["a?b"], ["[x]"], ["x/{a,b}"], [" docs"]):
                with self.assertRaisesRegex(config.ConfigError, key, msg=paths):
                    self.load(dict(SETTINGS, **{key: paths}))

    def test_hosted_choices_without_changing_legacy_slots(self):
        local = LOCAL
        chat = dict(first=local, backup=local)
        routes = config.load(self.project)["routes"]
        routes["feature"].update(first=local, backup="stop")
        legacy = self.load(None, chat=chat, simple_chat=local, routes=routes)
        self.assertEqual(legacy["routes"], routes)
        self.assertEqual(legacy["chat"], chat)
        with self.assertRaisesRegex(config.ConfigError, "hosted chat"):
            self.load(SETTINGS, chat=chat)
        with self.assertRaisesRegex(config.ConfigError, "hosted worker.*feature"):
            self.load(SETTINGS, routes=routes)
        routes["feature"]["backup"] = "sonnet low"
        cfg = self.load(SETTINGS, routes=routes, chat=dict(chat, backup="gpt-6.2-sol medium"), simple_chat=local)
        self.assertEqual(cfg["routes"], routes)
        self.assertEqual(cfg["simple_chat"], local)
        self.assertEqual(config.hosted_slots(cfg, cfg["chat"]), ["backup"])


class Scoring(unittest.TestCase):
    def test_half_steps_including_zero_and_consistent_totals(self):
        self.assertEqual(trial.score(GOOD), dict(GOOD, total=9))
        self.assertEqual(trial.score(dict(GOOD, total=9.0)), dict(GOOD, total=9))
        for key, maximum in trial.MAXIMUM.items():
            for half in range(2 * maximum + 1):
                self.assertEqual(trial.score(dict(GOOD, **{key: half / 2}))[key], half / 2)
        zero = dict.fromkeys(trial.MAXIMUM, 0)
        result = trial.score(dict(GOOD, **zero, usable_as_is=False, problem="correctness", correction="Fix\n the\x00 example."))
        self.assertEqual((result["total"], result["correction"]), (0, "Fix the example."))

    def test_new_grades_name_a_problem_and_saved_ones_without_it_still_read(self):
        for kind in trial.PROBLEM_KINDS:
            self.assertEqual(trial.score(dict(GOOD, problem=kind))["problem"], kind)
        for kind in trial.PROBLEM_KINDS[1:]:
            self.assertEqual(trial.score(dict(GOOD, usable_as_is=False, problem=kind))["problem"], kind)
        old = {k: v for k, v in GOOD.items() if k != "problem"}
        with self.assertRaises(ValueError):
            trial.score(old)
        self.assertEqual(trial.score(dict(old, total=9), saved=True), dict(old, total=9))
        for wrong in (dict(usable_as_is=False), dict(problem=None), dict(problem="other"), dict(problem=["scope"])):
            for saved in (False, True):
                with self.assertRaises(ValueError, msg=wrong):
                    trial.score(dict(GOOD, **wrong), saved=saved)

    def test_reject_malformed_scores(self):
        for key in GOOD:
            with self.assertRaises(ValueError, msg=key):
                trial.score({k: v for k, v in GOOD.items() if k != key})
        for key, maximum in trial.MAXIMUM.items():
            for number in (-.5, maximum + .5, 1.25, None, False, "1", [], {}, float("nan"), float("inf")):
                with self.assertRaises(ValueError, msg=(key, number)):
                    trial.score(dict(GOOD, **{key: number}))
        for fields in (dict(total=9.5), dict(total="9"), dict(total=False), dict(extra=0), dict(reason=" "),
                       dict(reason="a" * 501), dict(reason=[]), dict(correction=False), dict(correction="wrong"),
                       dict(usable_as_is=False, problem="scope", correction="x" * 501), dict(usable_as_is=1), dict(handoff_appropriate=0)):
            with self.assertRaises(ValueError, msg=fields):
                trial.score(dict(GOOD, **fields))


class Judgments(ReviewTest):
    def setUp(self):
        super().setUp()
        self.cfg["qwen_trial"] = SETTINGS
        self.cfg["review"].update(on=False, codex="gpt-6-luna low")

    def chat(self, turn="m1", at=START):
        event = trial.begin(self.cfg, "chat", "project_qa", "chat-id", turn=turn, at=at)
        trial.outcome(event, "answer")
        return event

    def test_stable_identity_for_each_origin(self):
        chat = self.chat()
        self.assertEqual(chat["version"], 1)
        self.assertEqual(chat["starts_at"], SETTINGS["starts_at"])
        self.assertEqual(chat["event_id"], self.chat(at=START + timedelta(days=2))["event_id"])
        self.assertIsNone(trial.begin(self.cfg, "shadow", "shadow_route", "run", at=START + timedelta(days=30)))
        shadow = trial.begin(self.cfg, "shadow", "shadow_route", "run", at=START)
        workers = [trial.begin(self.cfg, "worker", "docs", "run", attempt=i, at=START) for i in (1, 2)]
        events = [chat, self.chat("m2"), shadow, *workers]
        self.assertEqual(len({e["event_id"] for e in events}), len(events))
        self.assertEqual(json.loads(json.dumps(events)), events)
        for kind, task in (("worker", "docs"), ("chat", "simple_chat"), ("shadow", "writing")):
            with self.assertRaises(ValueError):
                trial.begin(self.cfg, kind, task, "run", at=START)

    def test_success_after_expiry_no_prompt_retention_or_duplicate_calls(self):
        event = self.chat()
        self.says(dict(do="says", text=json.dumps(GOOD), requests=[[100, 200], [300, 400]], ran_as="gpt-actual"))
        material = {"request": "private question", "answer": "private text", "evidence": ["old.txt:1"]}
        with mock.patch.object(trial, "now", return_value=START + timedelta(days=31)):
            self.assertIs(trial.judge(self.cfg, event, material), event)
            trial.judge(self.cfg, event, material)
        [call] = self.calls()
        self.assertEqual(json.loads(call["prompt"])["material"], material)
        self.assertIsNone(json.loads(call["prompt"])["stopped"])
        self.assertIn('"completeness"', prompts.TRIAL_JUDGE)
        self.assertIn("half-point", prompts.TRIAL_JUDGE)
        self.assertNotIn("private", json.dumps(event))
        self.assertEqual(event["judgment"], dict(GOOD, total=9))
        by = event["reviewer"]
        self.assertEqual((by["status"], by["model"], by["effort"]), ("ok", "gpt-actual", "low"))
        self.assertEqual(by["tokens"], {"input": 400, "cached": 600, "output": 80})
        self.assertTrue(by["counted"])
        self.assertIsNone(by["review_ref"])

    def test_an_attempt_with_no_answer_can_never_be_usable(self):
        for turn, answer in (("m1", None), ("m2", ""), ("m3", "   ")):
            event = trial.begin(self.cfg, "chat", "simple_chat", "chat-id", turn=turn, at=START)
            with mock.patch.object(trial, "judge") as judge:
                trial.judge_chat(self.cfg, event, "question", answer, context=None, reads=[], cancelled=lambda: False)
                judge.assert_not_called()
            self.assertEqual(event["reviewer"]["status"], "failed")
            self.assertIsNone(event["judgment"])
            report = trial.Report(self.cfg)
            row = report.event(event, "chat", {})
            self.assertEqual((row["judged"], row["missing"], report.entries[0]["total"]), (1, 0, 0))
            self.assertFalse(report.entries[0]["passed"])

    def test_combined_review_reference_and_handoff(self):
        event = trial.begin(self.cfg, "worker", "docs", "run", at=START, attempt=2)
        trial.outcome(event, "failed", handoff_to="sonnet low", handoff_reason="checks failed")
        call = dict(tool="codex", model="gpt-6-luna", effort="low", state="done",
                    counted=True, tokens=dict(input=1, cached=2, output=3))
        with self.assertRaises(ValueError):
            trial.record_judgment(event, dict(call, tool="claude"), GOOD, review_ref="run:1")
        bad = json.loads(json.dumps(event))
        trial.record_judgment(bad, call, GOOD, review_ref="run:1")
        self.assertEqual(bad["reviewer"]["status"], "invalid")
        trial.record_judgment(event, call, dict(GOOD, handoff_appropriate=True), review_ref="run:1")
        self.assertEqual(event["reviewer"]["review_ref"], "run:1")
        self.assertEqual(event["reviewer"]["tokens"], call["tokens"])
        self.assertTrue(event["judgment"]["handoff_appropriate"])
        self.assertFalse(self.calls())

    def test_malformed_output_keeps_usage_without_a_score(self):
        good = json.dumps(GOOD)
        replies = ["not JSON", good + " trailing text", '{"scope":0,' + good[1:], json.dumps(dict(GOOD, total=8))]
        self.says(*(dict(do="says", text=text) for text in replies))
        for i in range(len(replies)):
            event = trial.judge(self.cfg, self.chat(f"m{i}"), "question")
            self.assertIsNone(event["judgment"])
            by = event["reviewer"]
            self.assertEqual(by["status"], "invalid")
            self.assertTrue(by["counted"])
            self.assertEqual(by["tokens"]["output"], 400)

    def test_incomplete_telemetry_and_session_recovery(self):
        step = dict(do="says", text=json.dumps(GOOD), totals=None)
        self.says(step, dict(step, totals={"output_tokens": 2}), dict(step, requests=[[20, 10]]))
        for i, output in enumerate((0, 2)):
            event = trial.judge(self.cfg, self.chat(f"m{i}"), "question")
            self.assertEqual(event["reviewer"]["status"], "ok")
            self.assertFalse(event["reviewer"]["counted"])
            self.assertEqual(event["reviewer"]["tokens"]["output"], output)
        by = trial.judge(self.cfg, self.chat("m3"), "question")["reviewer"]
        self.assertTrue(by["counted"])
        self.assertEqual(by["tokens"], dict(input=20, cached=10, output=40))

    def test_provider_off_and_known_limit_never_launch(self):
        run = self.job(out=["codex"]).run
        event = trial.judge(self.cfg, self.chat(), "question", run=run)
        self.assertEqual(event["reviewer"]["skip"], "plan")
        self.assertNotIn("reviews", run.state)
        folder = runs.home() / "app"
        folder.mkdir(parents=True, exist_ok=True)
        runs.save_private(folder / "settings.json", {"providers": {"codex": False}})
        event = trial.judge(self.cfg, self.chat("m2"), "question")
        self.assertEqual((event["reviewer"]["status"], event["reviewer"]["skip"]), ("unavailable", "off"))
        self.assertIsNone(event["judgment"])
        self.assertFalse(self.calls())

    def test_timeout_error_tool_violation_and_limit_during_call(self):
        self.says("hangs", "error", "acts", "limit")
        with mock.patch.object(review, "SECONDS", 2):
            for i, expected in enumerate(("time", "error", "error", "plan")):
                event = trial.judge(self.cfg, self.chat(f"m{i}"), "question")
                self.assertIsNone(event["judgment"])
                by = event["reviewer"]
                self.assertEqual((by["status"], by["skip"]), ("unavailable", expected))
                self.assertFalse(by["counted"])
        self.assertEqual(runs.last_limit("codex")["resets"], "at 6:12 PM")
        self.assertEqual(len(self.calls()), 4)

    def test_cancel_before_and_during_a_silent_call(self):
        self.says(dict(do="hangs", requests=[[30, 10]]))
        event = trial.judge(self.cfg, self.chat(), "question", cancelled=lambda: True)
        self.assertEqual(event["reviewer"]["status"], "interrupted")
        self.assertFalse(self.calls())
        with mock.patch.object(review, "SECONDS", 4):
            event = trial.judge(self.cfg, self.chat("m2"), "question", cancelled=(self.fake / "reviewing").exists)
        self.assertIsNone(event["judgment"])
        self.assertEqual(event["reviewer"]["status"], "interrupted")
        self.assertEqual(event["reviewer"]["tokens"], dict(input=30, cached=10, output=40))
        self.assertFalse(event["reviewer"]["counted"])

    def test_keyboard_interrupt_still_propagates(self):
        event = self.chat()
        with mock.patch.object(review.workers.CodexEvents, "feed", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                trial.judge(self.cfg, event, "question")
        self.assertEqual(event["reviewer"]["status"], "interrupted")
        self.assertIsNone(event["judgment"])
