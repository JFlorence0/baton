"""Big work in the app's chat: a planning job first, shown whole, then parts that each carry the plan."""
import json
import time
import unittest
from unittest import mock

from app_helpers import wait_for
from test_card_page import PageTest
from test_checklist import OK, ListTest, block, job
from test_dashboard import CHROME
import test_onward as scheduler_fixture

from baton import cli, config, prompts, router, trial

PLAN = "## What will change\nThe helpers get files of their own, all <b>90</b>.\n## Parts\n" + "\n".join(f"{i}. helper {i}" for i in range(1, 91)) + "\n## Questions\nnone"
PLANS = {"do": "ok", "no_edit": True, "answer": PLAN + "\nRESULT: finished\nSUMMARY: Two parts.\nCHECKS: none"}
ASK = "```baton-job\n" + json.dumps({"task": "plan the split of the helpers", "touches": ["src/"], "plan_first": True}) + "\n```\n"
PARTS = block("Split the helpers", "guest code", "invite code")


class PlanTest(ListTest):
    def jobs(self):
        return [m for m in self.shown()["messages"] if m["kind"] == "job"]

    def plans(self):
        return [m for m in self.shown()["messages"] if m["kind"] == "plan"]

    def planned(self):
        self.says("split all the helpers")
        return wait_for(self.plans, what="the plan")[-1]


class VerifiableParts(scheduler_fixture.Pretend):
    def test_plan_parts_keep_exact_targets_checks_and_separate_routing(self):
        document, sensitive = "docs/labels.md", "app/account.py"
        check = "python3 -m unittest tests.test_labels"
        plan = {"title": "Two changes", "decisions": [],
                "parts": [{"name": "labels", "task": f"Replace Readers with Visitors in {document}. "
                           f"Acceptance checks: {check}", "touches": [document]},
                          {"name": "login", "task": f"Change the login checks in {sensitive}. "
                           "Acceptance checks: python3 -m unittest tests.test_login", "touches": [sensitive]}]}
        self.assertIn("Acceptance checks", prompts.PLAN_BLOCK)
        self.assertIn("exact project-relative file", prompts.PLAN_BLOCK)
        scheduler_fixture.Plans.planned(self, f"```baton-plan\n{json.dumps(plan)}\n```")
        self.assertEqual(len(self.sent), 3)
        self.assertIn("--plan-only", self.sent[0])
        args = [cli.parser().parse_args(parts) for parts in self.sent[1:]]
        self.assertTrue(all(arg.part and arg.plan for arg in args))
        self.assertEqual([arg.touches for arg in args], [[document], [sensitive]])
        self.assertIn(check, args[0].task)
        cfg = config.load(self.project)
        cfg["qwen_trial"] = {"bulk_paths": ["docs/"], "writing_paths": [], "frontend_paths": [], "code_paths": ["app/"]}
        with mock.patch.object(router, "sort", side_effect=[({"route": "bulk"}, "fake"), ({"route": "hard"}, "fake")]):
            choices = [router.choose(arg.task, cfg, context=cli.PART, plan="This sibling changes login.", part=True)
                       for arg in args]
        [labels, login] = [dict(choice, touches=arg.touches, plan_text="This sibling changes login.",
                               part_of_plan="parent", project=str(self.project))
                           for choice, arg in zip(choices, args)]
        self.assertEqual(trial.worker_scope(cfg, labels), ({"task_type": "bulk", "targets": [document]}, None))
        self.assertEqual(trial.worker_scope(cfg, login), (None, "sensitive"))


class PlanFirst(PlanTest):
    def test_plan_then_parts_that_carry_it(self):
        self.scenario(chat=["A plan first.\n" + ASK, "Starting.\n" + PARTS + job("one", ["old.txt"], "guest code")], claude=[PLANS, OK], codex=["sort:feature"])
        plan = self.planned()
        self.assertIn("90. helper 90", plan["text"])  # the whole of it
        self.assertNotIn("RESULT", plan["text"])
        [planner] = self.calls("claude")
        self.assertEqual(planner["argv"][planner["argv"].index("--model") + 1], "opus")  # the hard route
        self.assertIn("This job only plans", planner["prompt"])
        self.assertEqual(self.calls("codex"), [])  # so it wasn't sorted
        self.assertIsNone(self.parts())
        self.says("go ahead")
        self.assertIn("90. helper 90", self.calls("chat")[-1]["prompt"])
        self.until("done", "open")
        part = self.calls("claude")[-1]
        self.assertIn("THE WHOLE PLAN", part["prompt"])
        self.assertIn("90. helper 90", part["prompt"])
        self.assertEqual(part["argv"][part["argv"].index("--model") + 1], "sonnet")  # sorted normally
        self.assertNotIn("helper 90", self.calls("codex")[0]["prompt"])
        self.assertEqual((self.state(0)["plan_only"], self.state(1)["part_of_plan"]), (True, self.state(0)["id"]))

    def test_nothing_else_starts_with_the_plan(self):
        self.scenario(chat=[ASK + PARTS + job("one", ["old.txt"], "guest code")], claude=[PLANS])
        self.planned()
        self.assertEqual(len(self.jobs()), 1)
        self.assertIsNone(self.parts())
        self.assertIn("Only the plan was started", self.notes()[0])

    def test_nothing_starts_while_it_is_being_made(self):
        self.scenario(chat=[ASK, PARTS + job("one", ["old.txt"], "guest code"), "Fine."], claude=[{"do": "ok", "script": [["until", "go"]], "answer": PLANS["answer"]}])
        self.says("split all the helpers")
        self.says("hurry up")
        self.assertEqual((len(self.jobs()), self.parts()), (1, None))
        self.assertIn("the plan isn't ready yet", self.notes()[-1])
        (self.fake / "go").write_text("")
        wait_for(self.plans, what="the plan")

    def test_an_answer_begun_before_the_plan_was_shown_starts_nothing(self):
        self.scenario(chat=[ASK, {"do": "says", "seconds": 4, "text": job("one", ["old.txt"])}, job("one", ["old.txt"])],
                      claude=[{"do": "ok", "script": [["until", "go"]], "answer": PLANS["answer"]}, OK])
        self.says("split all the helpers")
        self.post("chat/send", chat=self.chat, text="and?")
        (self.fake / "go").write_text("")
        wait_for(self.plans, what="the plan")
        wait_for(lambda: not self.shown()["busy"], what="the answer")
        self.assertEqual(len(self.jobs()), 1)
        self.assertIn("only just been shown the plan", self.notes()[-1])
        self.says("go ahead")
        self.assertEqual(len(self.jobs()), 2)

    def test_a_part_that_isnt_on_the_list_isnt_started_without_the_plan(self):
        self.scenario(chat=[ASK, PARTS + job("one", ["old.txt"], "ghost")], claude=[PLANS])
        self.planned()
        self.says("go ahead")
        self.assertEqual(len(self.jobs()), 1)
        self.assertIn("wouldn't have had the plan", self.notes()[-1])

    def test_a_held_part_keeps_its_plan(self):
        self.scenario(chat=[ASK, PARTS + job("one", ["old.txt"], "p1") + job("two", ["old.txt"], "p2")], claude=[PLANS, OK])
        self.planned()
        self.says("go ahead")
        self.until("done", "open")
        held = next(m for m in self.shown()["messages"] if m["kind"] == "held")
        self.post("chat/start", chat=self.chat, message=held["id"])
        self.until("done", "done")
        self.assertIn("90. helper 90", self.calls("claude")[-1]["prompt"])

    def test_a_new_plan_replaces_the_first(self):
        self.scenario(chat=[ASK, ASK, PARTS + job("one", ["old.txt"], "p1")], claude=[PLANS, dict(PLANS, answer="## Parts\nTHE SECOND PLAN\nRESULT: finished\nCHECKS: none"), OK])
        self.planned()
        self.says("differently, please")
        wait_for(lambda: len(self.plans()) == 2, what="the second plan")
        self.says("go ahead")
        self.until("done", "open")
        self.assertIn("THE SECOND PLAN", self.calls("claude")[-1]["prompt"])
        self.assertNotIn("90. helper 90", self.calls("claude")[-1]["prompt"])

    def test_a_new_chat_takes_an_open_plan_along(self):
        self.scenario(chat=[ASK, PARTS + job("one", ["old.txt"], "p1")], claude=[PLANS, OK])
        self.planned()
        old, text = self.chat, self.get("chat/carry?id=" + self.chat)["text"]
        self.chat = self.post("chat/send", chat=None, text="go ahead", **{"from": old, "note": text, "more": ""})["chat"]
        wait_for(lambda: not self.shown()["busy"], what="the answer")
        self.assertIn("90. helper 90", self.calls("chat")[-1]["prompt"])
        self.until("done", "open")
        self.assertIn("90. helper 90", self.calls("claude")[-1]["prompt"])

    def test_off_means_no_planning(self):
        self.set_config(savings={"plan_big_chat_work": False})
        self.scenario(chat=[ASK])
        self.says("split all the helpers")
        self.assertEqual(self.jobs(), [])
        self.assertNotIn("A PLAN FIRST", json.dumps(self.calls("chat")[0]["argv"]))

    def test_the_chat_is_told_how(self):
        self.scenario(chat=["Hello."])
        self.says("hi")
        self.assertIn("more than about 15 files", json.dumps(self.calls("chat")[0]["argv"]))


@unittest.skipUnless(CHROME, "needs Google Chrome")
class OnThePage(PageTest, PlanTest):
    def test_the_whole_plan_is_shown_under_its_card(self):
        self.scenario(chat=["A plan first.\n" + ASK], claude=[PLANS])
        self.planned()
        page = self.look("chat/" + self.chat)
        page.wait("!!document.querySelector('.plan-shown')")
        text = page.js("document.querySelector('.plan-shown').innerText")
        for words in ("Nothing has been changed yet", "helper 1", "helper 90", "<b>90</b>", "No part starts until you've answered"):
            self.assertIn(words, text)
        self.assertEqual(page.js("document.querySelectorAll('.plan-shown b').length"), 3)  # its headings, and nothing it wrote as a tag


del PageTest, ListTest, PlanTest


if __name__ == "__main__":
    unittest.main()
