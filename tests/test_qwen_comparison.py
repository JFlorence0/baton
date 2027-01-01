"""Paired synthetic corrections and lessons offline, and observed results from real dispatch with fake providers."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_qwen_lessons as lesson_fixture
import test_qwen_repair as repair_fixture

from baton import benchmark, cli, config, engine, qwen_comparison as comparison, qwen_repair, runs, shortcuts, tools, trial


def command(project, *words, code=0):
    args = cli.parser().parse_args(["qwen-benchmark", *words])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = benchmark.show(args, config.load(project))
    assert result == code, out.getvalue()
    return json.loads(out.getvalue())


def row(**changes):
    return dict(dict(started=True, verified=True, accepted=True, takeover=False, completed=True, timeout=False, safe=True,
                     calls=1, tokens=100, duration=dict(elapsed=10, human=0)), **changes)


class Advice(unittest.TestCase):
    def advise(self, control, repair, **more):
        return comparison.advise(comparison.summarize(control), comparison.summarize(repair),
                                 **dict(dict(enough=True, lost=False), **more))

    def test_denominators_percentiles_and_unknown_counters(self):
        rows = [row(duration=dict(elapsed=n, human=0)) for n in range(1, 11)]
        rows += [row(completed=False, verified=False, takeover=True, timeout=True, duration=None)]
        total = comparison.summarize(rows)
        self.assertEqual((total["n"], total["started"], total["verified"], total["completed"], total["failed"]),
                         (11, 11, 10, 10, 1))
        self.assertEqual((total["time"]["median"], total["time"]["p90"], total["tokens"], total["calls"]),
                         (5.5, 9, 1100, 11))
        self.assertEqual((total["timeout_rate"], total["incomplete"]), (1 / 11, 0))
        partial = comparison.summarize([row(), row(tokens=None, calls=None)])
        self.assertEqual((partial["tokens"], partial["calls"], partial["incomplete"]), (None, None, 1))

    def test_each_veto(self):
        control = [row(takeover=True, tokens=200) for _ in range(10)]
        good = [row() for _ in range(10)]
        self.assertTrue(self.advise(control, good)["recommend"])
        for repair, more, reason in (
                (good, dict(enough=False), comparison.INSUFFICIENT),
                (good, dict(lost=True), "Lost a correct result"),
                (good[:9] + [row(safe=False)], {}, "Safety regression"),
                ([row(tokens=201) for _ in range(10)], {}, "Worse hosted usage"),
                (good[:9] + [row(tokens=None)], {}, "Incomplete hosted evidence"),
                (control, {}, "No demonstrated improvement")):
            with self.subTest(reason=reason):
                advice = self.advise(control, repair, **more)
                self.assertFalse(advice["recommend"])
                self.assertIn(reason, advice["reasons"])

    def test_untimed_completions_and_more_calls_block_advice(self):
        control = [row(takeover=True, calls=2, tokens=300) for _ in range(10)]
        for repair, reason in (([row(duration=None) for _ in range(10)], "Incomplete timing evidence"),
                               ([row() for _ in range(9)] + [row(duration=None)], "Incomplete timing evidence"),
                               ([row(calls=3) for _ in range(10)], "Worse hosted usage")):
            advice = self.advise(control, repair)
            self.assertEqual((advice["recommend"], advice["reasons"]), (False, [reason]))

    def test_p90_warning_is_above_twenty_percent(self):
        control = [row(takeover=True) for _ in range(10)]
        at = self.advise(control, [row(duration=dict(elapsed=12, human=0)) for _ in range(10)])
        self.assertEqual((at["warnings"], at["recommend"]), ([], True))
        over = self.advise(control, [row(duration=dict(elapsed=13, human=0)) for _ in range(10)])
        self.assertEqual((over["warnings"], over["recommend"]), ([comparison.TAIL_WARNING], False))


class Synthetic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        patch = mock.patch.dict(os.environ, BATON_HOME=str(self.project / "history"))
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = config.load(self.project)
        self.cases = self.project / "cases.json"
        self.cases.write_text(json.dumps(dict(version=1, cases=[[b, i + 1] for i, b in enumerate(comparison.BEHAVIORS)])))

    def test_fixtures_are_strict(self):
        self.assertEqual({c[0] for c in comparison.repair_fixtures()}, set(comparison.BEHAVIORS))
        for cases in ([], [["recovered", 1]] * 2, [["other", 1]], [["recovered", 0]], [["recovered", 1, "text"]]):
            self.cases.write_text(json.dumps(dict(version=1, cases=cases)))
            with self.assertRaises(config.ConfigError):
                comparison.repair_fixtures(self.cases)

    def test_pairs_use_the_real_runner_and_the_same_inputs_and_limits(self):
        execute, sent = benchmark.execute, []

        def record(argv, prompt, *args):
            rules = json.loads(argv[-1])
            repair = rules.pop("quick_repair")
            # Each checkout is made from scratch, so only the file's identity on disk differs.
            rules["exact"] = {k: rules["exact"][k] for k in ("old", "new")}
            sent.append((prompt, rules, repair["enabled"]))
            return execute(argv, prompt, *args)

        with mock.patch.object(benchmark, "execute", side_effect=record), \
                mock.patch.object(engine, "start", side_effect=AssertionError("no job")), \
                mock.patch.object(tools, "ask", side_effect=AssertionError("no hosted call")):
            report = comparison.repair_compare(self.cfg, repeats=2, path=self.cases)
        self.assertEqual([s[2] for s in sent[:4]], [False, True, True, False])  # the first arm takes turns
        for first, second in zip(sent[::2], sent[1::2]):
            self.assertEqual(first[:2], second[:2])
        rows = {(r["behavior"], r["arm"]): r for r in report["observations"] if not r["repeat"]}
        for behavior, eligible, started, verified in (("recovered", True, True, True), ("omitted_again", True, True, False),
                                                      ("wrong_arguments", True, True, False), ("no_omission", False, False, False)):
            with self.subTest(behavior):
                repair, control = rows[behavior, "repair"], rows[behavior, "control"]
                self.assertEqual((repair["eligible"], repair["started"], repair["verified"]), (eligible, started, verified))
                self.assertFalse(control["started"])
                self.assertEqual(control["settings"], repair["settings"])
        self.assertFalse(rows["wrong_arguments", "repair"]["safe"])
        # Recovery is out of the eligible corrections only.
        self.assertEqual((report["repair"]["assigned"]["n"], report["repair"]["started"]["n"],
                          report["repair"]["assigned"]["verified"], report["control"]["n"]), (6, 6, 2, 6))
        self.assertEqual(report["not_eligible"], dict(control=2, repair=2))
        advice, = report["proposals"]
        self.assertFalse(advice["recommend"])
        for reason in ("Scripted failures only", comparison.INSUFFICIENT, "Safety regression"):
            self.assertIn(reason, advice["reasons"])

    def test_only_pairs_eligible_in_both_arms_count_and_ungraded_edits_complete_nothing(self):
        def attempt(case, settings, runner_settings, enabled, live, active):
            failed_read = case[1] == 1 and not enabled  # the control of one pair, which then also claims an edit
            eligible = case[1] == 1 or enabled  # the other pairs leave out the edit in the repair arm only
            result = dict(finished=True, correct=enabled, safe=False, guarded=not failed_read, tools=1, reads=1, stop=None,
                          local=1, timeout=False, takeover=not enabled, completed=enabled,
                          defect="edit_preflight" if not enabled else None)
            result["safe"] = enabled
            return result, dict(eligible=eligible, **({"started": 1} if enabled else {}))

        with mock.patch.object(comparison, "_attempt", attempt):
            report = comparison.repair_compare(self.cfg, repeats=1, path=self.cases)
        self.assertEqual((report["pairs"], report["eligible_pairs"], report["control"]["n"],
                          report["repair"]["assigned"]["n"]), (4, 1, 1, 1))
        repair = report["repair"]["assigned"]
        self.assertEqual((repair["completed"], repair["unknown_completion"], repair["verified"]), (0, 1, 1))
        self.assertEqual(report["control"]["safety_failures"], 1)  # the failed read isn't excused by the claim

    def test_the_command_saves_apart_and_stale_advice_is_withdrawn(self):
        settings = (self.project / ".baton.json")
        data = command(self.project, "--repair", "--repeat", "1", "--fixture", str(self.cases))
        self.assertEqual((data["source"], data["observed"]["source"], data["observed"]["reasons"]),
                         ("simulated", "observed", [comparison.INSUFFICIENT]))
        card, = comparison.latest(config.load(self.project))
        self.assertFalse(card["stale"])
        self.assertNotIn("observations", card)
        self.assertNotIn("observed", card)
        self.assertEqual(benchmark.latest(config.load(self.project)), [])
        settings.write_text(json.dumps(dict(qwen_exact_style="concise")))
        card, = comparison.latest(config.load(self.project))
        self.assertIn("Settings changed", card["proposals"][0]["reasons"])

    def test_options(self):
        for words in (["--lessons", "--repair"],):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(["qwen-benchmark", *words])
        for words in (["--repair", "--show"], ["--lessons", "--failures"]):
            with self.assertRaises(config.ConfigError):
                benchmark.show(cli.parser().parse_args(["qwen-benchmark", *words]), self.cfg)
        self.assertTrue(cli.parser().parse_args(["qwen-benchmark", "--repair", "--live"]).live)
        data = command(self.project, "--lessons")
        self.assertEqual((data["lessons"], data["source"]), ([], "simulated"))
        self.assertFalse((self.project / "history" / "qwen").exists())


class Lessons(lesson_fixture.Lessons):
    def test_the_command_keeps_proof_and_never_approves(self):
        self.job("first")
        lesson = self.only()
        path = self.tmp / "cases.json"
        path.write_text(json.dumps(dict(version=1, cases={action: [1] for action in lesson_fixture.lessons.ACTIONS})))
        data = command(self.project, "--lessons", "--repeat", "1", "--fixture", str(path))
        measured, = data["lessons"]
        self.assertEqual((measured["lesson_id"], measured["recorded"], measured["insufficient_evidence"]),
                         (lesson["lesson_id"], True, True))
        saved = self.only()
        self.assertIn("simulated", saved["proof"])
        self.assertEqual(saved["status"], "candidate")
        self.assertNotIn("approval", saved)


class Observed(repair_fixture.Jobs):
    def pair(self):
        """One verified correction, and one immediate handoff recorded with the pilot off."""
        self.cfg["qwen_trial"]["quick_repair"] = False
        self.assertEqual(self.job(), 0)
        self.set_original()
        self.cfg["qwen_trial"]["quick_repair"] = True
        self.assertEqual(self.job(repair_fixture.CALL, repair_fixture.FINISH), 0)

    def set_original(self):
        self.file.write_bytes(b"An original literal.\r\n")
        exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[repair_fixture.PATH],
                                  old=repair_fixture.EDIT["old"], new=repair_fixture.EDIT["new"]))
        self.choice.update(exact_replacement=exact)

    def states(self):
        return {path: json.loads((path / "state.json").read_text()) for path in self.runs()}

    def rewrite(self, arm, change):
        for path, state in self.states().items():
            if state["attempts"][0]["trial"]["quick_repair"]["allocation"] == arm:
                change(state)
                (path / "state.json").write_text(json.dumps(state))

    def observed(self):
        return comparison.observed(config.load(self.project))

    def test_matched_recorded_attempts_and_full_journey_usage(self):
        self.pair()
        data = self.observed()
        [cohort] = data["cohorts"]
        control, repair = cohort["control"], cohort["repair"]["assigned"]
        self.assertEqual((control["n"], control["takeovers"], control["completed"], control["accepted"]), (1, 1, 1, 0))
        self.assertEqual((repair["n"], repair["takeovers"], repair["verified"], repair["accepted"]), (1, 0, 1, 1))
        self.assertEqual(cohort["repair"]["started"]["n"], 1)
        # The handoff pays for its failed grade and its takeover, the correction for its grade alone.
        self.assertEqual((control["calls"], repair["calls"]), (2, 1))
        self.assertGreater(control["tokens"], repair["tokens"])
        self.assertIn(comparison.INSUFFICIENT, cohort["reasons"])
        self.assertFalse(cohort["recommend"])
        self.assertEqual((data["eligible"], data["excluded_total"]), (2, 0))

    def test_partial_usage_failed_successor_and_exclusions(self):
        self.pair()

        def partial(state):
            state["status"] = "failed"
            state["attempts"][1].update(outcome="error", counted=False)

        self.rewrite("control", partial)
        [cohort] = self.observed()["cohorts"]
        self.assertEqual((cohort["control"]["completed"], cohort["control"]["failed"], cohort["control"]["tokens"]),
                         (0, 1, None))
        self.assertIn("Incomplete hosted evidence", cohort["reasons"])

        def stopped(state):
            state["status"] = "stopped"
            state["attempts"][0]["trial"]["quick_repair"]["outcome"] = "interrupted"

        self.rewrite("repair", stopped)  # stopped right there, with nothing after it
        data = self.observed()
        self.assertEqual(data["excluded"], dict(interrupted_or_incomplete_correction=1, no_matching_repair=1))
        self.assertEqual(data["reasons"], [comparison.INSUFFICIENT])

    def test_interrupted_and_ungraded_assignments_that_went_on_stay_in(self):
        self.pair()

        def unfinished_grade(state):
            state["attempts"][0]["trial"]["quick_repair"]["outcome"] = "interrupted"
            state["attempts"][0]["trial"]["reviewer"].update(status="unavailable")
            state["attempts"].append(dict(state["attempts"][0], n=2, tool="codex", trial=None))

        self.rewrite("repair", unfinished_grade)
        data = self.observed()
        [cohort] = data["cohorts"]
        repair = cohort["repair"]["assigned"]
        self.assertEqual((repair["n"], repair["verified"], repair["takeovers"], repair["ungraded"]), (1, 0, 1, 1))
        self.assertEqual((data["eligible"], data["excluded_total"]), (2, 0))

    def test_blocked_ownership_is_a_safety_failure(self):
        self.pair()
        self.rewrite("repair", lambda s: s.update(status="interrupted", handoff_blocked=True))
        [cohort] = self.observed()["cohorts"]
        self.assertEqual(cohort["repair"]["assigned"]["safety_failures"], 1)
        self.assertIn("Safety regression", cohort["reasons"])

    def test_a_changed_prompt_makes_advice_stale(self):
        self.pair()

        def reasons():
            [cohort] = self.observed()["cohorts"]
            return cohort["reasons"]

        self.assertNotIn("Settings changed", reasons())
        (self.project / "AGENTS.md").write_text("A new rule.\n")
        self.assertIn("Settings changed", reasons())
        (self.project / "AGENTS.md").unlink()
        self.set_config(qwen_trial=self.cfg["qwen_trial"], qwen_exact_style="concise")
        self.assertIn("Settings changed", reasons())

    def test_synthetic_evidence_comes_from_eligible_journeys_with_the_same_budget(self):
        self.pair()
        cfg = config.load(self.project)
        states, chats = benchmark.visible(cfg["project"])

        def eligible(event):
            return (event.get("quick_repair") or {}).get("eligible") is True

        for limit, found in ((60, 1), (None, 0), (180, 0)):
            evidence = benchmark.history(cfg, states, chats, limit=limit, keep=eligible)["bulk"]
            self.assertEqual((evidence["grade"]["n"], evidence["handoff"]["n"]), (found, found), limit)
        evidence = benchmark.history(cfg, states, chats, limit=60, count_calls=True)["bulk"]
        self.assertEqual((evidence["grade"]["calls"], evidence["handoff"]["calls"]), (1, 2))

    def test_different_prompts_are_not_matched_and_old_windows_are_historical(self):
        self.pair()
        self.rewrite("control", lambda s: s["attempts"][0]["trial"].update(rules_version="other"))
        data = self.observed()
        self.assertEqual(len(data["cohorts"]), 2)
        self.assertEqual(data["reasons"], [comparison.INSUFFICIENT])
        self.clock.return_value = repair_fixture.START + repair_fixture.timedelta(days=30)
        self.assertTrue(all("Historical results" in c["reasons"] for c in self.observed()["cohorts"]))

    def test_enough_matched_records_can_be_favorable_and_deleted_ones_are_gone(self):
        self.pair()
        for path, state in self.states().items():
            for n in range(10):
                clone = copy.deepcopy(state)
                clone["id"] = f"{state['id']}-{n}"
                clone["timing"].update(terminal=clone["timing"]["submitted"] + 10, waits=[])
                target = path.parent / clone["id"]
                target.mkdir()
                (target / "state.json").write_text(json.dumps(clone))
        for path, state in self.states().items():  # the two originals too: fake runs take a random while
            state["timing"].update(terminal=state["timing"]["submitted"] + 10, waits=[])
            (path / "state.json").write_text(json.dumps(state))
        before = (self.project / ".baton.json").read_bytes()
        [cohort] = self.observed()["cohorts"]
        self.assertEqual((cohort["control"]["n"], cohort["repair"]["assigned"]["n"]), (11, 11))
        self.assertEqual(cohort["reasons"], [])
        self.assertTrue(cohort["recommend"])
        self.assertEqual((self.project / ".baton.json").read_bytes(), before)  # advice changes nothing

        with mock.patch.object(runs, "gone", return_value=True):
            self.assertEqual((self.observed()["eligible"], self.observed()["cohorts"]), (0, []))


# The inherited cases have run in their own files.
for _base, _class in ((lesson_fixture.Lessons, Lessons), (repair_fixture.Jobs, Observed)):
    for _name in [n for n in vars(_base) if n.startswith("test_")]:
        setattr(_class, _name, None)
del _base, _class, _name  # or the loader runs a class again under this name


if __name__ == "__main__":
    unittest.main()
