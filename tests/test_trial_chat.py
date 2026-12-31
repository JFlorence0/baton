"""Trial chat through the real page, reader and subprocesses, with offline model transports."""
import json
import time
from datetime import timedelta
from unittest import mock

from app_helpers import wait_for
from helpers import FAKES
from picture_helpers import png
from test_ollama_chat import ChatPage, LOCAL, QUESTION, block
from test_ollama_protocol import end, frame, read, stream
from test_trial import GOOD, SETTINGS, START

from baton import chats, reader, trial


ASK = "Can I combine SSH, cd into the SoCal project directory, and running deploy.sh into one command?"
COMMAND = "ssh marina@coast.example.invalid 'cd /srv/socal/web && ./deploy.sh'"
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
        (self.project / DOC).write_text("Release guide\nssh marina@coast.example.invalid\ncd /srv/socal/web\n./deploy.sh\n")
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
        self.assertEqual(self.page.chats.chat_activity(str(self.project), LOCAL),
                         {"chat_replies": local, "chat_rerouted": rerouted})

    def test_socal_search_read_explain_and_verify_with_keep_going(self):
        trace = self.local()
        chat = self.post("send", text=ASK)["chat"]
        asked, reply = self.ended(chat)
        self.assertEqual(reply["model"], LOCAL)
        self.assertEqual(reply["text"], ANSWER + "\n\nSources: docs/release.md:2-4, deploy.sh:1-2")
        self.assertNotIn("qwen_trial", asked)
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
        self.assertNotIn(COMMAND, self.calls("chat")[-1]["prompt"])
        self.assertEqual(self.event(chat)["outcome"], "handoff")
        self.assertEqual(self.event(chat)["handoff_to"], "sonnet medium")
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
        self.assertEqual(self.ended(self.say(ASK, chat=chat))[-1]["text"], "Working.")
        self.assertFalse(self.calls("review"))
        self.activity(0, 0)

    def test_handoff_resumes_with_original_context_and_honors_cooldown(self):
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
        self.assertEqual((self.event(chat)["hosted_calls"], ended), (2, ["sonnet medium", "gpt-6.2-sol medium"]))  # the failed one and the backup
        first, resumed, backup = self.calls("chat")
        self.assertIn("--resume", resumed["argv"])
        for call in (resumed, backup):
            for text in (ASK, COMMAND, "Where is this documented?"):
                self.assertIn(text, call["prompt"])
            for private in ("private verdict", "Passing this", "qwen_trial", "unexpected-execution"):
                self.assertNotIn(private, call["prompt"])
        self.assertGreater(self.page.chats.all[chat]["first_back"], time.time())
        self.simulate("disconnect")
        self.assertEqual(self.ended(self.say(QUESTION, chat=chat))[-1]["text"], "Backup again.")
        self.assertIn("resume", self.calls("chat")[-1]["argv"])
        self.assertEqual(self.event(chat)["handoff_to"], "gpt-6.2-sol medium")
        self.activity(1, 2)

    def test_why_baton_ended_it_is_saved_before_the_grade_starts(self):
        self.scenario(chat=["Hosted."])
        self.simulate("disconnect")
        grade, saved = trial.judge, []

        def look(cfg, event, material, **more):
            file = self.home / "chats" / f"{event['source_id']}.json"  # what a restart would read now
            saved.extend(m["qwen_trial"] for m in json.loads(file.read_text())["messages"] if "qwen_trial" in m)
            return grade(cfg, event, material, **more)

        with mock.patch.object(trial, "judge", side_effect=look):
            self.ended(self.say(ASK))
        [pending] = saved
        self.assertEqual((pending["stopped"], pending["reviewer"]["status"]), ("tool_error", "pending"))

    def test_only_hosted_choice_disabled_or_limited_never_retries_ollama(self):
        self.set_config(chat={"first": "sonnet medium", "backup": LOCAL})
        self.scenario(chat=["limit"], review=[judge(HANDOFF)])
        self.simulate("disconnect")
        chat = self.say(ASK)
        self.assertIn("No chat model", self.ended(chat)[-1]["text"])
        self.assertEqual(self.event(chat)["hosted_calls"], 1)
        self.assertEqual(self.event(chat)["stopped"], "tool_error")  # why Baton ended it, apart from the grade
        self.assertEqual(json.loads(self.calls("review")[-1]["prompt"])["stopped"], "tool_error")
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
