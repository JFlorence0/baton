"""Changing the selected model must leave the private history of earlier models intact."""
import os
from unittest import mock

from helpers import LOCAL_MODEL, OLD_MODEL, OTHER_MODEL
from test_trial_reporting import Records

from baton import app, benchmark, config, preferences, qwen_comparison, qwen_failures as failures, qwen_lessons as lessons, qwen_log, trial


def plan(model):
    return f"ollama:{model} default"


class ModelHistory(Records):
    def save_history(self):
        path = "docs/intro.md"
        local = dict(n=1, tool="ollama", model=OLD_MODEL, model_id=OLD_MODEL, effort="default", launched=True,
                     outcome="not_finished", files=[], tests=[], started="2026-12-31T00:00:00",
                     verification=dict(kind="exact_replacement", outcome="failed"))
        hosted = dict(local, n=2, tool="codex", model="gpt-6-luna", model_id=None, effort="medium",
                      outcome="done", files=[path], actions=[dict(edit=path)],
                      verification=dict(kind="exact_replacement", outcome="passed"))
        self.make_run("edit", "Replace text", attempts=[local, hosted], route="bulk", touches=[path],
                      exact_replacement=dict(files={path: {}}))
        event = self.event("chat", "simple_chat", model=plan(OLD_MODEL), outcome="handoff",
                           stopped="timed_out", handoff_to="sonnet medium",
                           takeover=dict(tool="claude", model="sonnet", effort="medium", finished=True))
        self.make_chat("chat", "Question", says=[
            ("you", dict(text="First question", qwen_trial=event,
                         local_chat=dict(model=plan(OLD_MODEL), outcome="rerouted"))),
            ("chat", dict(text="Hosted reply", model="sonnet medium")),
            ("you", "Second question"), ("chat", dict(text="Local reply", model=plan(OLD_MODEL)))])
        data = qwen_log.sync(self.project, initialize=True)
        self.assertEqual(len(data["occurrences"]), 2)
        lesson, = lessons.load(self.project).values()
        self.assertEqual(lesson["model"], OLD_MODEL)
        self.assertEqual(lesson["pattern_id"], failures._digest([1, OLD_MODEL, "bulk", "failed_check", "exact_replacement"]))
        # Provide a favorable offline measurement so the approval is usable before the swap.
        lesson["proof"] = dict(local=dict(fingerprint=lessons.fingerprint(lesson), recommend=True,
                                         settings_key=benchmark.settings_key(self.cfg, config.local_model(self.cfg)),
                                         fixture=benchmark.lesson_cases(lesson["action"])[1]))
        key = lesson["lesson_id"]
        with qwen_log.locked(self.project) as store:
            store.save_records(qwen_log.LESSONS, {key: lesson})
        self.assertEqual(lessons.approve(self.cfg, key)[0], 0)
        self.assertEqual([r["lesson_id"] for r in lessons.choose(self.cfg, "bulk")], [key])
        return key

    @mock.patch.object(lessons, "_reconsidered", return_value=[])
    def test_swap_keeps_files_usage_and_approval_but_never_applies_it(self, reconsider):
        folder = qwen_log.directory(self.project)

        def saved():
            return {name: (folder / name).read_bytes() for name in (qwen_log.CASES, qwen_log.MARKDOWN, qwen_log.LESSONS)}

        with mock.patch.dict(os.environ, BATON_LOCAL_MODEL=OLD_MODEL):
            self.cfg = config.load(self.project)
            key = self.save_history()
            before = saved()
        reconsider.reset_mock()
        with mock.patch.dict(os.environ, BATON_LOCAL_MODEL=OTHER_MODEL):
            self.cfg = config.load(self.project)
            qwen_log.sync(self.project)
            records = lessons.load(self.project, self.cfg)
            self.assertEqual(records[key]["status"], "approved")
            self.assertIn(OLD_MODEL, lessons.describe(records[key], OTHER_MODEL))
            self.assertEqual(lessons.rank(records, "bulk", OTHER_MODEL), [])
            self.assertEqual(qwen_comparison.measure_lessons(self.cfg)["lessons"], [])
            self.assertEqual(lessons.choose(self.cfg, "bulk"), [])
            self.assertEqual(lessons.standing(self.cfg), {})
            self.assertEqual(lessons.approve(self.cfg, key)[0], 2)
            activity = self.activity()
            self.assertEqual(activity["models"], [dict(model=OLD_MODEL, local=1, rerouted=2)])
            self.assertCountEqual([r["model"] for r in activity["scorecard"]["comparisons"]["rows"]],
                                  [f"{OLD_MODEL} default", plan(OLD_MODEL)])
            private = app._private_cases(self.cfg)
            self.assertEqual([case["model"] for case in private["cases"]], [OLD_MODEL, OLD_MODEL])
            card, = private["lessons"]
            self.assertEqual((card["model"], card["reasons"]), (OLD_MODEL, [lessons.OTHER_MODEL]))
            reconsider.assert_not_called()
            self.assertEqual(saved(), before)

    def test_model_identity_for_events_and_citations(self):
        for bad in (None, [], "../bad", "ollama:bad high", "bad\n", "x" * 129):
            self.assertIsNone(failures.model_tag(bad))
        event = self.event("job", "bulk", 1, model=plan(OLD_MODEL), stopped="timed_out")
        attempt = dict(n=1, tool="ollama", launched=True, model=OTHER_MODEL, model_id="", outcome="done", trial=event)
        job = dict(project=str(self.project), id="job", attempts=[attempt], status="done")
        self.assertEqual(failures.observe([job], []), [])
        attempt.update(model=OLD_MODEL, model_id=plan(OLD_MODEL))
        row, = failures.observe([job], [])
        self.assertEqual((row["requested_model"], row["confirmed_model"]), (OLD_MODEL, OLD_MODEL))
        reply = dict(turn="m1", attempt=1, model=plan(LOCAL_MODEL))
        turn = dict(kind="you", id="m1", explanation=dict(paths=["guide.md"]),
                    attempts=[dict(n=1, tool="ollama", model=OLD_MODEL, outcome="error", stopped="tool_error")])
        chat = dict(project=str(self.project), id="chat", messages=[turn], replies=[reply])
        self.assertIsNone(failures.observe([], [chat])[0]["citation_check"])
        reply["model"] = plan(OLD_MODEL)
        self.assertEqual(failures.observe([], [chat])[0]["citation_check"], "failed")

    def test_ordinary_chat_rows_keep_their_model(self):
        comparisons = trial.Comparisons(self.cfg)
        for name in (OLD_MODEL, OTHER_MODEL):
            attempt = dict(tool="ollama", model=name, effort="default", outcome="done")
            comparisons.chat_turn(dict(project=str(self.project), id="chat"),
                                  dict(id=name, attempts=[attempt], local_chat=dict(model=plan(name), outcome="local")), None)
        self.assertCountEqual([r["model"] for r in comparisons.results()["rows"]], [plan(OLD_MODEL), plan(OTHER_MODEL)])

    def test_fastest_ignores_old_timings_even_when_the_new_tag_is_a_substring(self):
        current = OLD_MODEL.split(":")[0]

        def remember(model, seconds, tool="ollama"):
            attempt = dict(tool=tool, model=model, effort="default" if tool == "ollama" else "medium", outcome="done")
            for n in range(trial.COMPARE_LEAST):
                self.make_run(f"{model}-{n}", "Replace text", attempts=[attempt], route="bulk", sorter_sensitive=False,
                              touches=["docs/intro.md"], timing=dict(version=1, submitted=100, terminal=100 + seconds))

        def fastest(model):
            with mock.patch.dict(os.environ, BATON_LOCAL_MODEL=model):
                return preferences.faster(config.load(self.project), task="bulk", route="bulk", files=1, handling="ordinary",
                                          model=model, hosted_plan="gpt-6-luna medium")[0]

        remember("gpt-6-luna", 20, "codex")
        remember(OLD_MODEL, 5)
        self.assertEqual(fastest(OLD_MODEL), "local")
        self.assertIsNone(fastest(current))
        remember(current, 50)
        self.assertEqual(fastest(current), "hosted")
