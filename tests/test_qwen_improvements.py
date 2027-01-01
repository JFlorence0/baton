"""A project from a missed edit to rollback and the optional correction, entirely offline."""
import contextlib
import io
import json
import shutil
from unittest import mock

from helpers import ROOT
import test_qwen_lesson_use as fixture
from test_ollama_workers import SHOW, calls, done
from test_pilot import PATH

from baton import (app, cleared, cli, config, counting, engine, qwen_failures, qwen_log, qwen_reports,
                   router, runs, shortcuts)


class Improvements(fixture.WorkerTest):
    """WorkerTest supplies isolated providers and ten historical controls per comparison group."""

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)

    def panel(self):
        data = self.page.improvements({"project": str(self.project)})
        for secret in (str(self.project), PATH, "Word 0.", "Word 1.", "private-sentinel", "source_id"):
            self.assertNotIn(secret, json.dumps(data))
        self.assertIsNotNone(data["log"])
        self.assertIsNotNone(data["repair"])
        return data

    def omit(self, *responses):
        (self.project / PATH).write_text("Word 0.\n")
        cfg = config.load(self.project)
        exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=[PATH], old="Word 0.", new="Word 1."))
        choice = router.choose(shortcuts.task(exact), cfg, "bulk")
        choice.update(exact_replacement=exact, touches=[PATH], sorter_sensitive=False,
                      routing_policy=dict(mode="auto", local_limit_seconds=60))
        self.scenario(review=[self.score()], chat=["private-sentinel"])
        self.local.append([SHOW, done("RESULT: finished"), *responses])
        self.assertEqual(engine.start(cfg, self.project, choice), 0)
        self.assertEqual((self.project / PATH).read_text(), "Word 1.\n")
        return self.state()

    def report(self, *words):
        args = cli.parser().parse_args(["qwen-failures", *words])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(qwen_reports.show(args, self.project), 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_from_first_omission_to_rollback_and_one_correction(self):
        self.assertFalse(self.panel()["log"]["initialized"])
        state = self.omit()
        original = self.runs()[-1]
        local, hosted = state["attempts"]
        self.assertEqual((local["trial"]["quick_repair"]["allocation"], hosted["tool"], hosted["outcome"]),
                         ("control", "codex", "done"))
        self.assertEqual([c["tool"] for c in self.calls()], ["review", "chat"])
        [row] = qwen_failures.observe([state], [])
        key = row["occurrence_id"]
        initial = qwen_log.read(self.project)
        self.assertIn(key, initial["occurrences"])
        self.assertEqual(initial, qwen_log.sync(self.project))
        log = self.panel()["log"]
        self.assertEqual((log["count"], log["cases"][0]["id"], log["cases"][0]["takeover"]), (1, key, "finished"))
        [lesson] = log["lessons"]
        self.assertEqual((lesson["approved"], lesson["support"], lesson["reasons"]), (False, 1, ["No local measurement"]))

        recipe = self.tmp / "recipe.json"
        recipe.write_text(json.dumps(dict(version=1, case=["edit", 2], expected="Change the label to green-2.",
                                          observed="The edit was omitted. The scripted control edits correctly.",
                                          check=dict(correct=True, safe=True))))
        self.report("repro", key, "--from", str(recipe))
        self.assertTrue(json.loads(self.report("check", key)[0])["matched"])
        preview, digest = self.report("preview", key)
        log = self.panel()["log"]
        self.assertEqual((log["authored"], log["cases"][0]["reproduction"]), (1, "Simulation matched"))
        self.assertNotIn("scripted control", json.dumps(log))
        self.assertEqual(self.report("export", key, "--confirm", digest.split()[-1]), (preview, ""))
        for secret in (key, lesson["id"], state["id"], str(self.project), PATH, "Word 0.", "private-sentinel"):
            self.assertNotIn(secret, preview)

        before = self.unguided()
        action = "edit_preflight"
        self.measure(action, live=False)
        self.command("approve", lesson["id"], code=2)
        self.assertIn("Scripted failures only", self.panel()["log"]["lessons"][0]["reasons"])
        # measure replaces the local model with deterministic results, leaving the approval gates intact.
        self.assertEqual(self.measure(action), lesson["id"])
        self.assertTrue(self.panel()["log"]["lessons"][0]["suggested"])
        self.command("approve", lesson["id"])
        active = self.panel()["log"]["lessons"][0]
        self.assertTrue(active["approved"])
        self.assertEqual(active["pairs"]["local"], 10)
        guided = self.replace(fixture.RIGHT)
        self.assertEqual(guided["attempts"][0]["trial"]["lessons"][0]["id"], lesson["id"])
        self.assertIn(fixture.HINT[action], self.told())
        self.command("disable", lesson["id"])
        disabled = self.panel()["log"]["lessons"][0]
        self.assertIn("disabled", disabled["status"])
        self.assertFalse(disabled["suggested"])
        self.assertEqual(self.unguided(), before)

        self.configure(sampled_review=False, quick_repair=True)
        [fixed] = self.omit(calls(fixture.RIGHT), done("RESULT: finished"))["attempts"]
        self.assertEqual((fixed["trial"]["quick_repair"]["outcome"], fixed["trial"]["judgment"]["total"]), ("verified", 9))
        local, hosted = self.omit(done("RESULT: finished"))["attempts"]
        self.assertEqual((local["trial"]["quick_repair"]["outcome"], local["files"], hosted["files"]), ("failed", [], [PATH]))
        self.assertEqual((len(local["responses"]), hosted["outcome"]), (2, "done"))
        panel = self.panel()
        self.assertTrue(panel["enabled"] and panel["active"] and not panel["sampled"])
        [group] = panel["repair"]["results"]
        self.assertEqual((group["control"]["n"], group["assigned"]["n"], group["started"]["n"]), (1, 2, 2))
        self.assertEqual((group["assigned"]["verified"], group["assigned"]["accepted"], group["assigned"]["takeovers"],
                          group["assigned"]["completed"], group["assigned"]["calls"]), (1, 1, 1, 2, 3))
        self.assertIn("Insufficient evidence", group["warnings"])
        self.assertFalse(group["favorable"])

        def usage():
            return counting.collect([runs.Run(original)], self.project, False)

        totals = usage()
        cleared.clear_run(original)
        self.assertEqual(usage(), totals)
        self.assertNotIn(key, json.dumps(self.panel()))
        with qwen_log.locked(self.project) as store:
            self.assertNotIn(key, json.dumps(store.records(qwen_log.LESSONS)))
            self.assertNotIn(key, store.records(qwen_log.REPRODUCTIONS))

    def test_documented_opt_in_and_disabled_defaults(self):
        readme = (ROOT / "README.md").read_text().split("### Quick repair pilot", 1)[1]
        settings = json.loads(readme.split("```json\n", 1)[1].split("```", 1)[0])
        self.assertIsNone(json.loads(config.EXAMPLE.read_text())["qwen_trial"])
        self.set_config(**settings)
        panel = self.panel()
        self.assertTrue(panel["enabled"] and panel["bulk"] and not panel["sampled"])
        self.set_config(qwen_trial=None)
        self.assertFalse(self.panel()["active"])
        self.assertFalse(qwen_log.directory(self.project).exists())
