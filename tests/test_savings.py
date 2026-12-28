"""The savings settings: lean Claude workers, reading parts of files, the sorter's doubt about hard. And stopping when something isn't there."""
import json
import sys
import unittest

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import router, workers  # noqa: E402

ALL_ON = {"claude_core_tools": True, "read_parts": True, "unsure_hard_lower": True, "plan_big_chat_work": True}


class Settings(BatonTest):
    def after(self, argv, flag):
        return argv[argv.index(flag) + 1]

    def test_claude_starts_with_the_core_tools_and_no_skills(self):
        (self.project / "AGENTS.md").write_text("Use tabs.")
        self.scenario(claude=["limit_midway", "ok"])
        self.baton("run", "hard: x", env={"BATON_CODEX": "/nowhere"})
        self.baton("continue")
        for call in self.calls("claude"):  # a resume too
            self.assertEqual(self.after(call["argv"], "--tools"), "Read,Edit,Write,Glob,Grep,Bash")
            self.assertIn("--disable-slash-commands", call["argv"])
            for would_drop_the_rules in ("--bare", "--setting-sources", "--system-prompt"):
                self.assertNotIn(would_drop_the_rules, call["argv"])
        self.assertIn("Use tabs.", self.calls("claude")[0]["prompt"])

    def test_a_tool_you_allowed_yourself_stays(self):
        self.set_config(claude_allowed_tools=["Read", "TodoWrite", "WebFetch(domain:example.com)", "Bash(ls *)", "mcp__x__y"])
        self.baton("run", "hard: x")
        self.assertEqual(self.after(self.calls("claude")[0]["argv"], "--tools"), "Read,Edit,Write,Glob,Grep,Bash,WebFetch")

    def test_each_can_be_turned_off_and_is_recorded(self):
        self.baton("run", "hard: x")
        self.set_config(savings={"claude_core_tools": False, "read_parts": False})
        self.baton("run", "hard: x")
        first, second = self.calls("claude")
        self.assertIn("over about 400 lines, read only the part you need", first["prompt"])
        self.assertIn("Read the whole file when you really need it", first["prompt"])
        self.assertNotIn("400 lines", second["prompt"])
        self.assertNotIn("--tools", second["argv"])
        self.assertNotIn("--disable-slash-commands", second["argv"])
        off = dict(ALL_ON, claude_core_tools=False, read_parts=False)
        for i, on in enumerate((ALL_ON, off)):
            self.assertEqual((self.state(i)["savings"], self.state(i)["attempts"][0]["savings"]), (on, on))
        self.assertIn("on: unsure_hard_lower, plan_big_chat_work; off: claude_core_tools, read_parts", self.baton("show", self.state()["id"])[1])

    def test_only_claude_is_told_about_reading(self):
        self.baton("run", "small: x")
        self.assertNotIn("400 lines", self.calls("codex")[0]["prompt"])

    def test_config_mistakes(self):
        for wrong, says in (({"read_parts": "yes"}, "should be true or false"), ({"reed_parts": True}, "isn't a setting"), ([], "should be an object")):
            self.set_config(savings=wrong)
            code, out = self.baton("run", "hard: x")
            self.assertEqual(code, 2)
            self.assertIn(says, out)


class UnsureAboutHard(BatonTest):
    def route(self, sort, task="tidy the recipe page", *more):
        (self.fake / "calls.jsonl").unlink(missing_ok=True)
        self.scenario(codex=[f"sort:{sort}", "ok"])
        out = self.baton("run", task, *more)[1]
        return self.state()["route"], out

    def test_takes_the_other_choice(self):
        for sort in ("hard?feature", "feature?hard"):
            route, out = self.route(sort)
            self.assertEqual(route, "feature", out)
            self.assertIn("since it isn't sure it needs hard", out)
        self.assertEqual(self.state()["unsure"], {"between": ["feature", "hard"], "protected": [], "took": "feature"})

    def test_a_sure_answer_is_followed(self):
        self.assertEqual(self.route("hard")[0], "hard")

    def test_never_for_protected_work(self):
        for sort, task in (("hard?feature*", "tidy the recipe page"),  # the sorter says so
                           ("hard?feature~", "tidy the recipe page"),  # it doesn't say
                           ("feature?hard", "keep people signed in: fix the login page"), ("feature?hard", "round the refund amount"),
                           ("feature?hard", "make a recipe private"), ("feature?hard", "sync the shopping list"),
                           ("feature?hard", "add a migration for the tags column"), ("feature?hard", "delete old user data"), ("feature?hard", "backfill the ratings")):
            self.assertEqual(self.route(sort, task)[0], "hard", (sort, task))
        self.assertEqual(self.state()["unsure"]["protected"], ["words in the task"])

    def test_the_words_of_a_plan_count_too(self):
        plan = self.tmp / "plan.md"
        plan.write_text("Move the passwords to a new table.")
        self.assertEqual(self.route("feature?hard", "follow the plan", "--plan", str(plan))[0], "hard")

    def test_saying_not_to_isnt_a_change(self):
        self.assertFalse(router.protected("Tidy the page. Don't apply migrations, and never touch the schema."))
        self.assertTrue(router.protected("Don't rename it. Write the migration"))

    def test_off_is_as_it_was(self):
        self.set_config(savings={"unsure_hard_lower": False})
        self.assertIn("took the cheaper one", self.route("feature?hard", "make a recipe private")[1])
        self.assertIn("touches sync, auth or payments.", self.calls("codex")[0]["prompt"])
        self.assertIn("took the stronger (sync/auth/payments) one", self.route("feature?hard*")[1])


class NotThere(BatonTest):
    def ends(self, *lines):
        return {"do": "ok", "answer": "\n".join(("I got halfway.",) + lines)}

    def stops(self, step, says, route="feature"):
        self.scenario(claude=[step, "ok"])
        code, out = self.baton("run", f"{route}: check the page in a browser")
        self.assertEqual((code, self.state()["status"], len(self.state()["attempts"])), (1, "not_finished", 1), out)
        self.assertIn(says, out)
        self.assertIn("Baton didn't try again or move it to a stronger model", out)
        return out

    def test_stops_and_names_it(self):
        out = self.stops(self.ends("RESULT: not finished: the page wasn't looked at", "MISSING: a browser (Chrome)", "CHECKS: none"), "isn't here: a browser (Chrome)")
        self.assertNotIn("MISSING:", out)
        self.assertEqual(self.state()["missing"], ["a browser (Chrome)"])
        self.assertIn("MISSING here, so it couldn't finish:\n  a browser (Chrome)", self.baton("show", self.state()["id"])[1])
        code, out = self.baton("continue")  # it's there now
        self.assertEqual(code, 0, out)
        self.assertIn("this was missing: a browser (Chrome)", self.calls("claude")[-1]["prompt"])
        self.assertNotIn("missing", self.state())

    def test_failing_checks_arent_retried_either(self):
        self.stops(self.ends("RESULT: not finished: tests fail", "**MISSING:** a running Postgres", "CHECKS: fail"), "a running Postgres")

    def test_said_in_its_own_words(self):
        self.stops(self.ends("RESULT: not finished: the suite needs a local Postgres", "CHECKS: none"), "needs a local Postgres")

    def test_too_hard_still_moves_up(self):
        self.scenario(claude=[self.ends("RESULT: not finished: the file is too long", "MISSING: none"), "ok"])
        self.assertIn("moving up to opus medium", self.baton("run", "feature: x")[1])

    def test_a_finished_job_is_done(self):
        self.scenario(claude=[self.ends("RESULT: finished", "MISSING: a browser", "NOT_RUN: npx playwright test", "CHECKS: pass")])
        self.assertEqual(self.baton("run", "feature: x")[0], 0)

    def test_real_ways_of_saying_it(self):
        for why, there in (("suite requires local Postgres", True), ("desktop verification blocked by Chrome launch failure", True), ("pytest is missing here", True),
                           ("the screenshots weren't made (no browser tool in this session)", True), ("the build couldn't run here", True), ("the script was not allowed to run", True),
                           ("the file is too long to move by hand", False), ("two files left", False), ("the login tests fail", False), ("the command parser needs a redesign", False),
                           ("the database schema needs more thought. A stronger model should continue", False)):
            self.assertEqual(workers.isnt_there(why), there, why)


class PlanOnly(BatonTest):
    PLAN = "## What will change\nThe helpers.\n## Parts\n" + "\n".join(f"{i}. helper {i}" for i in range(1, 90)) + "\n## Questions\nnone"

    def plan(self, tool, *more):
        self.scenario(**{tool: [{"do": "ok", "no_edit": True, "answer": self.PLAN + "\nRESULT: finished\nCHECKS: none"}]})
        code, out = self.baton("run", "--plan-only", "hard: split the helpers", *more)
        self.assertEqual(code, 0, out)
        return out

    def test_claude_can_only_read_and_the_plan_is_whole(self):
        out = self.plan("claude")
        [call] = self.calls("claude")
        self.assertEqual(call["argv"][call["argv"].index("--tools") + 1], "Read,Glob,Grep")
        self.assertNotIn("acceptEdits", call["argv"])
        self.assertIn("This job only plans", call["prompt"])
        self.assertIn("89. helper 89", out)
        saved = (self.runs()[-1] / "plan.md").read_text()
        self.assertTrue(saved.startswith("## What will change") and "RESULT" not in saved)

    def test_in_the_background_too(self):
        self.scenario(codex=["ok"])
        self.baton("run", "--background", "--plan-only", "small: x")
        self.baton("wait")
        self.assertIn("read-only", self.calls("codex")[0]["argv"])

    def test_codex_is_read_only(self):
        self.scenario(codex=["ok"])
        self.baton("run", "--plan-only", "small: x")
        argv = self.calls("codex")[0]["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertNotIn("--add-dir", argv)

    def test_grok_never_plans(self):
        route = {"use_for": "x", "first": "grok-4.7 medium", "backup": "sonnet low", "cost": 2}
        self.set_config(routes={"small": route}, default_route="small", sensitive_route="small")
        self.baton("run", "--plan-only", "small: x")
        self.assertEqual((self.calls("grok"), len(self.calls("claude"))), ([], 1))

    def test_a_part_carries_the_plan_and_is_sorted_by_itself(self):
        self.plan("claude")
        planned = self.runs()[-1]
        self.scenario(codex=["sort:small", "ok"])
        (self.fake / "calls.jsonl").unlink()
        self.assertEqual(self.baton("run", "--plan", str(planned / "plan.md"), "--part", "part 1: helper 1")[0], 0)
        sorter, worker = self.calls("codex")
        self.assertNotIn("helper 89", sorter["prompt"])
        self.assertIn("Sort only this part", sorter["prompt"])
        self.assertIn("89. helper 89", worker["prompt"])
        self.assertIn("Do only your task", worker["prompt"])
        self.assertEqual(self.state()["part_of_plan"], planned.name)
        self.assertEqual(self.baton("run", "--part", "x")[0], 2)


if __name__ == "__main__":
    unittest.main()
