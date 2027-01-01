"""The app's page actions with real saved chats and Ollama subprocesses, entirely offline."""
import json
import os
import shutil
import time
from unittest import mock

from app_helpers import wait_for
from helpers import BatonTest, FAKES, ROOT
from picture_helpers import png
from test_ollama_protocol import MODEL, SHOW, end, frame, read, stream

from baton import app, chats, config, reader, tools


LOCAL = f"ollama:{MODEL} default"
QUESTION = "what is dykstra's algorithm"


def block(kind, **content):
    return f"```baton-{kind}\n{json.dumps(content)}\n```\n"


class ChatPage(BatonTest):
    settings = {"chat": {"first": LOCAL, "backup": LOCAL}}

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        self.home = self.project / "private"
        self.set_config(**self.settings)
        env = mock.patch.dict(os.environ, self.env())
        env.start()
        self.addCleanup(env.stop)
        binary = mock.patch.object(tools, "binary", side_effect=AssertionError("cloud model invoked"))
        self.cloud = binary.start()
        self.addCleanup(binary.stop)
        command = tools.chat_command
        self.turns = []

        def simulate(*args, **kwargs):
            cmd = command(*args, **kwargs)
            if args[0]["tool"] != "ollama":
                return cmd  # only tests that explicitly enable the fake cloud tools
            self.assertEqual(cmd[2], str(ROOT / "baton" / "ollama.py"))
            script, trace = self.turns.pop(0)
            cmd[2:3] = [str(FAKES / "ollama.py"), "--trace", str(trace), str(script)]
            return cmd

        runner = mock.patch.object(tools, "chat_command", side_effect=simulate)
        runner.start()
        self.addCleanup(runner.stop)
        self.open_page()

    def open_page(self):
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)
        self.page.chats.heard = lambda *args: None
        self.spawn = mock.Mock(return_value=mock.Mock(wait=lambda: 0))
        self.page.chats.onward.spawn = self.spawn

    def simulate(self, *replies, show=SHOW):
        script = self.fake / f"turn-{len(list(self.fake.glob('turn-*')))}"
        script.write_text(json.dumps([show, *replies]))
        trace = script.with_suffix(".trace")
        self.turns.append((script, trace))
        return trace

    def requests(self, trace):
        rows = [json.loads(line) for line in trace.read_text().splitlines()]
        for i, (headers, _) in enumerate(rows):
            path = "/api/chat" if i else "/api/show"
            self.assertTrue(headers.startswith(f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:11434"))
            self.assertNotIn("authorization", headers.lower())
        return [body for _, body in rows]

    def post(self, what, **body):
        return self.page.act(f"api/chat/{what}", dict(project=str(self.project), **body))

    def say(self, text, **body):
        return self.post("send", text=text, keep=False, **body)["chat"]

    def view(self, chat):
        return app.App.READS["api/chat"](self.page, {"id": chat})

    def ended(self, chat):
        def done():
            shown = self.view(chat)
            return shown if not shown["busy"] else None

        return wait_for(done, what="the page chat reply")["messages"]


class SimpleChat(ChatPage):
    settings = {"simple_chat": LOCAL}

    def pair(self, *answers):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=list(answers))

    def test_project_opt_in_and_validation(self):
        own = config.load(ROOT)
        self.assertEqual(own["simple_chat"], own["routes"]["bulk"]["first"])
        self.assertEqual(own["simple_chat"], LOCAL)
        self.assertEqual(own["chat"], config.load(self.tmp)["chat"])
        self.assertIsNone(config.load(self.tmp)["simple_chat"])
        for value in ("sonnet low", "stop", "ollama:bad! default", True):
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError, "simple_chat"):
                config.validate(dict(own, simple_chat=value))

    def test_standalone_question_goes_straight_to_qwen(self):
        trace = self.simulate(stream(frame("A projection algorithm."), end(prompt_eval_count=20, eval_count=5)))
        chat = self.post("send", text=QUESTION)["chat"]  # page default, keep going on
        asked, answer = self.ended(chat)
        self.assertEqual((answer["kind"], answer["model"], answer["text"]), ("chat", LOCAL, "A projection algorithm."))
        show, request = self.requests(trace)
        self.assertEqual(show, {"model": MODEL})
        self.assertEqual(request["messages"][-1], {"role": "user", "content": QUESTION})
        self.assertNotIn("tools", request)
        saved = self.page.chats.all[chat]
        self.assertEqual(saved["took"], asked["id"])
        self.assertEqual(saved["replies"][0]["model"], LOCAL)
        self.assertEqual((saved["sessions"], saved["first_back"]), ({}, 0))
        self.assertFalse(saved.get("steps"))
        self.assertFalse((self.home / "limits.jsonl").exists())
        self.cloud.assert_not_called()
        self.spawn.assert_not_called()

    def test_simple_reply_cannot_start_work(self):
        for keep in (True, False):
            self.simulate(stream(frame("Example:\n" + block("job", task="change the recipe")), end()))
            chat = self.post("send", text="How does photosynthesis work?", keep=keep)["chat"]
            self.assertEqual([m["kind"] for m in self.ended(chat)], ["you", "chat"])
            self.assertFalse(self.page.chats.all[chat].get("steps"))
        self.cloud.assert_not_called()
        self.spawn.assert_not_called()

    def test_fallback_resumes_sessions_and_respects_usage_limits(self):
        self.pair("The recipe uses peas.", "limit", "From backup.", "Still here.")
        chat = self.say("Read the recipe")
        self.ended(chat)
        saved = self.page.chats.all[chat]
        session = dict(saved["sessions"]["first"])
        trace = self.simulate(stream(frame("A projection algorithm."), end()))
        self.ended(self.say(QUESTION, chat=chat))
        self.assertNotIn("peas", json.dumps(self.requests(trace)))
        self.assertEqual(saved["sessions"], {"first": session})

        failed = self.simulate(stream(frame("partial answer")))
        messages = self.ended(self.say("What is entropy?", chat=chat))
        self.assertEqual(len(self.requests(failed)), 2)
        self.assertNotIn("partial answer", json.dumps(messages))
        self.assertIn("sonnet medium hit its usage limit", messages[-2]["text"])
        self.assertEqual(messages[-1]["model"], "gpt-6.2-sol medium")
        _, resumed, backup = self.calls("chat")
        self.assertIn("--resume", resumed["argv"])
        for text in (QUESTION, "A projection algorithm.", "What is entropy?"):
            self.assertIn(text, resumed["prompt"])
            self.assertIn(text, backup["prompt"])
        back = saved["first_back"]
        self.assertGreater(back, time.time())
        missing = self.simulate(show=(404, "application/json", '{"error":"model not found"}'))
        answer = self.ended(self.say("Who was Ada Lovelace?", chat=chat))[-1]
        self.assertEqual(len(self.requests(missing)), 1)
        self.assertEqual((answer["model"], answer["text"]), ("gpt-6.2-sol medium", "Still here."))
        self.assertIn("resume", self.calls("chat")[-1]["argv"])
        self.assertEqual(saved["first_back"], back)
        self.spawn.assert_not_called()

    def test_stopping_local_does_not_fall_back(self):
        trace = self.simulate("hang")
        chat = self.say(QUESTION)
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) == 2, what="local question")
        self.assertEqual(self.view(chat)["model"], LOCAL)
        self.post("stop", chat=chat)
        self.assertEqual(self.ended(chat)[-1]["text"], "You stopped the answer.")
        self.cloud.assert_not_called()

    def test_disconnected_server_uses_custom_pair_without_marking_it_away(self):
        self.set_config(chat={"first": "haiku low", "backup": "gpt-6-luna medium"})
        self.pair("From the first choice.")
        trace = self.simulate("disconnect")
        chat = self.say(QUESTION)
        _, answer = self.ended(chat)
        self.assertEqual(len(self.requests(trace)), 2)
        self.assertEqual((answer["model"], answer["text"]), ("haiku low", "From the first choice."))
        self.assertEqual(self.page.chats.all[chat]["first_back"], 0)
        self.assertFalse((self.home / "limits.jsonl").exists())

    def test_job_and_plan_follow_ups_stay_with_the_pair(self):
        self.pair("On it.\n" + block("job", task="change the recipe"), "Project answer.")
        chat = self.say("Change the recipe")
        self.ended(chat)
        self.spawn.assert_called_once()
        self.assertEqual(self.ended(self.say(QUESTION, chat=chat))[-1]["model"], "sonnet medium")
        other = self.post("send", text="Discuss the recipe")["chat"]
        self.ended(other)
        saved = self.page.chats.all[other]
        self.page.chats.onward.nudge(saved, QUESTION, [], "Revisit the work.")
        self.page.chats.onward.answer_again(saved)
        self.ended(other)
        self.assertIn("BATON NOW SAYS", self.calls("chat")[-1]["prompt"])
        saved["plan"] = {"run": "previous", "list": None}
        self.assertEqual(self.ended(self.say(QUESTION, chat=other))[-1]["model"], "sonnet medium")
        self.assertTrue(all(c.args[0]["tool"] == "claude" for c in tools.chat_command.call_args_list))

    def test_project_work_and_context_stay_with_the_pair(self):
        self.pair("Project answer.")
        for text in ("What is Baton?", "What is in this repo?", "Explain our routing", "What is in src/main.py?",
                     "What is entropy and implement it", "Run the tests", "Make a chart", "What is the next step?",
                     "What is that?", "What is the job status?", "What is shown in the screenshot?",
                     "What is the default model?", "How does routing work?", "What is loadSettings?"):
            with self.subTest(text=text):
                self.assertEqual(self.ended(self.say(text))[-1]["model"], "sonnet medium")
        ticket = self.page.upload({"project": str(self.project)}, png())["picture"]
        chat = self.say(QUESTION, pictures=[ticket])
        self.assertEqual(self.ended(chat)[-1]["model"], "sonnet medium")
        self.assertTrue(self.calls("chat")[-1]["pictures"])
        carried = self.say(QUESTION, **{"from": chat, "note": "Use the earlier recipe"})
        self.assertEqual(self.ended(carried)[-1]["model"], "sonnet medium")
        self.page.chats.add(self.page.chats.all[chat], "report", job="previous", status="done", text="Ready.")
        self.assertEqual(self.ended(self.say(QUESTION, chat=chat))[-1]["model"], "sonnet medium")
        self.assertTrue(all(c.args[0]["tool"] == "claude" for c in tools.chat_command.call_args_list))

    def test_without_opt_in_the_pair_still_answers(self):
        self.set_config(simple_chat=None)
        self.pair("Regular answer.")
        self.assertEqual(self.ended(self.say(QUESTION))[-1]["model"], "sonnet medium")
        tools.chat_command.assert_called_once()


class LocalChat(ChatPage):
    def test_read_tool_history_and_restart_with_a_new_tag(self):
        (self.project / "recipe").write_text("fresh peas")
        trace = self.simulate(
            stream(frame(tool_calls=[read('{"pa')]), frame(tool_calls=[{"function": {"arguments": 'th":"recipe"}'}}]),
                   end(prompt_eval_count=100, eval_count=5)),
            stream(frame(thinking="private model thoughts"), frame("The recipe has "), frame("fresh peas."),
                   end(prompt_eval_count=130, eval_count=10)))
        chat = self.say("Read the recipe")
        messages = self.ended(chat)
        self.assertEqual(messages[-1]["text"], "The recipe has fresh peas.")
        self.assertEqual(messages[-1]["model"], LOCAL)
        saved = self.page.chats.all[chat]
        self.assertEqual(saved["sessions"], {})
        self.assertEqual({k: saved["replies"][-1][k] for k in ("input", "output", "size")},
                         {"input": 230, "output": 15, "size": 130})
        show, first, second = self.requests(trace)
        self.assertEqual(show, {"model": MODEL})
        self.assertEqual([t["function"]["name"] for t in first["tools"]], [t["name"] for t in reader.TOOLS])
        self.assertEqual(first["messages"][0]["role"], "system")
        self.assertEqual(first["messages"][1]["content"], "Read the recipe")
        self.assertEqual(second["messages"][:2], first["messages"])
        self.assertEqual(second["messages"][-1], {"role": "tool", "tool_name": "read_file", "content": "1\tfresh peas"})
        self.assertNotIn("private model thoughts", json.dumps(messages))

        self.page.chats.add(saved, "report", job="previous", status="done", text="The recipe was tested.")
        trace = self.simulate(stream(frame("Yes, peas."), end()))
        self.say("Was it peas?", chat=chat)
        self.assertEqual(self.ended(chat)[-1]["text"], "Yes, peas.")
        history = self.requests(trace)[-1]["messages"][1]["content"]
        for text in ("Read the recipe", "The recipe has fresh peas.", "The recipe was tested.", "Was it peas?"):
            self.assertIn(text, history)

        self.open_page()
        model = "team/recipe:v2"
        self.page.chats.all[chat]["first_back"] = time.time() + 3600
        self.set_config(chat={"first": f"ollama:{model} default", "backup": LOCAL})
        trace = self.simulate(stream(dict(frame("Peas again."), model=model), dict(end(), model=model)))
        self.say("Do you remember?", chat=chat)
        self.assertEqual(self.ended(chat)[-1]["model"], f"ollama:{model} default")
        show, request = self.requests(trace)
        self.assertEqual(show, {"model": model})
        self.assertIn("Yes, peas.", request["messages"][1]["content"])
        self.assertIn("Read the recipe", request["messages"][1]["content"])
        self.assertEqual(self.page.chats.all[chat]["sessions"], {})
        self.cloud.assert_not_called()

        trace = self.simulate(stream(frame("I have the note."), end()))
        self.set_config(chat={"first": LOCAL, "backup": LOCAL})
        new = self.say("Continue in this chat", **{"from": chat, "note": "Keep the recipe", "more": "Try it on Sunday"})
        self.ended(new)
        history = self.requests(trace)[-1]["messages"][1]["content"]
        self.assertIn("Keep the recipe", history)
        self.assertIn("Try it on Sunday", history)

    def test_restricted_project_reads(self):
        outside = self.tmp / "outside"
        outside.write_text("outside secret")
        (self.project / "link").symlink_to(outside)
        (self.project / ".env").write_text("hidden secret")
        (self.home / "account").write_text("Baton secret")
        calls = [read({"path": path}, i) for i, path in enumerate((".env", "link", "private/account"))]
        trace = self.simulate(stream(frame(tool_calls=calls), end()), stream(frame("The reads were denied."), end()))
        chat = self.say("Try to read the files")
        self.assertEqual(self.ended(chat)[-1]["text"], "The reads were denied.")
        results = [m["content"] for m in self.requests(trace)[-1]["messages"] if m["role"] == "tool"]
        for result, reason in zip(results, ("may hold secrets", "outside this project", "baton's own folder"), strict=True):
            self.assertIn(reason, result)
        for secret in ("outside secret", "hidden secret", "Baton secret"):
            self.assertNotIn(secret, json.dumps(self.requests(trace)))

    def test_bad_arguments_and_worker_tools_fail_without_dispatch(self):
        for call, why in ((read({"path": 42}, 1), "path must be"),
                          (read({"command": "touch marker"}, 1, "run_command"), "tool")):
            with self.subTest(call=call):
                trace = self.simulate(*[stream(frame(tool_calls=[read({"path": "recipe"}), call]), end())] * 3)
                messages = self.ended(self.say("Use those tools"))
                self.assertEqual([m["kind"] for m in messages], ["you", "note"])
                self.assertIn(why, messages[-1]["text"])
                self.assertEqual(len(self.requests(trace)), 4)
                self.assertFalse((self.project / "marker").exists())
        self.spawn.assert_not_called()

    def test_stop_shows_reading_and_discards_a_partial_job_request(self):
        (self.project / "recipe").write_text("peas")
        partial = block("job", task="change the recipe", touches=["recipe"])
        trace = self.simulate(stream(frame(partial, tool_calls=[read({"path": "recipe"})]), end()), "hang")
        chat = self.say("Read the recipe")
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) >= 3, what="the tool result")
        self.assertEqual(self.view(chat)["reading"], ["Reading recipe"])
        self.assertTrue(self.view(chat)["busy"])
        proc = self.page.chats.talking[chat]["proc"]
        self.post("stop", chat=chat)
        messages = self.ended(chat)
        self.assertIsNotNone(proc.returncode)
        self.assertEqual([m["kind"] for m in messages], ["you", "note"])
        self.assertEqual(messages[-1]["text"], "You stopped the answer.")
        self.spawn.assert_not_called()

        self.open_page()
        trace = self.simulate(stream(frame("Still here."), end()))
        self.say("Try again", chat=chat)
        self.ended(chat)
        request = self.requests(trace)[-1]["messages"][1]["content"]
        self.assertIn("Read the recipe", request)
        self.assertNotIn("change the recipe", request)

    def test_incomplete_stream_and_local_errors_are_visible_without_cloud(self):
        self.set_config(chat={"first": LOCAL, "backup": "sonnet medium"})
        partial = block("job", task="change the recipe", touches=["recipe"])
        for reply, show, expected in (
            (stream(frame(partial)), SHOW, "incomplete stream"),
            (None, (404, "application/json", '{"error":"model not found"}'), "installed tag"),
            ("timeout", SHOW, "timed out"),
            ("disconnect", SHOW, "connection failed"),
        ):
            with self.subTest(expected=expected):
                self.simulate(*([reply] if reply else []), show=show)
                chat = self.say("Please answer")
                messages = self.ended(chat)
                self.assertEqual([m["kind"] for m in messages], ["you", "note"])
                self.assertIn(expected, messages[-1]["text"])
                self.assertIn(f"Ollama {MODEL} at http://127.0.0.1:11434/api/chat", messages[-1]["text"])
                self.assertEqual(self.page.chats.all[chat]["first_back"], 0)
        self.cloud.assert_not_called()
        self.spawn.assert_not_called()

    def test_page_timeout_stops_the_runner(self):
        self.simulate("hang")
        with mock.patch.object(chats, "REPLY_SECONDS", 1):
            messages = self.ended(self.say("Please answer"))
        self.assertIn("timed out", messages[-1]["text"])
        self.assertIn(MODEL, messages[-1]["text"])

    def test_oversized_history_gets_an_error_before_any_model_request(self):
        self.simulate(stream(frame("Hello"), end()))
        chat = self.say("Hello")
        self.ended(chat)
        self.page.chats.add(self.page.chats.all[chat], "report", job="large", status="done", text="é" * 40000)  # 32,000 estimated tokens
        trace = self.simulate()
        messages = self.ended(self.say("What happened?", chat=chat))
        self.assertIn("context too long", messages[-1]["text"])
        self.assertIn(MODEL, messages[-1]["text"])
        self.assertFalse(trace.exists())
        self.cloud.assert_not_called()

    def test_pictures_are_saved_and_visibly_unsupported(self):
        ticket = self.page.upload({"project": str(self.project)}, png())["picture"]
        messages = self.ended(self.say("Look at this", pictures=[ticket]))
        self.assertEqual([m["kind"] for m in messages], ["you", "note", "note"])
        self.assertIn("can't see pictures", messages[-1]["text"])
        self.assertEqual(len(messages[0]["pictures"]), 1)
        tools.chat_command.assert_not_called()
        self.cloud.assert_not_called()

    def test_complete_reply_preserves_checklists_and_job_approval(self):
        reply = "I can do that.\n" + block("parts", title="Recipe", parts=[{"name": "Change"}, {"name": "Check"}])
        reply += block("job", task="change the recipe", touches=["recipe"])
        reply += block("job", task="check the recipe", touches=["recipe"], part="Check")
        reply += block("job", task="publish the recipe", reviewed=True)
        self.simulate(stream(frame(reply), end()))
        chat = self.say("Update and check the recipe")
        messages = self.ended(chat)
        [held] = [m for m in messages if m["kind"] == "held"]
        self.assertEqual([p["name"] for p in self.view(chat)["parts"]["parts"]], ["Change", "Check"])
        self.assertTrue(any("didn't" in m["text"] or "wasn't started" in m["text"] for m in messages if m["kind"] == "note"))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.spawn.call_args.args[0], ["run", '--touches=["recipe"]', "--", "change the recipe"])
        with self.assertRaises(chats.No):
            self.post("override", chat=chat, message=held["id"])
        self.post("start", chat=chat, message=held["id"])
        self.assertEqual(self.spawn.call_args.args[0], ["run", '--touches=["recipe"]', "--", "check the recipe"])
        with self.assertRaises(chats.No):
            self.post("start", chat=chat, message=held["id"])
        self.assertEqual(self.spawn.call_count, 2)
