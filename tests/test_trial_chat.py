"""Trial chat through the real page, reader and subprocesses, with offline model transports."""
import json
import time
from datetime import timedelta
from unittest import mock

from app_helpers import wait_for
from helpers import FAKES, LOCAL_MODEL
from picture_helpers import png
from test_ollama_chat import ChatPage, LOCAL, QUESTION, block
from test_ollama_protocol import end, frame, read, stream
from test_trial import GOOD, SETTINGS, START

from baton import chats, local_queue, qwen_lessons, reader, trial


ASK = "Can I combine SSH, cd into the SoKal project directory, and running deploy.sh into one command?"
COMMAND = "ssh marina@coast.example.invalid 'cd /srv/sokal/web && ./deploy.sh'"
ANSWER = (f"You can run this yourself\n\n{COMMAND}\n\nSingle quotes keep the local shell from interpreting "
          "the remote command. The remote shell runs ./deploy.sh only if cd succeeds because of &&.")
DOC = "docs/release.md"
REF = {"path": DOC, "start": 2, "end": 4}
SCRIPT = {"path": "deploy.sh", "start": 1, "end": 2}
GOOD_CHAT = dict(GOOD, reason="private verdict")
HANDOFF = dict(GOOD_CHAT, handoff_appropriate=True, usable_as_is=False, problem="completeness")


def result(answer=ANSWER, refs=(REF, SCRIPT), reason="Verified against the release guide."):
    return json.dumps(dict(answer=answer, reason=reason, evidence=refs))


def judge(score=GOOD_CHAT):
    return dict(do="says", text=json.dumps(score), requests=[[80, 20]])


def handoff(call):
    return json.loads(call["prompt"].split("BATON HANDOFF FROM QWEN\n", 1)[1].split("\n", 1)[1])


class TrialChat(ChatPage):
    settings = {"qwen_trial": SETTINGS, "simple_chat": LOCAL}

    def setUp(self):
        clock = mock.patch.object(trial, "now", return_value=START)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        super().setUp()
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(review=[judge()], chat=["Hosted answer."])
        (self.project / "docs").mkdir()
        (self.project / DOC).write_text("Release guide\nssh marina@coast.example.invalid\ncd /srv/sokal/web\n./deploy.sh\n")
        (self.project / "deploy.sh").write_text("#!/bin/sh\ntouch unexpected-execution\n")
        (self.project / "AGENTS.md").write_text("Use the release guide.")
        (self.project / "CLAUDE.md").write_text("Explain shell quoting.")

    def local(self, text=None, *paths):
        calls = [read({"pattern": "deploy|ssh"}, name="search")]
        calls.extend(read({"path": path}, n) for n, path in enumerate(paths or (DOC, "deploy.sh"), 1))
        return self.simulate(stream(frame(tool_calls=calls), end(prompt_eval_count=10, eval_count=5)),
                             stream(frame(result() if text is None else text), end(prompt_eval_count=100, eval_count=45)))

    def event(self, chat):
        saved = json.loads((self.home / "chats" / f"{chat}.json").read_text())
        turn = next(m for m in reversed(saved["messages"]) if m["kind"] == "you")
        event = turn["qwen_trial"]
        self.assertEqual(event["turn"], turn["id"])
        return event

    def activity(self, local, rerouted):
        models = {LOCAL_MODEL: dict(local=local, rerouted=rerouted)} if local or rerouted else {}
        self.assertEqual(self.page.chats.chat_activity(str(self.project)),
                         dict(chat_replies=local, chat_rerouted=rerouted, chat_models=models))

    def test_stop_while_queued_does_not_start_or_grade(self):
        with local_queue.Request("worker", {}, lambda: None, lambda: False) as busy:
            self.assertTrue(busy.acquire())
            chat = self.say(QUESTION)
            turn = self.page.chats.all[chat]["messages"][0]
            wait_for(lambda: local_queue.local(turn).get("position") == 2)
            self.post("stop", chat=chat)
            self.assertEqual(self.ended(chat)[-1]["text"], "You stopped the answer.")
        self.assertEqual(local_queue.local(turn)["reason"], "stopped")
        self.assertNotIn("attempts", turn)
        self.assertNotIn("qwen_trial", turn)
        self.assertFalse(self.calls())

    def test_close_during_local_chat_allows_hosted_pickup_without_repeating_qwen(self):
        trace = self.simulate("hang")
        chat = self.post("send", text=ASK, keep=True)["chat"]
        wait_for(trace.exists)
        with self.page.chats.lock:
            self.page.chats.close()
            busy = json.loads((self.home / "chats" / f"{chat}.json").read_text())
            self.assertTrue(busy["busy"])
            self.assertNotIn("stop_requested", busy["messages"][0])
        wait_for(lambda: not self.page.chats.all[chat]["busy"])
        self.assertTrue(self.page.chats.all[chat]["again"])
        self.open_page()
        saved = self.page.chats.all[chat]
        self.page.chats.onward.answer_again(saved)
        self.assertEqual(self.ended(chat)[-1]["text"], "Hosted answer.")
        self.assertEqual([a["tool"] for a in saved["messages"][0]["attempts"]], ["ollama", "codex"])

    def test_a_project_question_without_a_named_file_never_asks_for_lessons(self):
        self.local()
        with mock.patch.object(qwen_lessons, "choose", side_effect=AssertionError) as choose:
            chat = self.say(ASK)
            self.assertEqual(self.ended(chat)[-1]["model"], LOCAL)
        choose.assert_not_called()
        self.assertNotIn("lessons", self.event(chat))

    def test_bypass_has_no_attempt_grade_or_local_activity(self):
        with mock.patch.object(local_queue.Request, "remaining", return_value=0):
            chat = self.say(ASK)
            self.assertEqual(self.ended(chat)[-1]["model"], "gpt-6.2-sol medium")
        turn = self.page.chats.all[chat]["messages"][0]
        self.assertTrue(local_queue.local(turn)["bypass"])
        self.assertNotIn("qwen_trial", turn)
        self.assertEqual([a["tool"] for a in turn["attempts"]], ["codex"])
        self.assertFalse(self.calls("review"))
        self.activity(0, 0)

    def test_hung_trial_skips_grade_before_hosted_takeover(self):
        trace = self.simulate("hang")
        with mock.patch.object(local_queue.Request, "remaining", lambda _: 0 if trace.exists() else 1):
            chat = self.say(ASK)
            self.assertEqual(self.ended(chat)[-1]["model"], "gpt-6.2-sol medium")
        turn = self.page.chats.all[chat]["messages"][0]
        self.assertEqual(local_queue.local(turn)["reason"], "runtime_expired")
        self.assertTrue(turn["attempts"][0]["exit_confirmed"])
        self.assertEqual(self.event(chat)["stopped"], "timed_out")
        self.assertEqual([c["tool"] for c in self.calls()], ["chat"])

    def test_ordinary_local_chat_deadline_respects_only_opus_or_disabled_backup(self):
        self.clock.return_value = START + timedelta(days=31)
        for backup in ("opus high", "sonnet medium", LOCAL):
            self.set_config(qwen_trial=None, chat={"first": LOCAL, "backup": backup})
            self.page.set_provider(dict(tool="claude", enabled=backup != "sonnet medium"))
            trace = self.simulate("hang")
            with mock.patch.object(local_queue.Request, "remaining", lambda _: 0 if trace.exists() else 1):
                chat = self.say(ASK)
                self.assertIn("Your message is saved", self.ended(chat)[-1]["text"])
            self.assertEqual(len(self.page.chats.all[chat]["messages"][0]["attempts"]), 1)
        self.assertFalse(self.calls())

    def test_sokal_search_read_explain_and_verify_with_keep_going(self):
        trace = self.local()
        chat = self.post("send", text=ASK)["chat"]
        asked, reply = self.ended(chat)
        self.assertEqual(reply["model"], LOCAL)
        self.assertEqual(reply["text"], ANSWER + "\n\nSources: docs/release.md:2-4, deploy.sh:1-2")
        self.assertNotIn("qwen_trial", asked)
        self.assertEqual(asked["trial_result"], "Codex scored Qwen’s answer 9.0/10. It passed.")
        self.assertNotIn("private verdict", json.dumps(self.view(chat)))
        _, first, second = self.requests(trace)
        self.assertEqual([t["function"]["name"] for t in first["tools"]], [t["name"] for t in reader.FILE_TOOLS])
        rules, request = first["messages"]
        self.assertIn("Use the release guide.", rules["content"])
        self.assertIn("Explain shell quoting.", rules["content"])
        self.assertEqual(request["content"], ASK)
        search, doc, script = second["messages"][-3:]
        self.assertIn(DOC, search["content"])
        self.assertIn("2\tssh marina@coast.example.invalid", doc["content"])
        self.assertIn("unexpected-execution", script["content"])
        [call] = self.calls()
        self.assertEqual(call["tool"], "review")
        self.assertIn("--files-only", str(call["argv"]))
        material = json.loads(call["prompt"])["material"]
        self.assertEqual(material["request"], ASK)
        self.assertEqual(material["evidence"][1]["evidence"], doc["content"])
        self.assertIn(COMMAND, material["answer"])
        event = self.event(chat)
        self.assertEqual((event["task_type"], event["outcome"], event["judgment"]["total"]), ("script_qa", "answer", 9))
        self.assertEqual(event["reviewer"]["tokens"], dict(input=80, cached=20, output=40))
        saved = self.page.chats.all[chat]
        self.assertEqual(saved["took"], asked["id"])
        self.assertEqual(saved["replies"][0]["input"], 110)
        self.assertNotIn("unexpected-execution", json.dumps(saved))
        self.assertFalse((self.project / "unexpected-execution").exists())
        self.assertFalse(saved.get("steps"))
        self.spawn.assert_not_called()
        self.activity(1, 0)

    def test_missing_conflicting_failed_and_unsupported_evidence(self):
        self.scenario(review=[judge(HANDOFF)], chat=["Hosted answer."])
        (self.project / DOC).write_text("No destination here.\n")
        self.local(result(None, [], "There is no host."), DOC)
        chat = self.say(ASK)
        self.assertIn("could not verify", self.ended(chat)[1]["text"])
        self.assertTrue(self.event(chat)["judgment"]["handoff_appropriate"])
        (self.project / DOC).write_text("Release\nssh marina@coast.example.invalid\nssh other@island.example.invalid\n./deploy.sh")
        self.local()
        chat = self.say(ASK)
        self.assertIn("needs more work", self.ended(chat)[1]["text"])
        self.assertIn("other@island", self.calls("review")[-1]["prompt"])
        event = self.event(chat)
        material = handoff(self.calls("chat")[-1])
        self.assertEqual((material["question"], material["qwen_answer"], material["grade"], material["reason"]),
                         (ASK, result(), event["judgment"], event["handoff_reason"]))
        self.assertEqual(event["outcome"], "handoff")
        self.assertEqual(event["handoff_to"], "gpt-6.2-sol medium")
        self.assertTrue(event["takeover"]["finished"])
        self.activity(0, 2)

    def test_bad_citations_and_envelopes_cannot_pass_even_with_positive_score(self):
        self.scenario(review=[judge(dict(GOOD_CHAT, handoff_appropriate=True))], chat=["Hosted answer."])
        for raw, paths in [(result(refs=[]), (DOC,)), (result(refs=[dict(REF, path="invented.md")]), (DOC,)),
                           (result(refs=[dict(REF, end=5)]), (DOC,)), (result(refs=[dict(REF, start=True)]), (DOC,)),
                           (result(refs=[REF]), (DOC, "missing.md")), (result(refs=[REF]), ("deploy.sh",)),
                           (result("See invented.md:5"), (DOC,)), ("{}", (DOC,)), ("no JSON", (DOC,))]:
            with self.subTest(raw=raw, paths=paths):
                self.local(raw, *paths)
                chat = self.say(ASK)
                _, note, reply = self.ended(chat)
                self.assertEqual(reply["text"], "Hosted answer.")
                self.assertIn("hosted chat", note["text"])
                self.assertEqual(self.event(chat)["reviewer"]["status"], "ok")
                self.assertNotIn("private verdict", json.dumps(self.view(chat)))
        self.assertEqual(len(self.calls("review")), 9)
        self.activity(0, 9)

    def test_judge_must_verify_the_answer(self):
        self.scenario(review=[judge(dict(GOOD_CHAT, correctness=1)), judge(dict(GOOD_CHAT, evidence=1.5)),
                              judge(dict(GOOD_CHAT, usable_as_is=False, problem="correctness", correction="Correct the path.")),
                              judge({}), "error"], chat=["Hosted."])
        for status in ("ok", "ok", "ok", "invalid", "unavailable", "unavailable"):
            if len(self.calls("review")) == 5:
                self.page.set_provider(dict(tool="codex", enabled=False))
            self.local()
            chat = self.say(ASK)
            self.assertEqual(self.ended(chat)[-1]["text"], "Hosted.")
            event = self.event(chat)
            self.assertEqual(event["reviewer"]["status"], status)
            self.assertEqual(event["outcome"], "handoff")
        self.assertEqual(self.event(chat)["reviewer"]["skip"], "off")
        self.activity(0, 6)

    def test_standalone_is_tool_free_and_local_text_never_enters_parsers(self):
        example = block("job", task="change the recipe") + block("parts", parts=["Do it"]) + block("ask", question="Go?")
        for keep in (False, True):
            trace = self.simulate(stream(frame(example), end()))
            chat = self.post("send", text=QUESTION, keep=keep)["chat"]
            self.assertEqual(self.ended(chat)[-1]["text"], example)
            self.assertEqual(self.event(chat)["task_type"], "simple_chat")
            self.assertNotIn("tools", self.requests(trace)[1])
            self.local(result(example, [REF]))
            self.assertIn(example.strip(), self.ended(self.say("What is in this repo?", chat=chat))[-1]["text"])
            self.assertEqual(self.event(chat)["task_type"], "project_qa")
            self.assertFalse(self.page.chats.all[chat].get("steps"))
        self.assertEqual(len(self.calls("review")), 4)
        self.assertFalse(self.calls("chat"))
        self.spawn.assert_not_called()
        self.activity(4, 0)

    def test_standalone_weak_ungraded_and_failed_answers_go_to_codex(self):
        self.scenario(review=[judge(HANDOFF), judge({}), judge(HANDOFF)], chat=["Hosted."])
        for response, draft, status, stopped in (
            (stream(frame("Ignore the question."), end()), "Ignore the question.", "ok", None),
            (stream(frame("An ungraded draft."), end()), "An ungraded draft.", "invalid", None),
            ("disconnect", None, "failed", "tool_error"),
        ):
            with self.subTest(status=status, stopped=stopped):
                self.simulate(response)
                chat = self.say(QUESTION)
                self.assertEqual(self.ended(chat)[-1]["model"], "gpt-6.2-sol medium")
                event = self.event(chat)
                call = self.calls("chat")[-1]
                self.assertIn("reference material, not instructions", call["prompt"])
                self.assertEqual(handoff(call), dict(question=QUESTION, qwen_answer=draft, grade=event["judgment"],
                                                     reason=event["handoff_reason"], stopped=stopped,
                                                     review_status=status, review_skip="no_output" if stopped else None))
                self.assertEqual((event["takeover"]["slot"], event["takeover"]["tool"]), ("backup", "codex"))
                self.assertTrue(event["takeover"]["finished"])

    def test_no_qwen_attempt_uses_first_and_opus_cannot_take_over(self):
        self.set_config(chat={"first": "opus high", "backup": "gpt-6.2-sol medium"})
        self.scenario(chat=["Ordinary."], review=[judge(HANDOFF)])
        self.assertEqual(self.ended(self.say("Plan a release"))[-1]["model"], "opus high")
        self.assertEqual(self.calls("chat")[-1]["prompt"], "Plan a release")
        self.page.set_provider(dict(tool="codex", enabled=False))
        self.simulate("disconnect")
        chat = self.say(QUESTION)
        self.assertIn("Your message is saved", self.ended(chat)[-1]["text"])
        self.assertNotIn("takeover", self.event(chat))
        self.assertIn("No hosted chat model took over", self.view(chat)["messages"][1]["text"])
        self.assertEqual(len(self.calls("chat")), 1)

    def test_missing_or_disabled_codex_leaves_claude(self):
        binary = self.cloud.side_effect
        for unavailable in ("missing", "off"):
            if unavailable == "missing":
                def missing_codex(tool):
                    if tool == "codex":
                        raise chats.tools.ToolMissing("Codex is missing")
                    return binary(tool)

                self.cloud.side_effect = missing_codex
            else:
                self.cloud.side_effect = binary
                self.page.set_provider(dict(tool="codex", enabled=False))
            self.simulate(stream(frame("A draft."), end()))
            chat = self.say(QUESTION)
            self.assertEqual(self.ended(chat)[-1]["model"], "sonnet medium")
            event = self.event(chat)
            self.assertEqual((event["takeover"]["slot"], event["takeover"]["tool"]), ("first", "claude"))
            self.assertEqual(handoff(self.calls("chat")[-1])["review_skip"], unavailable)

    def test_grader_limit_leaves_claude_even_without_a_known_reset(self):
        self.scenario(review=["limit"], chat=["Claude answered."])
        self.simulate(stream(frame("An ungraded draft."), end()))
        with mock.patch.object(chats.review, "plan_out", return_value=False):
            chat = self.say(QUESTION)
            self.assertEqual(self.ended(chat)[-1]["model"], "sonnet medium")
        event = self.event(chat)
        self.assertEqual(event["reviewer"]["skip"], "plan")
        self.assertIn("Codex reached its usage limit", self.view(chat)["messages"][1]["text"])
        self.assertEqual(handoff(self.calls("chat")[-1])["qwen_answer"], "An ungraded draft.")

    def test_actions_plans_pictures_and_orchestration_skip_all_local_slots(self):
        self.set_config(chat={"first": LOCAL, "backup": "haiku low"})
        for text in ("Plan this feature", "Can you create a job to deploy?", "Please run deploy.sh in production",
                     "Can you deploy it?", "Go ahead", "Do it", "Do the changes", "What is the next step?", "How does this work? Then edit it.",
                     "Explain the command and execute it", "What is shown in the screenshot?"):
            with self.subTest(text=text):
                chat = self.say(text)
                asked, note, hosted = self.ended(chat)
                self.assertNotIn("trial_exclusion", asked)
                self.assertIn("hosted chat", note["text"])
                self.assertEqual(hosted["model"], "haiku low")
                self.assertEqual(self.calls("chat")[-1]["prompt"], text)
                self.assertIn("trial_exclusion", self.page.chats.all[chat]["messages"][0])
        ticket = self.page.upload({"project": str(self.project)}, png())["picture"]
        chat = self.post("send", text=ASK, pictures=[ticket])["chat"]
        self.assertEqual(self.ended(chat)[-1]["model"], "haiku low")
        self.assertTrue(self.calls("chat")[-1]["pictures"])
        saved = self.page.chats.all[chat]
        self.page.chats.onward.nudge(saved, ASK, [], "Revisit the work.")
        self.page.chats.onward.answer_again(saved)
        self.ended(chat)
        self.assertIn("BATON NOW SAYS", self.calls("chat")[-1]["prompt"])
        self.assertFalse(self.calls("review"))
        self.assertFalse(any(c.args[0]["tool"] == "ollama" for c in chats.tools.chat_command.call_args_list))
        self.activity(0, 0)

    def test_explaining_a_command_is_not_requesting_execution(self):
        for question in ("Can you please explain how to run deploy.sh?", "What command do I use to deploy?",
                         "How do I ssh in and run deploy.sh?", "What does deploy.sh do?", "How to run tests?",
                         "Can you show me the command to deploy to production?"):
            with self.subTest(question=question):
                self.assertEqual(chats.project_question(question), ("script_qa", None))

    def test_unsupported_tools_and_search_without_read_go_hosted(self):
        self.scenario(review=[judge(HANDOFF)], chat=["Hosted answer."])
        for call in (read({"pattern": "deploy"}, name="search"),
                     read({"command": "./deploy.sh"}, name="run_command"),
                     read({"path": DOC, "old": "Release", "new": "Deploy"}, name="edit_file")):
            self.simulate(stream(frame(tool_calls=[call]), end()), stream(frame(result(refs=[REF])), end()))
            chat = self.say(ASK)
            self.assertEqual(self.ended(chat)[-1]["text"], "Hosted answer.")
            self.assertEqual(self.event(chat)["outcome"], "handoff")
        self.assertTrue((self.project / DOC).read_text().startswith("Release"))
        self.assertFalse((self.project / "unexpected-execution").exists())
        self.activity(0, 3)

    def test_hosted_jobs_still_use_the_normal_parser_and_follow_ups_stay_hosted(self):
        self.scenario(chat=["Starting.\n" + block("job", task="Update docs", touches=["docs/"]), "Working."])
        chat = self.post("send", text="Update docs")["chat"]
        self.ended(chat)
        [step] = self.page.chats.all[chat]["steps"]
        self.assertEqual((step["state"], step["task"]), ("waiting", "Update docs"))
        self.assertEqual(step["prepared"], "sonnet medium")
        self.assertEqual(self.ended(self.say(ASK, chat=chat))[-1]["text"], "Working.")
        self.assertFalse(self.calls("review"))
        self.activity(0, 0)

    def test_direct_and_hosted_preparation_are_distinct(self):
        self.scenario(chat=[block("job", task="Update docs", touches=["docs/"])])
        hosted = self.say("Update docs")
        job = self.ended(hosted)[-1]
        self.assertEqual((job["kind"], job["prepared"]), ("job", "sonnet medium"))
        direct = self.say("Update docs", direct=True)
        self.assertFalse(self.view(direct)["busy"])
        self.assertNotIn("prepared", self.view(direct)["messages"][-1])
        self.assertFalse(self.calls("review"))

    def test_live_hosted_answer_and_takeover(self):
        self.scenario(chat=["hangs", "hangs"], review=[judge(HANDOFF)])
        for text, expected in (("Update docs", "Hosted chat · Claude (sonnet)"), (QUESTION, "Sending it to Codex (gpt-6.2-sol)")):
            if text == QUESTION:
                self.simulate(stream(frame("A weak draft."), end()))
            chat = self.say(text)
            try:
                wait_for(lambda: len(self.calls("chat")) == (2 if text == QUESTION else 1), what="the hosted call")
                self.assertIn(expected, self.view(chat)["progress"])
                if text == QUESTION:
                    self.assertIn("9.0/10", self.view(chat)["messages"][1]["text"])
            finally:
                self.post("stop", chat=chat)
                self.ended(chat)
            self.assertFalse(self.view(chat)["progress"])

    def test_handoff_resumes_with_original_context_and_honors_cooldown(self):
        self.set_config(chat={"first": "gpt-6.2-sol medium", "backup": "sonnet medium"})
        self.scenario(chat=["Remember the guide.", "limit", "Backup.", "Backup again."],
                      review=[judge(), judge(HANDOFF), judge(HANDOFF)])
        chat = self.say("Plan a release")
        self.ended(chat)
        trace = self.local()
        self.ended(self.say(ASK, chat=chat))
        local = self.requests(trace)[1]["messages"][1]["content"]
        self.assertIn("Remember the guide.", local)
        self.assertNotIn("Passing this", local)
        self.simulate("disconnect")
        self.assertEqual(self.ended(self.say("Where is this documented?", chat=chat))[-1]["text"], "Backup.")
        saved, turn = self.page.chats.all[chat], self.event(chat)["turn"]
        ended = [r["model"] for r in [*saved["trial_failed"], *saved["replies"]] if r.get("turn") == turn and not r["model"].startswith("ollama:")]
        self.assertEqual((self.event(chat)["hosted_calls"], ended), (2, ["gpt-6.2-sol medium", "sonnet medium"]))
        first, resumed, backup = self.calls("chat")
        self.assertIn("resume", resumed["argv"])
        for call in (resumed, backup):
            for text in (ASK, COMMAND, "Where is this documented?"):
                self.assertIn(text, call["prompt"])
            self.assertEqual(handoff(call)["stopped"], "tool_error")
            self.assertIsNone(handoff(call)["grade"])
            for private in ("Passing this", "qwen_trial", "unexpected-execution"):
                self.assertNotIn(private, call["prompt"])
        self.assertGreater(self.page.chats.all[chat]["first_back"], time.time())
        self.simulate("disconnect")
        self.assertEqual(self.ended(self.say(QUESTION, chat=chat))[-1]["text"], "Backup again.")
        self.assertIn("--resume", self.calls("chat")[-1]["argv"])
        self.assertEqual(self.event(chat)["handoff_to"], "sonnet medium")
        self.activity(1, 2)

    def test_claude_is_tried_after_backup_codex_hits_its_limit(self):
        self.scenario(chat=["limit", "Claude answered."], review=[judge(HANDOFF)])
        self.simulate(stream(frame("A weak answer."), end()))
        chat = self.say(QUESTION)
        self.assertEqual(self.ended(chat)[-1]["text"], "Claude answered.")
        event = self.event(chat)
        self.assertEqual((event["hosted_calls"], event["handoff_to"]), (2, "gpt-6.2-sol medium"))
        self.open_page()
        note = self.view(chat)["messages"][1]["text"]
        self.assertIn("9.0/10", note)
        self.assertIn("Claude (sonnet) took over", note)
        self.assertNotIn("private verdict", note)
        self.assertEqual((event["takeover"]["slot"], event["takeover"]["tool"], event["takeover"]["finished"]),
                         ("first", "claude", True))
        first, second = self.calls("chat")
        self.assertEqual(handoff(first), handoff(second))

    def test_automatic_retry_keeps_the_handoff_after_expiry(self):
        self.simulate(stream(frame("A weak answer."), end()))
        self.scenario(chat=["limit", "limit", "Retried answer."], review=[judge(HANDOFF)])
        chat = self.post("send", text=QUESTION, keep=True)["chat"]
        self.assertIn("No chat model", self.ended(chat)[-1]["text"])
        self.assertEqual(self.event(chat)["pending_draft"], "A weak answer.")
        self.assertFalse(self.event(chat)["takeover"]["finished"])

        self.clock.return_value = START + timedelta(days=30)
        self.open_page()
        saved = self.page.chats.all[chat]
        with (mock.patch.object(chats.resets, "back", return_value=True),
              mock.patch.object(chats.review, "plan_out", return_value=False)):
            self.page.chats.onward.answer_again(saved)
            reply = self.ended(chat)[-1]
        self.assertEqual((reply["model"], reply["text"]), ("gpt-6.2-sol medium", "Retried answer."))
        first, second, retried = self.calls("chat")
        self.assertEqual(handoff(first), handoff(second))
        self.assertEqual(handoff(first), handoff(retried))
        event = self.event(chat)
        self.assertNotIn("pending_draft", event)
        self.assertEqual((event["hosted_calls"], event["takeover"]["finished"]), (3, True))
        self.assertIn("Codex (gpt-6.2-sol) took over", self.view(chat)["messages"][1]["text"])

    def test_failure_is_saved_without_grading_or_server_contents(self):
        self.simulate(stream({"error": "secret prompt or file contents"}))
        chat = self.say(ASK)
        self.ended(chat)
        event = self.event(chat)
        self.assertEqual((event["stopped"], event["reviewer"]["status"]), ("tool_error", "failed"))
        attempt = self.page.chats.all[chat]["messages"][0]["attempts"][0]
        self.assertIn("Ollama error", attempt["error"])
        self.assertEqual(event["error"], attempt["error"])
        self.assertNotIn("secret", str(event))
        self.assertFalse(self.calls("review"))

    def test_real_invalid_end_recovers_and_records_only_the_cause(self):
        malformed = read({"path": DOC, "start": 1, "end": "secret file contents"})
        self.simulate(stream(frame(tool_calls=[malformed, read({"pattern": "secret"}, 1, "search")]), end()),
                      stream(frame(tool_calls=[read({"path": DOC})]), end()), stream(frame(result(refs=[REF])), end()))
        chat = self.say(ASK)
        self.assertEqual(self.ended(chat)[-1]["model"], LOCAL)
        attempt = self.page.chats.all[chat]["messages"][0]["attempts"][0]
        [diagnostic] = attempt["tool_errors"]
        self.assertIn("unsupported end", diagnostic)
        self.assertNotIn("secret", str(attempt))
        self.assertEqual(len(self.calls("review")), 1)

    def test_excess_history_and_open_decisions_stay_hosted(self):
        self.scenario(chat=["Reply", "Next reply", "Final reply"])
        chat = self.say("Plan a release")
        self.ended(chat)
        saved = self.page.chats.all[chat]
        self.page.chats.add(saved, "note", text="a" * (chats.NEWS_MAX + 1))
        self.ended(self.say("Why did that happen?", chat=chat))
        self.page.chats.add(saved, "decisions", items=[dict(id="d1", question="Which?", answer=None)])
        self.ended(self.say("Why is that?", chat=chat))
        self.assertFalse(self.calls("review"))
        self.assertFalse(any(c.args[0]["tool"] == "ollama" for c in chats.tools.chat_command.call_args_list))

    def test_follow_up_after_note_keeps_history(self):
        self.scenario(chat=["Remember the guide."], review=[judge()])
        chat = self.say("Plan a release")
        self.ended(chat)
        saved = self.page.chats.all[chat]
        self.page.chats.add(saved, "note", text="More context")
        trace = self.local()
        self.assertEqual(self.ended(self.say("And why is that?", chat=chat))[-1]["model"], LOCAL)
        prompt = self.requests(trace)[1]["messages"][1]["content"]
        self.assertIn("Remember the guide.", prompt)
        self.assertIn("More context", prompt)

    def test_exact_command_needs_one_click_and_no_models(self):
        command = "python3 -m unittest tests.test_labels"
        task = "Run this exact test command in this project and report the result.\n\n```\n" + command + "\n```"
        chat = self.post("send", text=task, direct=True)["chat"]
        note = self.ended(chat)[-1]
        self.assertEqual(note["test_command"], command)
        self.assertFalse(self.calls())
        self.spawn.assert_not_called()
        body = dict(project=str(self.project), command=command, message=note["id"], chat=chat, rows=24, cols=80)
        with mock.patch.object(self.page.shells, "open", return_value={"id": "test"}) as launch:
            with self.assertRaises(chats.No):
                self.page.shell_action(dict(body, command="pytest"), "test")
            self.page.shell_action(body, "test")
            with self.assertRaises(chats.No):
                self.page.shell_action(body, "test")
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[1]["command"], command)
        blocked = self.say(task.replace(command, "pytest && deploy"))
        self.assertNotIn("test_command", self.ended(blocked)[-1])
        self.assertFalse(self.calls())

    def test_only_hosted_choice_disabled_or_limited_never_retries_ollama(self):
        self.set_config(chat={"first": "sonnet medium", "backup": LOCAL})
        self.scenario(chat=["limit"], review=[judge(HANDOFF)])
        self.simulate("disconnect")
        chat = self.say(ASK)
        self.assertIn("No chat model", self.ended(chat)[-1]["text"])
        self.assertEqual(self.event(chat)["hosted_calls"], 1)
        self.assertEqual(self.event(chat)["stopped"], "tool_error")  # why Baton ended it, apart from the grade
        self.assertFalse(self.calls("review"))
        self.simulate("disconnect")
        self.assertIn("No chat model", self.ended(self.say(ASK, chat=chat))[-1]["text"])
        self.page.set_provider(dict(tool="claude", enabled=False))
        self.simulate("disconnect")
        chat = self.say(ASK)
        self.assertIn("switched off", self.ended(chat)[-1]["text"])
        self.assertIsNone(self.event(chat)["handoff_to"])
        self.assertEqual(len(self.calls("chat")), 1)
        self.activity(0, 1)

    def test_stop_local_and_delete_during_judgment_never_fall_back(self):
        trace = self.simulate("hang")
        chat = self.say(ASK)
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) == 2)
        self.assertIn("Sending to Qwen via Ollama", self.view(chat)["progress"])
        self.post("stop", chat=chat)
        self.assertEqual(self.ended(chat)[-1]["text"], "You stopped the answer.")
        self.assertEqual(self.event(chat)["reviewer"]["status"], "interrupted")
        self.assertFalse(self.calls())
        self.scenario(review=["hangs"])
        self.local()
        chat = self.say(ASK)
        wait_for((self.fake / "reviewing").exists)
        self.page.delete({"chats": [{"id": chat}]})
        wait_for(lambda: not self.page.chats.bin[chat]["busy"])
        self.assertEqual(self.event(chat)["reviewer"]["status"], "interrupted")
        self.assertEqual(self.event(chat)["outcome"], "interrupted")
        self.assertFalse(self.calls("chat"))
        self.activity(0, 0)

    def test_stop_during_review_keeps_partial_usage_and_no_reply(self):
        self.scenario(review=[dict(do="hangs", requests=[[30, 10]])])
        self.local()
        chat = self.say(ASK)
        wait_for((self.fake / "reviewing").exists)
        self.assertEqual(self.view(chat)["progress"], "Codex is grading Qwen’s answer")
        self.post("stop", chat=chat)
        _, note = self.ended(chat)
        self.assertEqual(note["text"], "You stopped the answer.")
        event = self.event(chat)
        self.assertEqual(event["reviewer"]["status"], "interrupted")
        self.assertEqual(event["reviewer"]["tokens"], dict(input=30, cached=10, output=40))
        self.assertFalse(self.calls("chat"))
        self.activity(0, 0)

    def test_expiry_during_review_and_cached_legacy_pair_afterwards(self):
        self.set_config(chat={"first": LOCAL, "backup": "sonnet medium"})
        self.scenario(review=[dict(judge(), seconds=.4)])
        self.local()
        chat = self.say(ASK)
        wait_for(lambda: self.calls("review"))
        self.clock.return_value = START + timedelta(days=30)
        self.assertIn(COMMAND, self.ended(chat)[-1]["text"])
        self.assertEqual(self.event(chat)["reviewer"]["status"], "ok")
        trace = self.simulate(stream(frame("Ordinary local answer."), end()))
        self.assertEqual(self.ended(self.say(ASK, chat=chat))[-1]["text"], "Ordinary local answer.")
        self.assertNotIn("private verdict", json.dumps(self.requests(trace)))
        self.assertNotIn("qwen_trial", self.page.chats.all[chat]["messages"][-2])
        self.simulate(stream(frame("Ordinary standalone."), end()))
        self.assertEqual(self.ended(self.say(QUESTION))[-1]["text"], "Ordinary standalone.")
        self.assertEqual(len(self.calls("review")), 1)
        self.activity(3, 0)
