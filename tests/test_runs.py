"""Runs with the pretend tools: saved progress, limits, switching, checks, reading events."""
import json
import sys
import unittest
from unittest.mock import patch

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))  # the event-reading tests import baton directly


class NormalRun(BatonTest):
    def test_normal_run_saves_everything(self):
        (self.project / "AGENTS.md").write_text("Always use tabs.")
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        s = self.state()
        self.assertEqual(s["status"], "done")
        [a] = s["attempts"]
        self.assertEqual((a["tool"], a["model"], a["effort"], a["model_id"]), ("claude", "sonnet", "medium", "claude-sonnet-5-6"))
        self.assertEqual(len(a["files"]), 1)
        self.assertTrue(a["files"][0].startswith("fake_"))
        self.assertEqual(a["tokens"], {"input": 1200, "output": 300, "cached": 5000})
        folder = self.runs()[-1]
        for name in ("handoff.md", "note.md", "events.jsonl", "attempt-1.stderr"):
            self.assertTrue((folder / name).exists(), name)
        self.assertIn("Goal: the task", (folder / "handoff.md").read_text())
        self.assertLessEqual(len(out.strip().splitlines()), 11)  # one "running" line + a report under 10
        self.assertIn("models: sonnet medium [claude-sonnet-5-6]", out)
        prompt = self.calls("claude")[0]["prompt"]
        self.assertIn("Handoff note: " + str(folder / "note.md"), prompt)
        self.assertIn("Always use tabs.", prompt)  # Claude gets AGENTS.md
        self.assertNotIn(str(self.project), str(folder))  # the run folder is outside the project

    def test_workers_get_no_api_keys_and_no_bypass_flags(self):
        self.scenario(claude=["limit_midway"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        for call in self.calls():
            self.assertEqual(call["api_keys_seen"], [])
            self.assertEqual(call["baton_worker"], "1")
            joined = " ".join(call["argv"])
            self.assertNotIn("dangerously", joined)
            self.assertNotIn("bypass", joined)
        codex = self.calls("codex")[0]["argv"]
        self.assertEqual(codex[codex.index("--sandbox") + 1], "workspace-write")

    def test_every_claude_call_loads_no_mcp_servers_unless_turned_off(self):
        # The sorter falls back to haiku, the usage check runs (no Claude numbers yet), then a Claude worker.
        routes = json.loads((self.project / ".baton.json").read_text())["routes"]
        routes["feature"]["balance"] = "yes"
        self.set_config(routes=routes)

        def run():
            self.scenario(codex=["limit"], claude=["sort:feature", "ok"], check=["ok"])
            code, out = self.baton("run", "add a share button to recipes")
            self.assertEqual(code, 0, out)
            calls = self.calls()
            self.assertEqual([c["tool"] for c in calls], ["codex", "claude", "check", "claude"])
            return [c["argv"] for c in calls if c["tool"] != "codex"], calls[0]["argv"]
        claude, codex = run()
        for argv in claude:
            i = argv.index("--strict-mcp-config")
            self.assertEqual(argv[i + 1:i + 3], ["--mcp-config", '{"mcpServers":{}}'])
        self.assertNotIn("--strict-mcp-config", codex)
        self.fake.joinpath("calls.jsonl").unlink()
        self.set_config(claude_strict_mcp=False)
        claude, codex = run()
        for argv in claude:
            self.assertNotIn("--strict-mcp-config", argv)
            self.assertNotIn("--mcp-config", argv)
        self.set_config(claude_strict_mcp="no")
        code, out = self.baton("run", "add a share button to recipes", "--dry-run")
        self.assertEqual(code, 2, out)
        self.assertIn("'claude_strict_mcp' should be true or false", out)

    def test_codex_gets_claude_md_and_translation_rule(self):
        (self.project / "CLAUDE.md").write_text("Never touch the vendor folder.")
        self.set_config(translation_script="npm run translate")
        self.baton("run", "small: add a servings label")
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("Never touch the vendor folder.", prompt)
        self.assertIn("Never translate by hand", prompt)
        self.assertIn("RUN_YOURSELF: npm run translate", prompt)

    def test_refused_task_starts_nothing(self):
        self.scenario(codex=["judge:asks"])
        code, out = self.baton("run", "publish the recipe photos")
        self.assertEqual(code, 3)
        self.assertEqual(self.runs(), [])
        self.assertEqual([c["behaviour"] for c in self.calls()], ["judge:asks"])  # only the refusal check

    def test_wrong_model_mapping_warns(self):
        self.set_config(expected_claude_models={"sonnet": "claude-sonnet-9"})
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertIn("warning: sonnet ran as claude-sonnet-5-6, expected claude-sonnet-9. Update Claude Code", out)

    def test_permission_block_is_reported(self):
        self.scenario(claude=["permission"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertIn("blocked: permission denied: Bash(npm run build)", out)


class Limits(BatonTest):
    def test_limit_partway_switches_to_backup_with_handoff(self):
        self.scenario(claude=["limit_midway"], codex=["ok"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        s = self.state()
        self.assertEqual(s["status"], "done")
        self.assertEqual([a["outcome"] for a in s["attempts"]], ["limit", "done"])
        self.assertEqual(s["limits"][0]["raw"], "You've hit your limit · resets 3pm (UTC)")
        self.assertEqual(s["limits"][0]["resets"], "3pm (UTC)")
        self.assertTrue((self.home / "limits.jsonl").exists())
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("TAKING OVER", prompt)
        self.assertIn("check the current state of every file", prompt)
        self.assertIn("Done: one edit by fake claude (limit_midway)", prompt)  # the worker's note
        self.assertIn("## Files touched", prompt)  # baton's own record
        self.assertIn("handing over to gpt-6.2-sol medium", out)

    def test_claude_limit_only_in_final_result_event_switches(self):
        self.scenario(claude=["limit_in_result"], codex=["ok"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        s = self.state()
        self.assertEqual([a["outcome"] for a in s["attempts"]], ["limit", "done"])
        self.assertEqual(s["limits"][0]["raw"], "Claude AI usage limit reached|1798790400")
        self.assertRegex(s["limits"][0]["resets"], r"^\w{3} \d\d:\d\d$")  # the Unix time, read as a local time

    def test_both_plans_out_saves_and_shows_reset_times(self):
        self.scenario(claude=["limit_midway"], codex=["limit"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 1)
        s = self.state()
        self.assertEqual(s["status"], "out_of_plans")
        self.assertIn("Both plans are out. Resets: claude 3pm (UTC), codex at 6:12 PM.", out)
        self.assertIn("status: out_of_plans", (self.runs()[-1] / "handoff.md").read_text().lower())

    def test_ordinary_error_does_not_switch(self):
        self.scenario(claude=["error"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(self.state()["status"], "error")
        self.assertIn("ordinary error (not a usage limit)", out)
        self.assertEqual(self.calls("codex"), [])

    def test_overload_is_not_a_limit(self):
        self.scenario(claude=["overloaded"])
        self.baton("run", "feature: add a share button to recipes")
        s = self.state()
        self.assertEqual(s["status"], "error")
        self.assertEqual(s["limits"], [])
        self.assertEqual(self.calls("codex"), [])

    def test_stop_backup_hitting_a_limit_stops_without_switching(self):
        self.scenario(claude=["limit_midway"])
        code, out = self.baton("run", "art: draw the pancake card")
        self.assertEqual(self.state()["status"], "limit_stopped")
        self.assertIn("doesn't switch models mid-task", out)
        self.assertIn("Resets: claude 3pm (UTC)", out)
        self.assertEqual(self.calls("codex"), [])


class Decisions(BatonTest):
    def test_needs_decision_stops_and_shows_options(self):
        self.scenario(claude=["needs_decision"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 10)
        s = self.state()
        self.assertEqual(s["status"], "needs_decision")
        self.assertIn("NEEDS_DECISION: Which colour should the button be?", out)
        self.assertIn("- B: green", out)


class Checks(BatonTest):
    def test_two_failed_checks_move_up_to_opus(self):
        self.scenario(claude=["checks_fail", "checks_fail", "ok"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        s = self.state()
        self.assertEqual([(a["model"], a["outcome"]) for a in s["attempts"]],
                         [("sonnet", "checks_failed"), ("sonnet", "checks_failed"), ("opus", "done")])
        calls = self.calls("claude")
        self.assertIn("--resume", calls[1]["argv"])          # the retry continues the same session
        self.assertNotIn("--resume", calls[2]["argv"])       # opus starts fresh, from the handoff
        self.assertIn("TAKING OVER", calls[2]["prompt"])
        self.assertIn("moving up to opus medium", out)

    def test_route_without_escalation_stops_after_two_failures(self):
        self.scenario(codex=["cause_not_found"])
        code, out = self.baton("run", "small: fix the flaky cooking timer")
        s = self.state()
        self.assertEqual(s["status"], "checks_failed")
        self.assertEqual([a["detail"] for a in s["attempts"]], ["the worker couldn't find the cause"] * 2)

    def test_failing_midway_then_passing_is_fine(self):
        self.scenario(claude=["fail_then_pass"])
        self.baton("run", "feature: add a share button to recipes")
        s = self.state()
        self.assertEqual(s["status"], "done")
        self.assertEqual(len(s["attempts"]), 1)

    def test_already_failing_tests_are_reported_not_counted(self):
        self.scenario(claude=["preexisting"])
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(self.state()["status"], "done")
        self.assertIn("already failing before the run (not counted): npm test -- fake.test.ts", out)


class TestsTheSandboxStops(BatonTest):
    """Codex can't reach local services like a database: those tests are listed, never passed or failed."""
    DB = "cd api && pytest tests/test_recipe_search.py"

    def test_codex_lists_the_database_test_and_never_calls_it_passed(self):
        self.scenario(codex=[{"do": "ok", "db": "blocked", "says_not_run": True}])
        code, out = self.baton("run", "small: recipe search returns deleted recipes")
        self.assertEqual(code, 0)
        self.assertIn("· done · 1 test(s) NOT run", out)
        self.assertIn("tests: last run passed: npm test -- fake.test.ts", out)
        self.assertIn(f"NOT run here, run these yourself: {self.DB}", out)
        self.assertNotIn(f"passed: {self.DB}", out)
        handoff = (self.runs()[-1] / "handoff.md").read_text()
        self.assertIn(f"`/bin/zsh -lc '{self.DB}'` → NOT RUN (the sandbox stopped it)", handoff)
        self.assertIn(f"## Tests not run yet", handoff)

    def test_a_blocked_last_test_is_not_a_failure_or_a_pass(self):
        # No closing lines, and the last test run is the one the sandbox stopped.
        self.scenario(codex=[{"do": "ok", "db": "blocked", "db_last": True, "silent": True}])
        code, out = self.baton("run", "small: recipe search returns deleted recipes")
        self.assertEqual(self.state()["status"], "done")
        self.assertEqual(len(self.calls("codex")), 1)  # no retry, no move up
        self.assertIn(f"NOT run here, run these yourself: {self.DB}", out)  # unwrapped from zsh -lc
        self.assertIn("tests: last run passed: npm test -- fake.test.ts", out)
        self.assertNotIn("blocked: sandbox blocked", out)  # listed once, as not run

    def test_a_later_worker_that_runs_it_clears_it(self):
        self.scenario(codex=[{"do": "limit_midway", "db": "blocked"}], claude=[{"do": "ok", "db": "pass"}])
        code, out = self.baton("run", "small: recipe search returns deleted recipes")
        self.assertEqual(self.state()["status"], "done")
        self.assertNotIn("NOT run", out)
        takeover = self.calls("claude")[0]["prompt"]
        self.assertIn(f"- `{self.DB}`", takeover)  # the handoff told Claude which tests still need running

    def test_codex_prompt_names_what_it_cant_run(self):
        self.set_config(codex_cant_run="tests that need the local database (pytest tests/db)")
        self.scenario(codex=["ok"], claude=["ok"])
        self.baton("run", "small: fix the recipe search query")
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("no network, not even localhost", prompt)
        self.assertIn("These can't run here, so don't try them: tests that need the local database", prompt)
        self.assertIn("NOT_RUN:", prompt)
        self.baton("run", "feature: fix the recipe search query")
        self.assertNotIn("not even localhost", self.calls("claude")[0]["prompt"])

    def test_claude_test_output_saying_permission_denied_still_fails(self):
        from baton.workers import ClaudeEvents
        att = {"files": [], "tests": [], "messages": [], "errors": [], "blocked": [], "actions": [], "model": "sonnet",
               "tokens": {"input": 0, "output": 0, "cached": 0}}
        ev = ClaudeEvents(att, "/p", "/runs/1", {"test_command_pattern": "\\b(test)\\b"})
        ev.feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash",
                                                               "input": {"command": "npm test"}}]}})
        ev.feed({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "is_error": True,
                                                          "content": "EACCES: permission denied, open 'x'"}]}})
        self.assertTrue(att["tests"][0]["failed"])
        self.assertNotIn("blocked", att["tests"][0])


class ShortTestReport(BatonTest):
    REQUESTED = "./check backend-test seo_pages"
    INSPECTION = "/bin/zsh -lc 'grep -n backend-test ./check'"

    def setUp(self):
        super().setUp()
        from baton import config, runs, workers

        self.cfg = config.load(self.project)
        with patch("baton.runs.home", return_value=self.home):
            self.job = runs.Run.create(self.project, f"Run `{self.REQUESTED}`", "small", "standalone test")
        self.att = {"tool": "codex", "model": "gpt-6.2-sol", "effort": "medium", "files": [], "tests": [],
                    "messages": [], "errors": [], "blocked": [], "actions": []}
        self.job.state["attempts"].append(self.att)
        self.events = workers.CodexEvents(self.att, self.project, self.job.dir, self.cfg)

    def test_inspection_and_unrun_test_on_a_saved_job_with_a_missing_prerequisite(self):
        from baton import prompts, runs, watch, workers

        prompt = prompts.worker(self.job, {"tool": "codex"}, self.cfg)
        self.assertIn("Use both MISSING and NOT_RUN", prompt)
        self.assertIn("Copy the requested command verbatim", prompt)
        self.events.ran(self.INSPECTION, False, "48: backend-test)")
        self.assertEqual([t["command"] for t in self.att["tests"]], [self.INSPECTION])
        self.att["messages"].append("RESULT: not finished: database access is unavailable\nCHECKS: none\n"
                                    f"MISSING: throwaway PostgreSQL access\nNOT_RUN: `{self.REQUESTED}`")
        workers.judge(self.att, 0, "", self.cfg)
        self.assertEqual(self.att["outcome"], "missing")
        self.job.state.update(status="not_finished", missing=self.att["missing"], message=self.att["detail"])
        self.job.write_state()
        report = watch.report(runs.Run(self.job.dir))
        self.assertNotIn("tests: last run", report)
        self.assertIn(f"NOT run here, run these yourself: {self.REQUESTED}\n", report)
        self.assertIn("throwaway PostgreSQL access", report)

    def test_blocked_source_search_is_not_a_test_to_run(self):
        from baton import engine, workers

        search = 'cat tests/test_pilot.py; rg "pytest|unittest|sandbox" tests'
        actual = 'python3 -m unittest discover -s tests -p "test_pilot.py"'
        for line in (search, actual, "cd api && pytest tests/test_search.py"):
            self.events.ran(f"/bin/zsh -lc '{line}'", True, "sandbox: operation not permitted")
        self.att["messages"].append(f"CHECKS: none\nNOT_RUN: {self.INSPECTION}\nNOT_RUN: `{actual}`\nNOT_RUN: npm run e2e")
        workers.judge(self.att, 0, "", self.cfg)
        self.assertEqual(self.att["not_run"], [actual, "npm run e2e", "cd api && pytest tests/test_search.py"])
        self.assertIn("NOT run here, run these yourself: " + " ; ".join(self.att["not_run"]) + "\n", engine.report(self.job))

    def test_project_runner_survives_without_any_observed_commands(self):
        from baton import engine, workers

        self.cfg["test_command_pattern"] = "verify-recipe"
        self.att["messages"].append("NOT_RUN: ./verify-recipe db\nNOT_RUN: cat ./verify-recipe")
        workers.judge(self.att, 0, "", self.cfg)
        self.assertEqual(self.att["not_run"], ["./verify-recipe db"])
        self.assertIn("NOT run here, run these yourself: ./verify-recipe db\n", engine.report(self.job, self.cfg))

    def test_genuine_wrapped_test_keeps_its_result_after_a_script_inspection(self):
        from baton import engine, testruns

        command = "./check backend-test-no-db sokal-site blog"
        wrapped = f"/bin/zsh -lc '{command}'"
        for output, result in (("1 passed in 0.10s", "passed"), ("1 failed in 0.10s", "FAILED")):
            with self.subTest(result=result):
                self.att["tests"].clear()
                self.events.ran(wrapped, False, output)
                del self.att["tests"][0]["found"]  # older saved attempts only had the output tail
                self.events.ran(self.INSPECTION, False, "48: backend-test)")
                self.assertIn(f"tests: last run {result}: {command}\n", engine.report(self.job))
                self.assertEqual(testruns.result(self.job, self.cfg["test_command_pattern"])["state"], result.lower())


class EventReading(unittest.TestCase):
    def codex(self):
        from baton.workers import CodexEvents
        att = {"files": [], "tests": [], "messages": [], "errors": [], "blocked": [], "actions": [],
               "tokens": {"input": 0, "output": 0, "cached": 0}}
        return att, CodexEvents(att, "/p", "/runs/1", {"test_command_pattern": "\\b(test|unittest)\\b"})

    def test_note_text_in_a_heredoc_is_not_a_test_run(self):
        att, ev = self.codex()
        note = "cat > /runs/1/note.md <<'EOF'\nTests to run\npython3 -m unittest test_calc\nEOF\ncat calc.py"
        ev.feed({"type": "item.completed", "item": {"type": "command_execution", "command": note, "exit_code": 1}})
        self.assertEqual(att["tests"], [])
        both = "cat > /runs/1/note.md <<'EOF'\nDone\nEOF\npython3 -m unittest test_calc"
        ev.feed({"type": "item.completed", "item": {"type": "command_execution", "command": both, "exit_code": 0}})
        self.assertEqual(len(att["tests"]), 1)

    def test_files_written_by_shell_commands_are_tracked(self):
        att, ev = self.codex()
        cmd = ("cat > test_stock.py <<'EOF'\nimport unittest\nEOF\ncat >> README.md <<'EOF'\n## Usage\nEOF\n"
               "sed -i '' 's/a/b/' cli.py && echo hi 2>/dev/null > /dev/null && cat > /runs/1/note.md <<'EOF'\nx\nEOF\n"
               "python3 -m unittest test_stock")
        ev.feed({"type": "item.completed", "item": {"type": "command_execution", "command": cmd, "exit_code": 0}})
        self.assertEqual(att["files"], ["test_stock.py", "README.md", "cli.py"])
        self.assertFalse(att["tests"][-1]["before_edits"])

    def test_shell_file_checks_are_not_test_runs(self):
        att, ev = self.codex()
        for cmd, counts in (("git diff --check && test ! -e stock.json", False), ("test -f a.txt", False),
                            ("npm test -- fake.test.ts", True), ("python3 -m unittest test_calc", True)):
            before = len(att["tests"])
            ev.feed({"type": "item.completed", "item": {"type": "command_execution", "command": cmd, "exit_code": 0}})
            self.assertEqual(len(att["tests"]) - before, int(counts), cmd)

    def test_run_folder_files_are_not_project_files(self):
        att, ev = self.codex()
        ev.feed({"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                 "changes": [{"path": "/runs/1/note.md"}, {"path": "/p/calc.py"}]}})
        self.assertEqual(att["files"], ["calc.py"])


class Parallel(BatonTest):
    def test_two_parallel_runs_keep_their_own_files(self):
        self.scenario(claude=["slow"])
        a = self.baton("run", "feature: first task", wait=False)
        import time
        time.sleep(0.4)
        b = self.baton("run", "feature: second task", wait=False)
        out_a, out_b = a.communicate(timeout=60)[0], b.communicate(timeout=60)[0]
        self.assertEqual((a.returncode, b.returncode), (0, 0), out_a + out_b)
        states = [self.state(0), self.state(1)]
        self.assertNotEqual(states[0]["id"], states[1]["id"])
        files = [s["attempts"][0]["files"] for s in states]
        self.assertEqual(len(files[0]), 1)
        self.assertEqual(len(files[1]), 1)
        self.assertNotEqual(files[0], files[1])
        self.assertIn("is also active in this project; carrying on.", out_b)


if __name__ == "__main__":
    unittest.main()
