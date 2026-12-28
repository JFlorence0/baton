"""Bad input gives one clear line, never a traceback; a missing tool is handled before a run starts."""
import json
import signal
import time

from helpers import BatonTest


class OneClearLine(BatonTest):
    def assert_one_line(self, code, out, *expected):
        self.assertEqual(code, 2, out)
        self.assertNotIn("Traceback", out)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith("baton: "), out)
        for text in expected:
            self.assertIn(text, lines[0])

    def with_config(self, **changes):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg.update(changes)
        (self.project / ".baton.json").write_text(json.dumps(cfg))
        return self.baton("run", "bulk: rename fooBar to foo_bar everywhere", "--dry-run")

    def test_missing_plan_file(self):
        self.assert_one_line(*self.baton("run", "bulk: x", "--plan", "nope.md"), "can't read the plan file 'nope.md'")

    def test_bad_refuse_pattern(self):
        self.assert_one_line(*self.with_config(refuse=[{"name": "x", "pattern": "(", "command": "y"}]),
                             "refuse rule 'x'", "pattern")

    def test_refuse_rule_missing_a_key(self):
        self.assert_one_line(*self.with_config(refuse=[{"name": "x", "pattern": "zzz"}]), "refuse rule 'x'", "command")

    def test_sorter_missing_a_plan(self):
        self.assert_one_line(*self.with_config(sorter={"first": "haiku low"}), "sorter", "backup")

    def test_routes_of_the_wrong_shape(self):
        self.assert_one_line(*self.with_config(routes=[]), "routes")
        self.assert_one_line(*self.with_config(routes={"bulk": {"use_for": "x", "first": 5, "backup": "stop", "cost": 1}}),
                             "route 'bulk'", "first")
        self.assert_one_line(*self.with_config(routes={"bulk": {"use_for": "x", "first": "haiku low", "backup": "stop",
                                                               "cost": "cheap"}}), "route 'bulk'", "cost")

    def test_other_settings_of_the_wrong_shape(self):
        self.assert_one_line(*self.with_config(test_command_pattern="(test"), "test_command_pattern")
        self.assert_one_line(*self.with_config(claude_allowed_tools="Read"), "claude_allowed_tools")

    def test_config_that_is_not_an_object(self):
        (self.project / ".baton.json").write_text("[]")
        self.assert_one_line(*self.baton("status"), ".baton.json")

    def test_a_damaged_saved_run_is_skipped(self):
        folder = self.home / "runs" / "damaged"
        folder.mkdir(parents=True)
        (folder / "state.json").write_text("{}")
        code, out = self.baton("status")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Traceback", out)

    def test_ctrl_c_before_a_worker_starts(self):
        self.scenario(codex=["slow"])
        before = signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell's background job ignores Ctrl-C, and so would baton
        self.addCleanup(signal.signal, signal.SIGINT, before)
        p = self.baton("run", "make the recipe title bigger", wait=False)
        end = time.time() + 20
        while not self.calls("codex") and time.time() < end:  # until it's choosing a route
            time.sleep(0.02)
        p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        self.assertNotIn("Traceback", out)
        self.assertEqual(out.strip().splitlines()[-1], "baton: stopped.")
        self.assertEqual(p.returncode, 130)


class MissingTool(BatonTest):
    GONE = "/nowhere/codex"

    def test_the_other_choice_runs_when_it_uses_the_installed_tool(self):
        code, out = self.baton("run", "small: add a servings label", env={"BATON_CODEX": self.GONE})
        self.assertEqual(code, 0, out)
        self.assertIn("codex isn't available", out)
        self.assertIn("using sonnet low (claude) instead", out)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["claude"])

    def test_neither_choice_can_run_stops_before_a_run_exists(self):
        code, out = self.baton("run", "art: draw the pancake card", env={"BATON_CLAUDE": "/nowhere/claude"})
        self.assertEqual(code, 2, out)
        self.assertNotIn("Traceback", out)
        self.assertIn("can't run the art route", out)
        self.assertFalse((self.home / "runs").exists())

    def test_both_tools_missing(self):
        code, out = self.baton("run", "small: add a servings label",
                               env={"BATON_CODEX": self.GONE, "BATON_CLAUDE": "/nowhere/claude"})
        self.assertEqual(code, 2, out)
        self.assertIn("can't run the small route", out)
        self.assertFalse((self.home / "runs").exists())

    def test_dry_run_says_which_choice_is_missing(self):
        code, out = self.baton("run", "small: add a servings label", "--dry-run", env={"BATON_CODEX": self.GONE})
        self.assertEqual(code, 0, out)
        self.assertIn("first:  gpt-6.2-sol medium (codex): not available", out)
        self.assertIn("backup: claude -p", out)

    def test_a_backup_that_cant_run_stops_the_run_cleanly(self):
        self.scenario(claude=["limit_midway"])
        code, out = self.baton("run", "feature: add a share button to recipes", env={"BATON_CODEX": self.GONE})
        s = self.state()
        self.assertEqual(s["status"], "limit_stopped")
        self.assertIn("codex isn't available", s["message"])
        self.assertNotIn("Traceback", out)


class Reporting(BatonTest):
    def test_codex_tokens_count_cached_input_once(self):
        self.baton("run", "small: add a servings label")
        self.assertEqual(self.state()["attempts"][0]["tokens"], {"input": 1500, "cached": 4000, "output": 400})
        code, out = self.baton("stats")
        self.assertNotRegex(out, r"(?<![\w-])-\d")  # no negative numbers in the table

    def test_dry_run_says_when_the_sorter_was_asked(self):
        self.scenario(codex=["sort:small"])
        code, out = self.baton("run", "fix the typo on the recipe screen", "--dry-run")
        self.assertIn("dry run: only the sorter was asked; no worker started.", out)
        code, out = self.baton("run", "small: fix the typo on the recipe screen", "--dry-run")
        self.assertIn("dry run: nothing started.", out)
