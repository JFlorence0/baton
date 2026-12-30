"""Task text never passes through shell quoting, answers are never taken for run IDs,
model names are checked, and everything baton saves is private to you."""
import json
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import config, tools  # noqa: E402

# Shell syntax that would run, or break the quoting, if the text went through a shell.
TRICKY = ("add $(touch PWNED_SUBST) and `touch PWNED_TICKS` to recipes,\n"
          "with \"double\" and 'single' quotes, $HOME, a \\ backslash\n"
          "and a second line")


class TaskTextOnStdin(BatonTest):
    def assert_nothing_ran(self):
        for folder in (self.project, self.tmp):
            self.assertEqual(sorted(p.name for p in folder.glob("PWNED*")), [])

    def test_run_reads_the_task_from_stdin_exactly(self):
        code, out = self.shell(f"baton run - <<'BATON_TASK'\nfeature: {TRICKY}\nBATON_TASK\n")
        self.assertEqual(code, 0, out)
        self.assert_nothing_ran()
        self.assertEqual(self.state()["task"], TRICKY)
        self.assertIn(TRICKY, self.calls("claude")[0]["prompt"])

    def test_background_run_keeps_the_task_exactly(self):
        code, out = self.shell(f"baton run - --background <<'BATON_TASK'\nfeature: {TRICKY}\nBATON_TASK\n")
        self.assertEqual(code, 0, out)
        code, out = self.baton("wait")
        self.assertEqual(code, 0, out)
        self.assert_nothing_ran()
        self.assertEqual(self.state()["task"], TRICKY)

    def test_a_task_of_several_lines_is_one_row_in_status(self):
        self.baton("run", "-", stdin="feature: show the servings\non each recipe card\n")
        code, out = self.baton("status")
        self.assertEqual(len(out.strip().splitlines()), 1, out)
        self.assertIn("show the servings on each recipe card", out)

    def test_a_task_starting_with_a_dash_is_text_not_a_flag(self):
        code, out = self.baton("run", "-", stdin="feature: --dry-run is broken in the recipe importer\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["task"], "--dry-run is broken in the recipe importer")

    def test_continue_reads_the_answer_from_stdin_exactly(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.baton("run", "feature: add a share button to recipes")
        run_id = self.state()["id"]
        answer = "B, but $(touch PWNED_ANSWER) and `touch PWNED_TICKS`\nalso \"keep\" the 'old' one"
        code, out = self.shell(f"baton continue {run_id} - <<'BATON_ANSWER'\n{answer}\nBATON_ANSWER\n")
        self.assertEqual(code, 0, out)
        self.assert_nothing_ran()
        self.assertIn(f"The user's decision: {answer}\n", self.calls("claude")[1]["prompt"])

    def test_empty_stdin_is_a_clear_error(self):
        code, out = self.baton("run", "-", stdin="  \n")
        self.assertEqual(code, 2)
        self.assertEqual(out.strip(), "baton: the task on stdin was empty.")

    def test_skills_never_put_task_text_in_shell_quotes(self):
        from helpers import ROOT
        for tool in ("claude", "codex"):
            text = (ROOT / "skills" / tool / "baton" / "SKILL.md").read_text()
            self.assertNotIn('baton run "', text, tool)
            self.assertNotIn('"<their answer>"', text, tool)
            self.assertIn("baton run - --background <<'BATON_TASK'", text, tool)
            self.assertIn("- --background <<'BATON_ANSWER'", text, tool)


class AnswersAreNotRunIds(BatonTest):
    def setUp(self):
        super().setUp()
        # Steps are counted across runs: each run below stops for a decision, then answers finish.
        self.scenario(claude=["needs_decision", "needs_decision", "ok"])

    def waiting_run(self, run_id=None, project=None):
        env = {"BATON_RUN_ID": run_id} if run_id else None
        self.baton("run", "feature: add a share button to recipes", env=env, cwd=project)

    def test_a_short_answer_that_ends_like_a_run_id_is_an_answer(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.waiting_run("20261222-120000-ab12")
        code, out = self.baton("continue", "2")
        self.assertEqual(code, 0, out)
        self.assertIn("The user's decision: 2\n", self.calls("claude")[1]["prompt"])

    def test_a_short_prefix_is_an_answer(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.waiting_run("20261222-120000-ab12")
        code, out = self.baton("continue", "20261")
        self.assertIn("The user's decision: 20261\n", self.calls("claude")[1]["prompt"])

    def test_a_full_id_or_a_unique_prefix_of_six_picks_the_run(self):
        self.waiting_run("20261222-120000-ab12")
        self.waiting_run("20261222-130000-cd34")
        code, out = self.baton("continue", "20261222-12", "A: blue")
        self.assertEqual(code, 0, out)
        self.assertEqual([self.state(0)["status"], self.state(1)["status"]], ["done", "needs_decision"])
        code, out = self.baton("continue", "20261222-130000-cd34", "B: green")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state(1)["status"], "done")

    def test_an_ambiguous_prefix_is_an_answer(self):
        self.waiting_run("20261222-120000-ab12")
        self.waiting_run("20261222-130000-cd34")
        code, out = self.baton("continue", "202612")
        self.assertIn("The user's decision: 202612\n", self.calls("claude")[2]["prompt"])
        self.assertEqual(self.state(0)["status"], "needs_decision")  # the older run is untouched

    def test_a_run_from_another_project_is_never_picked(self):
        other = self.tmp / "other"
        (other / ".git").mkdir(parents=True)
        (other / ".baton.json").write_text((self.project / ".baton.json").read_text())
        self.waiting_run("20261222-110000-ee99", project=other)
        self.waiting_run("20261222-120000-ab12")
        code, out = self.baton("continue", "20261222-110000-ee99")
        self.assertIn("The user's decision: 20261222-110000-ee99\n", self.calls("claude")[2]["prompt"])
        self.assertEqual(self.state(0)["status"], "needs_decision")  # the other project's run


class ModelNames(BatonTest):
    def route_first(self, text):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg["routes"]["bulk"]["first"] = text
        (self.project / ".baton.json").write_text(json.dumps(cfg))
        return self.baton("run", "bulk: rename fooBar to foo_bar everywhere", "--dry-run")

    def test_a_flag_is_never_a_model(self):
        code, out = self.route_first("--dangerously-skip-permissions low")
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", out)
        self.assertIn("isn't a model name", out)
        self.assertNotIn("codex exec", out)

    def test_a_typo_is_rejected_with_the_closest_match(self):
        code, out = self.route_first("sonet low")
        self.assertEqual(code, 2)
        self.assertIn("did you mean 'sonnet'?", out)
        code, out = self.route_first("gpt6-luna medium")
        self.assertIn("did you mean 'gpt-6-luna'?", out)

    def test_aliases_and_full_names_are_accepted(self):
        for text, tool in (("haiku low", "claude"), ("claude-haiku-5-5 low", "claude"), ("gpt-6-luna low", "codex")):
            code, out = self.route_first(text)
            self.assertEqual(code, 0, out)
            self.assertIn(f"({tool})", out.splitlines()[0])


class ClosedToWorkers(unittest.TestCase):
    """That Claude obeys these rules has to be tried with the real one. Here: that they're passed, whatever a config says."""
    def denied(self, cfg, **kind):
        with mock.patch.dict(os.environ, BATON_HOME="/nowhere/me/.baton", BATON_CLAUDE="/bin/echo"):
            cmd = tools.worker_command(config.plan("sonnet medium", cfg), "/nowhere/recipes", "/nowhere/me/.baton/runs/abc", cfg, **kind)
        rules = cmd[cmd.index("--disallowedTools") + 1:]
        return rules[:next((n for n, r in enumerate(rules) if r.startswith("--")), len(rules))]

    def test_every_claude_worker_is_denied_your_commands_terminals_and_sign_in_key(self):
        cfg = config.load("/nowhere")
        home = os.path.realpath("/nowhere/me/.baton")
        wanted = {f"{tool}(/{home}/{what})" for tool in ("Read", "Edit") for what in ("commands.json", "terminals/**", "app/**")}
        self.assertTrue(all(w.split("(")[1].startswith("//") for w in wanted))
        for kind in ({}, {"plan_only": True}, {"session": "abc"}):
            self.assertLessEqual(wanted, set(self.denied(cfg, **kind)), kind)
            self.assertFalse([r for r in self.denied(cfg, **kind) if "/runs" in r], kind)  # a run's own folder stays open
        self.assertLessEqual(wanted, set(self.denied(dict(cfg, claude_denied_tools=[]))))


class PrivateHome(BatonTest):
    def modes(self):
        return {str(p.relative_to(self.home)): stat.S_IMODE(p.stat().st_mode) for p in [self.home, *self.home.rglob("*")]}

    def test_everything_saved_is_private_and_project_files_are_not(self):
        old = os.umask(0o022)
        try:
            self.scenario(claude=["limit_midway"], codex=["ok"])
            self.baton("run", "feature: add a share button to recipes", "--background")
            self.baton("wait")
        finally:
            os.umask(old)
        modes = self.modes()
        self.assertTrue(any(name.endswith("note.md") for name in modes))         # written by the worker
        self.assertTrue(any(name.startswith("jobs/") for name in modes))
        self.assertIn("limits.jsonl", modes)
        wrong = {name: oct(m) for name, m in modes.items()
                 if m != (0o700 if (self.home / name).is_dir() or name == "." else 0o600)}
        self.assertEqual(wrong, {})
        made = [p for p in self.project.iterdir() if p.name.startswith("fake_")]
        self.assertEqual(stat.S_IMODE(made[0].stat().st_mode), 0o644)  # workers keep your usual umask

    def test_existing_files_are_made_private(self):
        folder = self.home / "runs" / "old"
        folder.mkdir(parents=True)
        (folder / "state.json").write_text("{}")
        for p in (self.home, self.home / "runs", folder):
            p.chmod(0o755)
        (folder / "state.json").chmod(0o644)
        self.baton("status")
        self.assertEqual(set(self.modes().values()), {0o700, 0o600})
