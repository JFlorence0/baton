"""Route choice, refusals, dry runs and config checks."""
import json
import unittest

from helpers import BatonTest


class Routing(BatonTest):
    def test_route_name_at_start_wins_and_skips_the_sorter(self):
        code, out = self.baton("run", "bulk: rename fooBar to foo_bar everywhere", "--route", "hard", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("baton → bulk: gpt-6-luna medium (codex), backup haiku medium (claude)", out)
        self.assertIn("named at the start", out)
        self.assertEqual(self.calls(), [])

    def test_route_flag_skips_the_sorter(self):
        code, out = self.baton("run", "add a shopping list export button", "--route", "feature", "--dry-run")
        self.assertIn("baton → feature: sonnet medium (claude)", out)
        self.assertIn("passed with --route", out)
        self.assertEqual(self.calls(), [])

    def test_unknown_route_flag_is_an_error(self):
        code, out = self.baton("run", "x", "--route", "nope", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("no route called 'nope'", out)

    def test_sorter_picks_the_route(self):
        self.scenario(codex=["sort:small"])
        code, out = self.baton("run", "fix the typo on the recipe screen", "--dry-run")
        self.assertIn("baton → small:", out)
        self.assertIn("gpt-6-luna: the fake sorter said so", out)
        [call] = self.calls()
        self.assertIn("--sandbox", call["argv"])
        self.assertEqual(call["argv"][call["argv"].index("--sandbox") + 1], "read-only")
        self.assertIn("fix the typo", call["prompt"])

    def test_unsure_and_ordinary_takes_the_cheaper_route(self):
        self.scenario(codex=["sort:feature?small"])
        code, out = self.baton("run", "make the recipe title bigger", "--dry-run")
        self.assertIn("baton → small:", out)
        self.assertIn("unsure between feature and small, took the cheaper one", out)

    def test_unsure_and_sync_takes_the_stronger_route(self):
        self.scenario(codex=["sort:small?hard"])
        code, out = self.baton("run", "shopping list sync skips some items", "--dry-run")
        self.assertIn("baton → hard:", out)
        self.assertIn("took hard since it touches sign-in, payments, privacy, sync or stored data", out)

    def test_sorter_limit_falls_back_to_haiku(self):
        self.scenario(codex=["limit"], claude=["sort:bulk"])
        code, out = self.baton("run", "rename a function", "--dry-run")
        self.assertIn("baton → bulk:", out)
        self.assertIn("haiku: the fake sorter said so", out)
        self.assertEqual([c["tool"] for c in self.calls()], ["codex", "claude"])

    def test_both_sorters_out_uses_safe_defaults(self):
        self.scenario(codex=["limit"], claude=["error"])
        code, out = self.baton("run", "fix the recipe app's login token refresh", "--dry-run")
        self.assertIn("baton → hard:", out)
        self.assertIn("sorter unavailable (gpt-6-luna: usage limit; haiku:", out)
        code, out = self.baton("run", "change the shopping list footer text", "--dry-run")
        self.assertIn("baton → small:", out)

    def test_sorter_calls_get_no_api_keys(self):
        self.scenario(codex=["limit"], claude=["sort:small"])
        self.baton("run", "fix a thing", "--dry-run")
        for call in self.calls():
            self.assertEqual(call["api_keys_seen"], [], call["tool"])
            self.assertEqual(call["baton_worker"], "1")


class Refusals(BatonTest):
    """The basics. test_refusals.py has the full set: asking versus mentioning, --reviewed, the sorter down."""
    def test_project_rule_shows_the_project_command(self):
        self.scenario(codex=["judge:asks"])
        code, out = self.baton("run", "publish the recipe photos", "--dry-run")
        self.assertEqual(code, 3)
        self.assertIn("refused", out)
        self.assertIn("cd app && npm run photos:publish", out)
        self.assertEqual([c["behaviour"] for c in self.calls()], ["judge:asks"])  # only the refusal check

    def test_generic_rule_applies_even_with_a_route_name(self):
        self.scenario(codex=["judge:asks"])
        code, out = self.baton("run", "small: fix the recipe banner and then deploy", "--dry-run")
        self.assertEqual(code, 3)
        self.assertIn('deploy: "deploy"', out)

    def test_mentioning_publish_is_not_refused(self):
        self.scenario(codex=["judge:mention"])  # "publish" matches anywhere now; the sorter lets a mention through
        code, out = self.baton("run", "add a publish date to recipes", "--route", "feature", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn('baton → allowed: it matched publish/upload ("publish")', out)


class DryRun(BatonTest):
    def test_shows_both_commands_and_escalation_without_running(self):
        code, out = self.baton("run", "feature: add a share sheet for recipes", "--dry-run")
        self.assertIn("first:  claude -p --output-format stream-json --verbose --model sonnet --effort medium", out)
        self.assertIn("--permission-mode acceptEdits", out)
        self.assertIn("backup: codex exec --json --model gpt-6.2-sol --effort medium", out)
        self.assertIn("--sandbox workspace-write", out)
        self.assertIn("after 2 failed checks: opus medium (claude)", out)
        self.assertNotIn("dangerously", out)
        self.assertNotIn("bypass", out)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.home.exists(), "a dry run must not create run folders")

    def test_art_backup_is_stop(self):
        code, out = self.baton("run", "art: draw the pancake card", "--dry-run")
        self.assertIn("backup stop and ask you", out)
        self.assertNotIn("backup:", out)


class Config(BatonTest):
    def test_bad_effort_is_reported(self):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg["routes"]["bulk"]["first"] = "gpt-6-luna turbo"
        (self.project / ".baton.json").write_text(json.dumps(cfg))
        code, out = self.baton("run", "x", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("'gpt-6-luna turbo': effort must be one of", out)

    def test_workers_cannot_start_baton(self):
        import subprocess
        import sys
        from helpers import BATON
        env = self.env()
        env["BATON_WORKER"] = "1"
        p = subprocess.run([sys.executable, str(BATON), "status"], cwd=self.project, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn("workers can't start baton", p.stdout)


if __name__ == "__main__":
    unittest.main()
