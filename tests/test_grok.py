"""Grok as a worker: its command and sign-in, how its turns are judged, its two kinds of limit, one at a time."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import FAKES, ROOT, BatonTest

sys.path[:0] = [str(ROOT), str(FAKES)]
from baton import limits  # noqa: E402
from fake_tool import GROK_KEYS, GROK_LIMIT, GROK_TOO_MANY  # noqa: E402

ON_GROK = {"use_for": "scoped fixes", "first": "grok-4.7 medium", "backup": "sonnet low", "cost": 2}
# The same errors as Grok's log words them: this one is a used-up plan although it says 429 Too Many Requests.
USED_UP_IN_LOG = ("API error (status 429 Too Many Requests): subscription:free-usage-exhausted: You've used all the included free "
                  "usage for model grok-4.7 for now. Usage resets over a rolling 24-hour window")
OUT_OF_CREDITS = ('Internal error: {\n  "message": "API error (status 402 Payment Required): personal-team-blocked:spending-limit: '
                  'You have run out of credits or need a Grok subscription.",\n  "http_status": 402\n}')
TOO_QUICKLY = ("Some resource has been exhausted: You are sending requests too quickly. Please slow down, or upgrade to a Grok "
               "subscription for higher limits: https://grok.com/supergrok")


class GrokTest(BatonTest):
    def setUp(self):
        super().setUp()
        self.route(ON_GROK)

    def route(self, small):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg["routes"]["small"] = small
        (self.project / ".baton.json").write_text(json.dumps(cfg))

    def go(self, *steps, claude=("ok",), codex=("ok",), **kw):
        self.scenario(grok=list(steps), claude=list(claude), codex=list(codex))
        return self.baton("run", "fix it", "--route", "small", **kw)

    def outcomes(self, i=-1):
        return [(a["tool"], a["outcome"]) for a in self.state(i)["attempts"]]

    def limit_log(self):
        log = self.home / "limits.jsonl"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


class Worker(GrokTest):
    def test_a_normal_run(self):
        code, out = self.go({"do": "ok", "note": "Decisions: keep the old name\n"})
        self.assertEqual(code, 0, out)
        self.assertIn("grok-4.7 medium [grok-4.7]", out)
        self.assertIn("tests: last run passed: npm test", out)
        att = self.state()["attempts"][0]
        self.assertEqual(att["tokens"], {"input": 1100, "cached": 3000, "output": 200})
        self.assertEqual(len(att["files"]), 1)  # the handoff note isn't a project file
        self.assertIn("keep the old name", (self.runs()[0] / "note.md").read_text())
        self.assertFalse(Path(self.state()["grok_note_dir"]).exists())

    def test_command_and_environment(self):
        keys = {k: "secret" for k in GROK_KEYS}
        self.go("ok", env=keys)
        call = self.calls("grok")[0]
        argv = " ".join(call["argv"])
        for part in ("-p -", "--output-format streaming-messages-json", "-m grok-4.7", "--effort medium", "--permission-mode dontAsk",
                     "--sandbox workspace", "--no-auto-update", "--disable-web-search", "--no-subagents", "--no-plan",
                     "--allow Bash(pytest) --allow Bash(pytest *)", "--allow Edit", "--allow Write"):
            self.assertIn(part, argv)
        self.assertNotIn("add-dir", argv)
        self.assertEqual((call["api_keys_seen"], call["grok_keys_seen"], call["baton_worker"]), ([], [], "1"))
        self.assertEqual(call["grok_env"]["GROK_DISABLE_API_KEY_AUTH"], "1")
        for off in ("MEMORY", "WORKFLOWS", "MANAGED_MCPS_ENABLED", "CLAUDE_SKILLS_ENABLED", "CURSOR_HOOKS_ENABLED"):
            self.assertEqual(call["grok_env"]["GROK_" + off], "0")
        self.assertIn("ends your turn", call["prompt"])
        self.assertIn("/tmp/baton-note-", call["prompt"])

    def test_a_claude_worker_keeps_the_environment_it_had(self):
        self.scenario(claude=["ok"])
        self.baton("run", "x", "--route", "feature", "--no-balance", env={"XAI_API_KEY": "for the project's tests"})
        call = self.calls("claude")[-1]
        self.assertEqual((call["grok_keys_seen"], call["grok_env"]), (["XAI_API_KEY"], {}))

    def test_stops_unless_the_first_event_says_oauth(self):
        code, out = self.go("not_oauth")
        self.assertEqual(code, 1, out)
        self.assertIn("it said 'user', not 'oauth'", out)
        self.assertIn("grok login", out)
        self.assertEqual(self.outcomes(), [("grok", "error")])
        self.assertEqual(self.state()["attempts"][0]["files"], [])
        self.assertEqual(list(self.project.glob("fake_*")), [])  # stopped before it did anything
        self.assertEqual(self.calls("claude"), [])

    def test_the_real_exit_code_decides(self):
        """Grok marks a failing test run as a success; with no CHECKS line only the exit code shows it failed."""
        code, out = self.go({"do": "checks_fail", "silent": True})
        self.assertEqual(self.outcomes(), [("grok", "checks_failed")] * 2, out)
        self.assertTrue(self.state()["attempts"][0]["tests"][0]["failed"])

    def test_a_cancelled_turn_is_never_done(self):
        code, out = self.go("cancelled")
        self.assertEqual((code, self.outcomes()), (1, [("grok", "error")]), out)
        self.assertIn("cancelled before it finished", out)

    def test_project_rules_are_handed_over_once(self):
        (self.project / "AGENTS.md").write_text("Use tabs.")
        (self.project / "CLAUDE.md").write_text("Use tabs.")
        self.go("ok")
        (self.project / "CLAUDE.md").write_text("Say colour.")
        self.go("ok")
        first, second = [c["prompt"] for c in self.calls("grok")[:2]]
        self.assertEqual(first.count("Use tabs."), 1)
        self.assertTrue("Use tabs." in second and "Say colour." in second)

    def test_config(self):
        for change, says in (({"sorter": {"first": "grok-4.7 low", "backup": "haiku low"}}, "Grok can't be the sorter"),
                             ({"routes": {"small": dict(ON_GROK, first="grok-4.7 max")}, "default_route": "small", "sensitive_route": "small"},
                              "effort must be one of high, low, medium, xhigh")):
            before = (self.project / ".baton.json").read_text()
            self.set_config(**change)
            code, out = self.baton("run", "x")
            self.assertEqual(code, 2)
            self.assertIn(says, out)
            (self.project / ".baton.json").write_text(before)

    def test_looking_around_is_counted(self):
        self.go("ok")
        self.assertIn("looking around: 0 searches, 0 files read before its first edit", self.baton("show", self.state()["id"])[1])


class Refusals(GrokTest):
    def test_told_once_then_carries_on_in_the_same_session(self):
        code, out = self.go("refused", "ok")
        self.assertEqual((code, self.outcomes()), (0, [("grok", "refused_command"), ("grok", "done")]), out)
        first, second = self.calls("grok")
        self.assertIn("it was not run: Execute `npm run build`", second["prompt"])
        self.assertEqual(second["argv"][-2:], ["-r", self.state()["attempts"][0]["session"]])
        self.assertIn("permission denied: Execute `npm run build`", out)
        self.assertNotIn("npm run build", json.dumps(self.state()["attempts"][0]["actions"]))  # it never ran

    def test_a_second_refusal_is_not_finished(self):
        self.route(dict(ON_GROK, cost=9))  # nothing stronger to move up to
        code, out = self.go("refused", "refused")
        self.assertEqual((code, self.state()["status"], len(self.calls("grok"))), (1, "not_finished", 2), out)
        self.assertIn("a second time", out)

    def test_words_in_a_refused_command_are_not_a_limit(self):
        self.go({"do": "refused", "command": "echo too many requests, usage limit reached"}, "ok")
        self.assertEqual(self.outcomes(), [("grok", "refused_command"), ("grok", "done")])


    def test_a_refusal_that_stderr_does_not_name(self):
        code, out = self.go({"do": "refused", "quiet": True}, "ok")
        self.assertEqual((code, self.outcomes()), (0, [("grok", "refused_command"), ("grok", "done")]), out)
        self.assertIn("it was not run: Execute `npm run build`", self.calls("grok")[1]["prompt"])


class NeverRun(GrokTest):
    """claude_denied_tools reaches Grok as --deny rules."""
    def denied(self, i=0):
        argv = self.calls("grok")[i]["argv"]
        return [rule for flag, rule in zip(argv, argv[1:]) if flag == "--deny"]

    def tries(self, command):
        out = self.go({"do": "tries", "command": command})[1]
        return out, self.outcomes(), [a for a in self.state()["attempts"][0]["actions"] if command in json.dumps(a)]

    def test_each_command_in_both_forms_on_a_start_and_a_resume(self):
        self.go("refused", "ok")
        never = ["baton", "git push", "npm publish", "eas", "npx eas", "ssh", "scp", "rsync"]
        for i in (0, 1):
            self.assertEqual(self.denied(i), [f"Bash({c}{end})" for c in never for end in ("", " *")])  # and no Artifact
        self.assertIn("-r", self.calls("grok")[1]["argv"])

    def test_a_projects_own_list(self):
        self.set_config(claude_denied_tools=["Bash(make deploy:*)", "Bash(terraform apply)", "Bash(npm run * --prod)", "WebFetch"])
        self.go("ok")
        self.assertEqual(self.denied(), ["Bash(make deploy)", "Bash(make deploy *)", "Bash(terraform apply)", "Bash(terraform apply *)",
                                         "Bash(npm run * --prod)", "Bash(npm run * --prod *)"])
        self.set_config(claude_denied_tools=[])
        self.go("ok")
        self.assertEqual(self.denied(-1), [])

    def test_deny_wins_over_the_projects_claude_settings(self):
        (self.project / ".claude").mkdir()
        (self.project / ".claude/settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(git push *)", "Bash(git push)"]}}))
        for command in ("git push", "git push origin main"):
            out, outcomes, ran = self.tries(command)
            self.assertEqual((outcomes, ran), ([("grok", "done")], []), out)  # Grok's turn went on without it
            self.assertIn(f"permission denied: Execute `{command}`", out)
        self.set_config(claude_denied_tools=[])  # without baton's rule, that file does let it through
        self.assertEqual(len(self.tries("git push")[2]), 1)

    def test_deny_wins_over_batons_own_allowed_list(self):
        self.set_config(claude_allowed_tools=["Bash(git *)", "Bash(npm test *)"])
        self.assertEqual(len(self.tries("git status")[2]), 1)
        self.assertEqual(self.tries("git push --force")[2], [])

    def test_a_denied_test_run_is_not_a_failed_test(self):
        self.set_config(claude_denied_tools=["Bash(npx vitest *)"])
        out, outcomes, ran = self.tries("npx vitest run")
        self.assertEqual((outcomes, ran), ([("grok", "done")], []), out)
        self.assertEqual([t["command"] for t in self.state()["attempts"][0]["tests"]], ["npm test -- fake.test.ts"])

    def test_words_in_a_commands_output_do_not_count(self):
        """A command that ran has an exit code, whatever it printed."""
        from baton import workers
        att = {"files": [], "tests": [], "blocked": [], "actions": [], "errors": [], "messages": []}
        events = workers.GrokEvents.__new__(workers.GrokEvents)
        events.att, ran = att, []
        events.ran = lambda *a: ran.append(a)
        events.used("run_terminal_command", {"command": "cat notes"}, {"is_error": False, "content": json.dumps(
            {"exit_code": 0, "output_for_prompt": "Denied by permission policy"})})
        self.assertEqual((len(ran), att["blocked"]), (1, []))


class Limits(GrokTest):
    def test_every_real_wording(self):
        for text in (GROK_TOO_MANY, TOO_QUICKLY, "API error (status 429 Too Many Requests): resource-exhausted: Too many requests for team x"):
            self.assertTrue(limits.asked_too_often("grok", text), text)
            self.assertIsNone(limits.detect("grok", text), text)
        for text in (GROK_LIMIT, USED_UP_IN_LOG, OUT_OF_CREDITS, "You hit your weekly limit"):
            self.assertIsNone(limits.asked_too_often("grok", text), text)
            self.assertTrue(limits.detect("grok", text), text)
        for text in ("429", "upgrade to a Grok subscription", "Error: worker crashed"):
            self.assertIsNone(limits.asked_too_often("grok", text) or limits.detect("grok", text), text)

    def test_too_many_requests_midway_resumes_the_session(self):
        code, out = self.go("too_many_midway", "ok")
        self.assertEqual((code, self.outcomes()), (0, [("grok", "too_many_requests"), ("grok", "done")]), out)
        self.assertIn("isn't your plan running out", out)
        self.assertEqual(self.calls("grok")[1]["argv"][-2:], ["-r", self.state()["attempts"][0]["session"]])
        self.assertEqual((self.state()["limits"], self.state()["out"], self.limit_log()), ([], [], []))

    def test_too_many_requests_before_any_work_sends_the_task_again(self):
        self.go("too_many", "ok")
        first, second = self.calls("grok")
        self.assertNotIn("-r", second["argv"])
        self.assertEqual(first["prompt"], second["prompt"])

    def test_still_blocked_after_three_waits_hands_over(self):
        code, out = self.go("too_many")
        self.assertEqual((code, self.outcomes()), (0, [("grok", "too_many_requests")] * 4 + [("claude", "done")]), out)
        self.assertIn("(3 of 3)", out)
        self.assertEqual((self.state()["limits"], self.state()["out"], self.limit_log()), ([], [], []))
        self.assertIn("asked too often", self.calls("claude")[-1]["prompt"])

    def test_still_blocked_with_nothing_else_stops(self):
        self.route(dict(ON_GROK, backup="stop"))
        code, out = self.go("too_many")
        self.assertEqual((code, self.state()["status"], len(self.calls("grok"))), (1, "error", 4), out)
        self.assertIn("isn't your plan running out", self.state()["message"])
        self.scenario(grok=["ok"])
        self.assertEqual(self.baton("continue")[0], 0)

    def test_out_of_usage_hands_over_at_once(self):
        code, out = self.go("limit")
        self.assertEqual((code, self.outcomes()), (0, [("grok", "limit"), ("claude", "done")]), out)
        self.assertEqual((self.state()["out"], [x["tool"] for x in self.limit_log()]), (["grok"], ["grok"]))
        self.assertNotIn("waiting", out)

    def test_out_of_credits_hands_over_too(self):
        self.go({"do": "limit", "says": OUT_OF_CREDITS})
        self.assertEqual(self.outcomes(), [("grok", "limit"), ("claude", "done")])

    def test_out_of_usage_with_nothing_else_stops(self):
        self.route(dict(ON_GROK, backup="stop"))
        code, out = self.go("limit")
        self.assertEqual((code, self.state()["status"]), (1, "limit_stopped"), out)


class Handoffs(GrokTest):
    def test_from_grok(self):
        self.go({"do": "limit_midway", "note": "Decisions: keep the old name\n"})
        prompt = self.calls("claude")[-1]["prompt"]
        self.assertIn("grok-4.7 medium (grok) started this task and had to stop", prompt)
        self.assertIn("keep the old name", prompt)
        self.assertIn(str(self.runs()[0] / "note.md"), prompt)  # Claude writes the note in the run folder, not in /tmp

    def test_to_grok(self):
        self.route({"use_for": "x", "first": "sonnet low", "backup": "grok-4.7 medium", "cost": 2})
        code, out = self.go({"do": "ok", "note": "Decisions: Grok's own\n"}, claude=[{"do": "limit_midway", "note": "Decisions: keep the old name\n"}])
        self.assertEqual((code, self.outcomes()), (0, [("claude", "limit"), ("grok", "done")]), out)
        prompt = self.calls("grok")[0]["prompt"]
        self.assertIn("keep the old name", prompt)
        self.assertIn("Decisions in an earlier worker's note still stand", prompt)
        self.assertIn("Grok's own", (self.runs()[0] / "note.md").read_text())


class OneAtATime(GrokTest):
    def test_two_projects_take_turns(self):
        other = self.tmp / "other"
        other.mkdir()
        (other / ".git").mkdir()
        (other / ".baton.json").write_text((self.project / ".baton.json").read_text())
        self.scenario(grok=[{"do": "ok", "seconds": 1}])
        ran = [self.baton("run", "x", "--route", "small", wait=False, cwd=folder) for folder in (self.project, other)]
        said = [p.communicate(timeout=30)[0] for p in ran]
        self.assertEqual([p.returncode for p in ran], [0, 0], said)
        self.assertFalse((self.fake / "overlap").exists())
        self.assertEqual(sum("another Grok worker is running" in x for x in said), 1, said)

    def test_a_crashed_run_leaves_no_lock_and_no_worker(self):
        self.scenario(grok=[{"do": "ok", "seconds": 30}, "ok"])
        crashed = self.baton("run", "x", "--route", "small", wait=False)
        lock, deadline = self.home / "grok.lock", time.time() + 20
        while time.time() < deadline and not (lock.exists() and '"started"' in lock.read_text()):
            time.sleep(0.05)
        worker = json.loads(lock.read_text())["worker"]
        crashed.send_signal(signal.SIGKILL)
        crashed.communicate()
        os.kill(worker, 0)  # still there: baton had no chance to stop it
        folder = Path(self.state()["grok_note_dir"])
        (folder / "note.md").write_text("Decisions: written just before the crash\n")
        began = time.time()
        code, out = self.baton("run", "y", "--route", "small")
        self.assertEqual(code, 0, out)
        self.assertLess(time.time() - began, 15)
        self.assertIn("a crashed run left behind", out)
        with self.assertRaises(OSError):
            os.kill(worker, 0)
        self.assertFalse(folder.exists())
        self.assertIn("just before the crash", (self.runs()[0] / "note.md").read_text())
        self.assertFalse((self.fake / "overlap").exists())


class Third(GrokTest):
    """The optional third choice: only when the first and the backup are both out or can't run."""
    ROUTE = {"use_for": "x", "first": "gpt-6.2-sol medium", "backup": "sonnet low", "third": "grok-4.7 medium", "cost": 9}

    def setUp(self):
        super().setUp()
        self.route(self.ROUTE)

    def test_used_when_both_are_out(self):
        code, out = self.go("ok", claude=["limit_midway"], codex=["limit"])
        self.assertEqual((code, self.outcomes()), (0, [("codex", "limit"), ("claude", "limit"), ("grok", "done")]), out)
        self.assertEqual([a["plan"] for a in self.state()["attempts"]], ["first", "backup", "third"])
        self.assertIn("sonnet low (claude) started this task", self.calls("grok")[0]["prompt"])
        self.assertIn("handoff: took over from sonnet low (claude) when its usage limit ran out", self.baton("show", self.state()["id"])[1])
        self.assertIn("  third", self.baton("stats")[1].splitlines()[0])

    def test_not_used_while_the_backup_has_room(self):
        self.go("ok", codex=["limit"])
        self.assertEqual(self.outcomes(), [("codex", "limit"), ("claude", "done")])

    def test_not_used_for_an_ordinary_error(self):
        code, out = self.go("ok", codex=["error"])
        self.assertEqual((self.state()["status"], self.calls("grok"), self.calls("claude")), ("error", [], []))

    def test_used_when_neither_other_tool_is_installed(self):
        gone = {"BATON_CODEX": "/nowhere/codex", "BATON_CLAUDE": "/nowhere/claude"}
        code, out = self.go("ok", env=gone)
        self.assertEqual((code, self.outcomes()), (0, [("grok", "done")]), out)
        self.assertIn("codex and claude aren't available, so using grok-4.7 medium (grok) instead", out)
        self.assertIn("started on the third choice", self.baton("show", self.state()["id"])[1])
        code, out = self.go("ok", env=dict(gone, BATON_GROK="/nowhere/grok"))
        self.assertEqual(code, 2)
        self.assertIn("nor its third choice", out)

    def test_used_when_one_is_out_and_the_other_is_missing(self):
        self.go("ok", codex=["limit"], env={"BATON_CLAUDE": "/nowhere/claude"})
        self.assertEqual(self.outcomes(), [("codex", "limit"), ("grok", "done")])
        self.go("ok", claude=["limit"], env={"BATON_CODEX": "/nowhere/codex"})
        self.assertEqual(self.outcomes(), [("claude", "limit"), ("grok", "done")])

    def test_all_three_out(self):
        code, out = self.go("limit", claude=["limit"], codex=["limit"])
        self.assertEqual((code, self.state()["status"], self.state()["out"]), (1, "out_of_plans", ["codex", "claude", "grok"]), out)
        self.assertIn("grok-4.7 medium (grok) is out of usage", self.state()["message"])
        self.assertIn("Resets: codex at 6:12 PM, claude 3pm (UTC)", self.state()["message"])

    def test_two_out_and_grok_asked_too_often(self):
        code, out = self.go("too_many", claude=["limit"], codex=["limit"])
        self.assertEqual((self.state()["status"], self.state()["out"]), ("error", ["codex", "claude"]), out)
        self.assertIn("isn't your plan running out", self.state()["message"])
        self.assertEqual({x["tool"] for x in self.limit_log()}, {"codex", "claude"})

    def test_grok_first_asked_too_often_then_both_others_out(self):
        self.route({"use_for": "x", "first": "grok-4.7 medium", "backup": "sonnet low", "third": "gpt-6.2-sol medium", "cost": 9})
        code, out = self.go("too_many", claude=["limit"], codex=["limit"])
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["grok"] * 4 + ["claude", "codex"], out)
        self.assertIn("grok-4.7 medium (grok) kept saying too many requests", self.state()["message"])

    def test_switch_goes_round_all_three_and_says_which(self):
        self.go("error", claude=["error"], codex=["error"])
        for name, tool in (("backup", "claude"), ("third choice", "grok"), ("first choice", "codex")):
            out = self.baton("continue", "--switch")[1]
            self.assertIn(f"({tool}), the route's {name}.", out)
            self.assertEqual(self.outcomes()[-1], (tool, "error"))

    def test_switch_skips_a_choice_that_was_out(self):
        self.go("ok", claude=["error"], codex=["limit"])  # codex is out, then claude crashed
        out = self.baton("continue", "--switch")[1]
        self.assertIn("the route's third choice", out)
        self.go("error", claude=["limit"], codex=["limit"])  # stopped on grok, with both others out
        self.scenario(codex=["ok"])
        self.assertIn("the route's first choice", self.baton("continue", "--switch")[1])

    def test_a_limit_on_the_third_goes_back_to_a_choice_with_room(self):
        self.go("limit", claude=["error"], codex=["error", "ok"])
        self.baton("continue", "--switch")
        self.baton("continue", "--switch")
        self.assertEqual(self.outcomes(), [("codex", "error"), ("claude", "error"), ("grok", "limit"), ("codex", "done")])

    def test_dry_run_and_the_start_line_name_it(self):
        out = self.baton("run", "x", "--route", "small", "--dry-run")[1]
        self.assertIn("backup sonnet low (claude), third grok-4.7 medium (grok)", out)
        self.assertRegex(out, r"third:  grok -p - .*--allow '<30 from config>' --deny '<16 from config>'")

    def test_config_rules(self):
        for change, says in ((dict(self.ROUTE, backup="stop"), "it can't have a 'third'"),
                             (dict(self.ROUTE, third="haiku low"), "different tool"),
                             (dict(self.ROUTE, third="stop"), "third can't be 'stop'"),
                             (dict(self.ROUTE, third="grok"), "a model and an effort")):
            self.route(change)
            code, out = self.baton("run", "x", "--route", "small")
            self.assertEqual(code, 2)
            self.assertIn(says, out)


class Views(GrokTest):
    """Usage, balancing and the dashboard: Grok's own weekly number, or unknown and why; never used to balance."""

    def usage_line(self):  # the runs table further down has a grok line too
        plans = self.baton("usage")[1].split("Runs in the last")[0]
        return next((x for x in plans.splitlines() if x.startswith("  grok ")), None)

    def card(self, build=False):
        """The dashboard's data for Grok, built by the real command or read from what's saved."""
        env = dict(self.env(), PATH="/usr/bin:/bin")
        code = ("import json, sys; from baton import config, dashboard; from pathlib import Path; p = Path(sys.argv[1]); "
                "c = config.load(p); print(json.dumps(dashboard.collect(p, c)['plans']))")
        if build:
            opener = ("import sys; from baton import config, dashboard; from pathlib import Path; p = Path(sys.argv[1]); "
                      "dashboard.build(p, config.load(p))")
            subprocess.run([sys.executable, "-c", opener, str(self.project)], cwd=ROOT, env=env, check=True, timeout=60)
        p = subprocess.run([sys.executable, "-c", code, str(self.project)], cwd=ROOT, env=env, check=True,
                           capture_output=True, text=True, timeout=60)
        return {x["tool"]: x for x in json.loads(p.stdout)}

    def test_the_weekly_number_grok_gives(self):
        self.scenario(grok_usage=[{"do": "ok", "week": [19.0, 3 * 86400]}])
        line = self.usage_line()
        self.assertRegex(line, r"^  grok   weekly: 81% left \(19% used\), resets .* · reported just now in Grok's billing data$")
        call, = self.calls("grok_usage")
        self.assertEqual(call["argv"], ["agent", "--no-leader", "stdio"])
        self.assertEqual((call["api_keys_seen"], call["grok_keys_seen"]), ([], []))
        self.assertNotEqual(call["cwd"], str(self.project))
        self.assertEqual(self.calls("grok"), [])  # no worker, no prompt
        self.assertEqual((self.home / "grok-usage.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.home.glob("grok-usage*")], ["grok-usage.json"])

    def test_the_last_number_stays_when_grok_cant_say(self):
        self.scenario(grok_usage=[{"do": "ok", "week": [19, 3 * 86400]}, "signed_out"])
        self.usage_line()
        line = self.usage_line()
        self.assertIn("81% left (19% used)", line)
        self.assertIn("no newer number: Grok said: Authentication required", line)

    def test_a_week_that_ended_is_unknown(self):
        self.scenario(grok_usage=[{"do": "ok", "week": [90, -60]}])
        self.assertIn("weekly: unknown (it was 90% used, but that window reset at", self.usage_line())

    def test_anything_else_is_unknown_with_the_reason(self):
        no_number = "Grok's answer had no weekly number in it"
        for step, why in (("signed_out", "Grok said: Authentication required"), ("ok", "Grok said: Method not found"),
                          ("quits", None), ({"do": "ok", "week": [None, 900]}, no_number),
                          ({"do": "ok", "week": [5, 900], "period": "USAGE_PERIOD_TYPE_MONTHLY"}, no_number)):
            with self.subTest(step=step):
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.scenario(grok_usage=[step])
                line = self.usage_line()
                self.assertTrue(line.startswith("  grok   unknown: " + (why or "")), line)
                self.assertNotIn("%", line)
        (self.home / "grok-usage.json").write_text("{half a fi")
        self.assertIn("unknown", self.usage_line())

    def test_a_grok_that_hangs_is_stopped(self):
        from unittest import mock
        from baton import tools
        self.scenario(grok_usage=["hangs"])
        with mock.patch.dict(os.environ, self.env()):
            started = time.time()
            self.assertEqual(tools.grok_usage(timeout=2), (None, "no answer within 2s"))
            self.assertLess(time.time() - started, 20)
        with mock.patch.dict(os.environ, BATON_GROK=str(self.tmp / "gone")):
            self.assertIn("isn't a program it can run", tools.grok_usage()[1])

    def test_a_limit_is_marked_until_grok_works_again(self):
        self.assertIn("unknown: Grok said: Method not found (run /usage inside grok to see it)", self.usage_line())
        self.go("limit")
        self.assertIn("hit its usage limit", self.usage_line())
        self.go("error")  # not a success, so the mark stays
        self.assertIn("hit its usage limit", self.usage_line())
        self.go("ok")
        self.assertNotIn("hit its usage limit", self.usage_line())

    def test_too_many_requests_is_never_marked(self):
        self.go("too_many")
        self.assertNotIn("hit its usage limit", self.usage_line())
        self.assertRegex(self.baton("stats")[1], r"small +1 +1 +0 ")  # one run, done, no limits

    def test_grok_is_left_out_for_people_who_dont_use_it(self):
        self.route({"use_for": "x", "first": "sonnet low", "backup": "gpt-6.2-sol low", "cost": 2})
        self.assertIsNone(self.usage_line())
        self.assertEqual(self.calls("grok_usage"), [])
        self.assertNotIn("grok", self.baton("run", "x", "--route", "small", "--dry-run")[1].lower())

    def test_balancing_never_guesses(self):
        self.route(dict(ON_GROK, balance="yes"))
        self.go("limit")
        code, out = self.go("ok", claude=["ok"])
        self.assertIn("balance: Grok's usage is unknown (balancing doesn't use Grok's number), so starting on grok-4.7 medium (grok)", out)
        self.assertEqual(self.outcomes(), [("grok", "done")])
        self.route({"use_for": "x", "first": "sonnet low", "backup": "grok-4.7 medium", "cost": 2, "balance": "yes"})
        busy = {"do": "ok", "usage": {"five_hour": [95, 9000], "seven_day": [20, 300000]}}
        self.scenario(claude=[busy], check=[busy], grok=["ok"])
        self.baton("run", "x", "--route", "small")
        out = self.baton("run", "y", "--route", "small")[1]
        self.assertIn("5-hour is 95% used, but Grok's usage is unknown (balancing doesn't use Grok's number), so starting on sonnet low", out)

    def test_dashboard_card(self):
        self.go("limit")
        seen = self.card()
        self.assertEqual(list(seen), ["claude", "codex", "grok"])
        self.assertEqual((seen["grok"]["report"], seen["grok"]["why"]), (None, "no report yet"))
        self.assertTrue(seen["grok"]["hit"])
        self.scenario(grok_usage=[{"do": "ok", "week": [72, 3 * 86400]}])
        grok = self.card(build=True)["grok"]
        used, _, color = grok["report"]["windows"]["seven_day"]
        self.assertEqual((used, color, list(grok["report"]["windows"]), grok["why"]), (72, "orange", ["seven_day"], None))

    def test_show_names_what_grok_reported(self):
        self.go({"do": "ok", "ran_as": "grok-4.7-mini"})
        out = self.baton("show", self.state()["id"])[1]
        self.assertIn("MISMATCH: asked for grok-4.7, but Grok reported grok-4.7-mini", out)


if __name__ == "__main__":
    unittest.main()
