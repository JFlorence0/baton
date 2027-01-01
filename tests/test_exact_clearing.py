"""Exact replacements into the Qwen trial through the real command line, router and dispatch, with fake providers.

Nothing here sets sorter_sensitive: only the fake sorter's answer does."""
import contextlib
import io
import json
from datetime import timedelta
from unittest import mock

import test_pilot as fixture
from test_ollama_workers import SHOW, calls, done
from test_pilot import PATH
from test_trial import START

from baton import cleared, cli, config, measurements, preferences, progress, router, runs, shortcuts, tools, trial

SAID = "RESULT: finished\nSUMMARY: Replaced it.\nCHECKS: none"
SORTED = dict(input=700, cached=200, output=50)  # what the fake Codex says one sorting call used


class Clearing(fixture.PilotTest):
    def setUp(self):
        super().setUp()
        self.configure(sampled_review=False)
        self.addCleanup(setattr, runs, "_next", None)

    def run_exact(self, *flags, path=PATH, old="Word 0.", new="Word 1.", local=None, **scenario):
        """What the composer starts. Returns (exit code, what it printed)."""
        runs._next = None  # each command is a process of its own
        (self.project / path).parent.mkdir(exist_ok=True)
        (self.project / path).write_text(f"{old}\n")
        exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[path], old=old, new=new))
        edit = calls(("edit_file", dict(path=path, old=old, new=new)))
        self.local[:] = [[SHOW, *(local or [edit, done("RESULT: finished")])]]
        self.scenario(**dict(dict(codex=["sort:bulk"], review=[self.score()], chat=[SAID]), **scenario))
        (self.fake / "calls.jsonl").unlink(missing_ok=True)
        args = cli.parser().parse_args(["run", "--route", "bulk", "--no-balance", trial.touches_arg([path]),
                                        shortcuts.argument(exact), *flags, "--", shortcuts.task(exact)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_run(args, self.project, config.load(self.project))
        return code, out.getvalue()

    def asked(self):
        return [c["what"] for c in runs.sorter_calls()]

    def report(self):
        report = trial.Report(config.load(self.project), compare=True)
        report.jobs([runs.Run(folder) for folder in self.runs()])
        return report

    def hosted_only(self):
        state = self.state()
        self.assertEqual((state["status"], state["route"]), ("done", "bulk"))
        self.assertEqual([a["tool"] for a in state["attempts"]], ["codex"])
        self.assertEqual([e["reason"] for e in state.get("trial_exclusions", [])], ["sensitive"] if trial.active(config.load(self.project)) else [])
        return state

    def test_an_ordinary_replacement_reaches_qwen_and_its_check_is_billed(self):
        code, said = self.run_exact(codex=["sort:hard"])  # the sorter's route is ignored
        self.assertEqual(code, 0, said)
        self.assertIn("gpt-6-luna says it isn't sensitive", said)
        state = self.state()
        self.assertEqual((state["route"], state["sensitive"], state["sorter_sensitive"]), ("bulk", False, False))
        [att] = state["attempts"]
        self.assertEqual((att["tool"], att["trial"]["task_type"], att["trial"]["judgment"]["total"]), ("ollama", "bulk", 9))
        self.assertEqual((self.project / PATH).read_text(), "Word 1.\n")
        self.assertEqual([c["tool"] for c in self.calls()], ["codex", "review"])
        self.assertEqual(self.asked(), [router.CLEARING])

        bill = measurements.hosted(state)
        self.assertEqual({k: bill["calls"]["sorter"][k] for k in SORTED}, SORTED)
        self.assertEqual((bill["calls"]["sorter"]["n"], bill["complete"]), (1, True))
        self.assertIn("routing", measurements.phases(state))
        report = self.report()
        [window] = report.results()
        graded = att["trial"]["reviewer"]["tokens"]
        whole = dict({k: SORTED[k] + graded[k] for k in SORTED}, complete=True)
        self.assertEqual((window["hosted"], window["tasks"]["bulk"]["hosted"]), (whole, whole))
        [observed] = [o for rows in report.comparison.local.values() for o in rows]
        self.assertEqual({k: observed["bill"][k] for k in SORTED}, {k: whole[k] for k in SORTED})
        titles = [s["title"] for s in progress.journey(state, "done")["steps"]]
        self.assertEqual(sum(t.startswith("Checked for sensitive work by") for t in titles), 1, titles)

    def test_sampled_grading_and_the_quick_correction_get_such_jobs(self):
        self.configure(sampled_review=True)
        self.assertEqual(self.run_exact()[0], 0)
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.configure(sampled_review=False, quick_repair=True)
        edit = calls(("edit_file", dict(path=PATH, old="Word 0.", new="Word 1.")))
        code, said = self.run_exact('--routing-policy={"mode":"auto","local_limit_seconds":60}',
                                    local=[done("RESULT: finished"), edit, done("RESULT: finished")])
        self.assertEqual(code, 0, said)
        self.assertEqual(self.event()["quick_repair"]["outcome"], "verified")

    def test_only_a_plain_no_lets_it_in(self):
        for name, answers, sensitive, tried in (
                ("sensitive", dict(codex=["sort:bulk*"]), True, 1), ("missing", dict(codex=["sort:bulk~"]), False, 1),
                ("unreadable", dict(codex=["judge:junk"], claude=["judge:junk"]), False, 2),
                ("unavailable", dict(codex=["limit"], claude=["error"]), False, 2)):
            with self.subTest(name):
                before = len(self.asked())
                code, said = self.run_exact(**answers)
                self.assertEqual(code, 0, said)
                self.assertIn("stays out of the Qwen trial", said)
                self.assertEqual(self.hosted_only()["sensitive"], sensitive)
                self.assertEqual(len(self.asked()) - before, tried)

    def test_an_answer_of_the_wrong_shape_goes_to_the_backup(self):
        bad = json.dumps(dict(route=[], sensitive=False, refuse=False)), None, SORTED
        for name, second, tool in (("backup answers", '{"route": "bulk", "sensitive": false}', "ollama"), ("neither does", bad[0], "codex")):
            with self.subTest(name), mock.patch.object(tools, "ask", side_effect=[bad, (second, None, SORTED)]):
                code, said = self.run_exact()
                self.assertEqual(code, 0, said)
                self.assertEqual([a["tool"] for a in self.state()["attempts"]], [tool])
        with mock.patch.object(tools, "ask", return_value=bad):
            self.assertIsNone(router.sort("Read a recipe", config.load(self.project))[0])

    def test_a_check_still_costs_the_trial_when_qwen_gets_nothing(self):
        for n, answer in enumerate(("sort:bulk*", "sort:bulk!"), 1):  # kept out, then refused, which leaves no run
            self.run_exact(codex=[answer])
            report = self.report()
            paid = dict({k: v * n for k, v in SORTED.items()}, complete=True)
            self.assertEqual(report.results()[0]["hosted"], paid)
            card = trial.scorecard([report])
            self.assertEqual((card["spent"], card["net"], card["rows"]), (paid, -n * sum(SORTED.values()), []))
        self.assertEqual(len(self.runs()), 1)
        cleared.clear_run(self.runs()[0])
        report = trial.Report(config.load(self.project))
        report.jobs([])
        self.assertEqual(report.results()[0]["hosted"], dict(SORTED, complete=True))  # a deleted job takes its own along

    def test_fastest_pays_for_no_answer_it_cannot_use(self):
        flag = '--routing-policy={"mode":"fastest"}'
        code, said = self.run_exact(flag)
        self.assertEqual(code, 0, said)
        self.assertIn("Fastest chose the hosted model: there aren't yet 10", said)
        state = self.state()
        self.assertEqual(([a["tool"] for a in state["attempts"]], self.asked()), (["codex"], []))
        self.assertNotIn("trial_exclusions", state)
        with mock.patch.object(preferences, "faster", return_value=("local", "it's quicker")):
            self.assertEqual(self.run_exact(flag)[0], 0)
        self.assertEqual(([a["tool"] for a in self.state()["attempts"]], self.asked()), (["ollama"], [router.CLEARING]))

    def test_a_refusal_stays_a_refusal(self):
        code, said = self.run_exact(codex=["sort:bulk!"])
        self.assertEqual((code, self.runs()), (3, []))
        self.assertIn("refused: gpt-6-luna", said)
        self.assertEqual((self.project / PATH).read_text(), "Word 0.\n")
        code, said = self.run_exact("--reviewed", codex=["sort:hard!"])  # which also says it isn't sensitive
        self.assertEqual(code, 0, said)
        self.assertIn("not refused, because you passed --reviewed", said)
        self.assertIsNone(self.hosted_only()["sorter_sensitive"])

    def test_the_sorter_reads_all_of_a_long_replacement(self):
        code, said = self.run_exact(new="Plain wording. " * 500 + "The very end.")
        self.assertEqual(code, 0, said)
        self.assertIn("The very end.", self.calls("codex")[0]["prompt"])

    def test_no_call_when_the_trial_could_not_take_it_anyway(self):
        for words in ("Reset the password.", "The payment failed."):
            with self.subTest(words):
                self.assertEqual(self.run_exact(new=words)[0], 0)
                self.assertTrue(self.hosted_only()["sensitive"])
        with self.subTest("outside the approved paths"):
            self.assertEqual(self.run_exact(path="other/a.md")[0], 0)
            self.hosted_only()
        with self.subTest("expired"):
            self.clock.return_value = START + timedelta(days=30)
            self.assertEqual(self.run_exact()[0], 0)
            self.hosted_only()
        with self.subTest("no trial"):
            self.clock.return_value = START
            self.set_config(qwen_trial=None)
            self.assertEqual(self.run_exact()[0], 0)
            self.assertIsNone(self.hosted_only()["sorter_sensitive"])
        self.assertEqual(self.asked(), [])

    def test_other_jobs_on_a_named_route_are_not_checked(self):
        args = cli.parser().parse_args(["run", "--route", "bulk", "--no-balance", "--dry-run", trial.touches_arg([PATH]),
                                        "--", f"Replace 'Word 0.' with 'Word 1.' in {PATH}"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_run(args, self.project, config.load(self.project)), 0)
        self.assertEqual(self.asked(), [])
