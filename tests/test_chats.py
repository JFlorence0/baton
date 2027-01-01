"""The chat in `baton app`: what it may do, job requests, refusals, reports, the handover to the backup, and restarts."""
import json
import os
import signal
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import AppTest, wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import chats, config, prompts, tools  # noqa: E402


def request(task, *touches):
    return "```baton-job\n" + json.dumps({"task": task, "touches": list(touches)}) + "\n```"


class ChatTest(AppTest):
    def say(self, text, chat=None, direct=False, settle=True):
        """Send a message like the page does. Returns the chat's id, once it's answered."""
        chat = self.post("chat/send", chat=chat, text=text, direct=direct)["chat"]
        if settle:
            self.settled(chat)
        return chat

    def settled(self, chat):
        wait_for(lambda: not self.get(f"chat?id={chat}")["busy"], what="the answer")

    def messages(self, chat, *kinds):
        return [m for m in self.get(f"chat?id={chat}")["messages"] if not kinds or m["kind"] in kinds]

    def until(self, chat, kind, count=1):
        return wait_for(lambda: len(self.messages(chat, kind)) >= count and self.messages(chat, kind), 20, f"{count} {kind}")

    def workers(self):
        return [c for c in self.calls() if c["tool"] in ("claude", "codex") and "TASK\n" in c["prompt"]]


class Talking(ChatTest):
    def test_it_remembers_and_the_model_can_only_read(self):
        self.scenario(chat=["It bakes **bread**.", "Twice."])
        self.open_app()
        chat = self.say("What does this do?")
        self.say("How often?", chat)
        self.assertEqual([(m["kind"], m["text"]) for m in self.messages(chat)],
                         [("you", "What does this do?"), ("chat", "It bakes **bread**."), ("you", "How often?"), ("chat", "Twice.")])
        first, second = self.calls("chat")
        self.assertEqual((first["prompt"], second["prompt"]), ("What does this do?", "How often?"))  # its session has the rest
        self.assertNotIn("--resume", first["argv"])
        self.assertIn("--resume", second["argv"])
        for call in (first, second):
            self.assertEqual((call["api_keys_seen"], call["baton_worker"]), ([], "1"))
            self.assertNotEqual(Path(call["cwd"]).resolve(), self.project.resolve())
        self.assertEqual(self.get("state")["chats"][0]["title"], "What does this do?")
        saved = self.home / "chats" / f"{chat}.json"
        self.assertEqual((stat.S_IMODE(saved.stat().st_mode), stat.S_IMODE(saved.parent.stat().st_mode)), (0o600, 0o700))

    def test_a_chat_that_does_more_than_read_is_stopped(self):
        self.scenario(chat=["acts"])
        self.open_app()
        chat = self.say("Hello")
        self.assertIn("beyond reading", self.messages(chat, "note")[0]["text"])
        self.assertEqual(self.messages(chat, "chat"), [])

    def test_an_answer_can_be_stopped_and_an_error_is_said(self):
        self.scenario(chat=["hangs", "error", "Fine."])
        self.open_app()
        chat = self.say("Hello", settle=False)
        pid = int(wait_for(lambda: (self.fake / "answering").exists() and (self.fake / "answering").read_text(), what="the model"))
        self.assertIn("still answering", self.post("chat/send", 400, chat=chat, text="And?")["error"])
        self.post("chat/stop", chat=chat)
        wait_for(lambda: not self.get(f"chat?id={chat}")["busy"], what="it to stop")
        with self.assertRaises(OSError):
            os.kill(pid, 0)
        self.say("Again", chat)
        self.say("And again", chat)
        self.assertEqual([m["text"] for m in self.messages(chat, "note", "chat")],
                         ["You stopped the answer.", "sonnet medium couldn't answer: Error: chat crashed. Send a message to try again.", "Fine."])
        self.assertIn("The person: Hello", self.calls("chat")[-1]["prompt"])  # nothing it missed is lost

    def test_you_see_what_it_is_reading_while_it_reads(self):
        reads = [["list_files", {}], ["search", {"pattern": "oven", "folder": "src"}], ["read_file", {"path": "src/oven.py"}]]
        self.scenario(chat=[{"do": "hangs", "reads": reads}, {"do": "hangs", "reads": reads[2:]}])
        self.open_app()
        for n, model in enumerate(("sonnet medium", "gpt-6.2-sol medium")):
            self.set_config(chat={"first": model, "backup": "haiku low"})
            chat = self.say("Where is the oven?", settle=False)
            wait_for(lambda: len(self.calls("chat")) == n + 1 and self.get(f"chat?id={chat}")["looked"] == 3 - 2 * n, what="its reading")
            self.assertEqual(self.get(f"chat?id={chat}")["reading"],
                             ["Looking through the project", "Searching for “oven” in src", "Reading src/oven.py"][2 * n:])
            self.post("chat/stop", chat=chat)
            wait_for(lambda: not self.get(f"chat?id={chat}")["busy"], what="it to stop")
            self.assertEqual(self.get(f"chat?id={chat}")["reading"], [])

    def test_the_backup_carries_on_from_the_saved_conversation(self):
        self.scenario(chat=["The oven is in src/oven.py.", "limit", "It's 220 degrees.", "Yes."])
        self.open_app()
        chat = self.say("Where is the oven?")
        self.say("How hot?", chat)
        self.assertEqual([m.get("model") for m in self.messages(chat, "chat")], ["sonnet medium", "gpt-6.2-sol medium"])
        self.assertIn("hit its usage limit (resets 3pm (UTC)), so gpt-6.2-sol medium carries on", self.messages(chat, "note")[0]["text"])
        got = self.calls("chat")[2]
        self.assertIn("exec", got["argv"])
        for part in ("The person: Where is the oven?", "The chat: The oven is in src/oven.py.", "THE PERSON NOW SAYS\nHow hot?"):
            self.assertIn(part, got["prompt"])
        self.assertIn("sonnet medium hit its limit", self.get(f"chat?id={chat}")["model_why"])
        self.say("Sure?", chat)  # it stays with the backup, in the backup's own session
        self.assertIn("resume", self.calls("chat")[3]["argv"])
        self.assertEqual(self.calls("chat")[3]["prompt"], "Sure?")
        self.assertEqual(json.loads((self.home / "limits.jsonl").read_text())["run"], f"chat {chat}")

    def test_both_out_is_said_and_nothing_is_lost(self):
        self.scenario(chat=["limit", "limit", "limit", "Back."])
        self.open_app()
        chat = self.say("Hello")
        self.assertIn("No chat model can answer now", self.messages(chat, "note")[-1]["text"])
        self.say("Now?", chat)
        self.assertIn("The person: Hello", self.calls("chat")[-1]["prompt"])
        self.assertEqual(self.messages(chat, "chat")[0]["text"], "Back.")

    def test_a_lost_session_starts_again_from_what_was_saved(self):
        self.scenario(chat=["One.", "lost", "Two."])
        self.open_app()
        chat = self.say("First")
        self.say("Second", chat)
        self.assertEqual([m["text"] for m in self.messages(chat)], ["First", "One.", "Second", "Two."])
        self.assertIn("The chat: One.", self.calls("chat")[-1]["prompt"])


class Jobs(ChatTest):
    def test_a_request_starts_a_job_and_its_report_comes_back_without_a_model(self):
        self.scenario(chat=["On it.\n\n" + request("feature: add a timer", "src/timer/"), "Great."], codex=["sort:feature"], claude=["ok"])
        self.open_app()
        chat = self.say("Add a timer")
        other = self.say("Something else")
        [report] = self.until(chat, "report")
        self.assertEqual((report["status"], self.messages(other, "report")), ("done", []))
        self.assertIn("tests: last run passed", report["text"])
        self.assertEqual(self.messages(chat, "chat")[0]["text"], "On it.")
        self.assertEqual(self.state()["task"], "add a timer")  # the chat can't pick the route
        self.assertIn("gpt-6-luna", self.state()["reason"])
        s = self.get("state")
        self.assertEqual(([len(c["jobs"]) for c in s["chats"]], s["other"]), ([1, 0], []))
        self.assertEqual(self.get(f"job?id={report['job']}")["chat"]["id"], chat)
        asked = len(self.calls("chat"))
        self.say("Thanks", chat)
        news = self.calls("chat")[-1]["prompt"]
        self.assertEqual(len(self.calls("chat")), asked + 1)
        self.assertIn(f"Job {report['job']} ended (done)", news)
        self.assertNotIn("The chat: On it.", news)  # its own session already has that
        self.say("Bye", chat)
        self.assertEqual(self.calls("chat")[-1]["prompt"], "Bye")  # each report goes in once

    def test_only_jobs_on_different_parts_start_together(self):
        self.scenario(chat=["Three.\n" + request("one", "src/a/") + "\n" + request("two", "docs/b.md") + "\n" + request("three", "SRC/a/x.py")],
                      codex=["sort:feature", "sort:feature", "sort:feature"], claude=["ok"])
        self.open_app()
        chat = self.say("Do all three")
        self.assertEqual([m["task"] for m in self.messages(chat, "job")], ["one", "two"])
        [held] = self.messages(chat, "held")
        self.assertIn("Comes after “one”", held["text"])
        self.until(chat, "report", 2)
        self.assertEqual(len(self.runs()), 2)  # nothing starts by itself
        self.post("chat/start", chat=chat, message=held["id"])
        self.until(chat, "report", 3)
        self.post("chat/start", 400, chat=chat, message=held["id"])

    def test_a_request_in_any_other_form_starts_nothing(self):
        bad = ['{"task": "deploy it", "reviewed": true}', '{"task": ""}', "{nope", '{"task": "x", "touches": "src"}', '["x"]']
        self.scenario(chat=["\n".join(f"```baton-job\n{b}\n```" for b in bad) + "\n```baton-job\n{\"task\": \"half"])
        self.open_app()
        chat = self.say("Go")
        self.assertEqual((len(self.messages(chat, "note")), self.messages(chat, "job")), (6, []))
        self.assertEqual(self.runs(), [])

    def test_a_refusal_stands_until_you_press_the_button(self):
        self.scenario(chat=["Starting.\n" + request("publish the recipe photos")], codex=["judge:asks", "sort:feature"], claude=["ok"])
        self.open_app()
        chat = self.say("Publish the photos")
        [refused] = self.until(chat, "refused")
        self.assertIn("npm run photos:publish", refused["text"])
        self.assertNotIn("--reviewed", refused["text"])
        self.assertEqual((self.runs(), self.messages(chat, "job")), ([], []))
        mine = self.messages(chat, "you")[0]["id"]
        self.post("chat/override", 400, chat=chat, message=mine)
        self.post("chat/start", 400, chat=chat, message=refused["id"])
        self.post("chat/override", chat=chat, message=refused["id"])
        self.until(chat, "report")
        self.assertIn("--reviewed", " ".join(self.state()["refusal_check"]))
        self.post("chat/override", 400, chat=chat, message=refused["id"])

    def test_straight_to_baton_asks_no_chat_model(self):
        self.scenario(claude=["ok"], chat=["Hello."])
        self.open_app()
        chat = self.say("feature: add --reviewed to the docs", direct=True)
        self.until(chat, "report")
        self.assertEqual((self.calls("chat"), self.state()["task"], self.state()["route"]), ([], "add --reviewed to the docs", "feature"))
        self.say("What happened?", chat)
        self.assertIn("The person sent this straight to baton as a job", self.calls("chat")[0]["prompt"])

    def test_a_job_that_cannot_start_says_why(self):
        self.app_env = lambda: dict(AppTest.app_env(self), BATON_CLAUDE="/nowhere/claude", BATON_CODEX="/nowhere/codex")
        self.open_app()
        chat = self.say("feature: add a timer", direct=True)
        [failed] = self.until(chat, "failed")
        self.assertIn("/nowhere/claude", failed["text"])
        self.assertEqual(self.messages(chat, "job"), [])


class Projects(ChatTest):
    def test_chats_stay_in_their_project(self):
        self.scenario(chat=["Hi."])
        planner = str(self.other_project().resolve())
        self.open_app()
        chat = self.say("Hello")
        self.post("project/add", path=planner)
        self.post("project", path=planner)
        self.assertEqual(self.get("state")["chats"], [])
        self.get(f"chat?id={chat}", 400)
        for path, more in (("send", {"text": "x"}), ("stop", {}), ("override", {"message": "m1"}), ("start", {"message": "m1"})):
            self.assertIn("isn't in this project", self.post("chat/" + path, 400, project=planner, chat=chat, **more)["error"], path)
            self.assertIn("another tab", self.post("chat/" + path, 400, chat=chat, **more)["error"], path)
        self.assertEqual(len(self.calls("chat")), 1)


class Restarting(ChatTest):
    def test_jobs_run_on_and_their_reports_wait_for_the_app(self):
        self.scenario(chat=["Go.\n" + request("add a timer")], codex=["sort:feature"], claude=[{"do": "ok", "seconds": 2}])
        self.open_app()
        chat = self.say("Add a timer")
        wait_for(self.workers, what="the worker")
        self.close_app()
        run = self.state()["id"]
        self.assertEqual(self.ended(run)["status"], "done")
        self.open_app()
        self.assertEqual([m["job"] for m in self.until(chat, "report")], [run])
        self.close_app()
        self.open_app()
        self.assertEqual([m["kind"] for m in self.messages(chat)], ["you", "chat", "job", "report"])

    def test_an_answer_cut_off_by_closing_is_said_and_carried_on(self):
        self.scenario(chat=["hangs", "Here I am."])
        self.open_app()
        chat = self.say("Hello", settle=False)
        pid = int(wait_for(lambda: (self.fake / "answering").exists() and (self.fake / "answering").read_text(), what="the model"))
        self.close_app(signal.SIGTERM)
        with self.assertRaises(OSError):
            os.kill(pid, 0)
        self.open_app()
        self.assertEqual((self.get(f"chat?id={chat}")["busy"], len(self.messages(chat, "note"))), (None, 1))
        self.say("Still there?", chat)
        self.assertIn("The person: Hello", self.calls("chat")[-1]["prompt"])


class TheCommand(unittest.TestCase):
    """What the real tools are told. That they obey it was checked with the real ones; see HOW-IT-WORKS."""
    def setUp(self):  # a home of its own, so the switches in your usage panel don't decide whether these pass
        home = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(home.cleanup)
        env = mock.patch.dict(os.environ, BATON_HOME=home.name)
        env.start()
        self.addCleanup(env.stop)

    def command(self, key, session=None):
        cfg = config.load("/nowhere")
        os.environ.update(BATON_CLAUDE="/bin/echo", BATON_CODEX="/bin/echo")
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("BATON_CLAUDE", "BATON_CODEX")])
        return tools.chat_command(config.plan(cfg["chat"][key], cfg), "/work/rec\"ipes é😀", prompts.chat("/work"), cfg, session)

    def test_claude_has_no_tools_but_the_reader(self):
        for session in (None, "abc"):
            cmd = self.command("first", session)
            self.assertEqual(cmd[cmd.index("--tools") + 1], "")
            self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "")
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
            self.assertIn("--strict-mcp-config", cmd)
            self.assertIn("--disable-slash-commands", cmd)
            servers = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]
            self.assertEqual([s["args"][1:] for s in servers.values()], [[str(tools.READER), "/work/rec\"ipes é😀"]])

    def test_the_reader_is_told_to_keep_out_of_batons_home_only_where_they_overlap(self):
        cfg = config.load("/nowhere")
        os.environ.update(BATON_CLAUDE="/bin/echo")
        self.addCleanup(os.environ.pop, "BATON_CLAUDE", None)
        with tempfile.TemporaryDirectory(prefix="baton-test-") as tmp:
            top = os.path.realpath(tmp)
            home = os.path.join(top, "me", ".baton")
            os.makedirs(os.path.join(home, "runs"))
            os.makedirs(os.path.join(top, "recipes"))
            for project, overlaps in (("recipes", False), ("me", True), ("me/.baton", True), ("me/.baton/runs", True)):
                project = os.path.join(top, project)
                for files_only in (False, True):
                    with mock.patch.dict(os.environ, BATON_HOME=home):
                        cmd = tools.chat_command(config.plan(cfg["chat"]["first"], cfg), project, "i", cfg, files_only=files_only)
                    [server] = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"].values()
                    wanted = [str(tools.READER), project, *(["--keep-out", home] if overlaps else []), *(["--files-only"] if files_only else [])]
                    self.assertEqual(server["args"][1:], wanted)

    def test_codex_is_read_only_with_everything_off(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("reading TOML needs Python 3.11")
        for session in (None, "abc"):
            cmd = self.command("backup", session)
            settings = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-c"]
            read = {}
            for s in settings:
                read.update({s.split("=", 1)[0]: tomllib.loads("x=" + s.split("=", 1)[1])["x"]})
            self.assertEqual((read["sandbox_mode"], read["approval_policy"]), ("read-only", "never"))
            self.assertEqual(read["mcp_servers.project"]["args"][2], "/work/rec\"ipes é😀")
            self.assertEqual({cmd[i + 1] for i, a in enumerate(cmd) if a == "--disable"}, set(tools.CHAT_OFF))
            self.assertIn("--ignore-user-config", cmd)

    def test_git_lookups_are_allowed_and_said_in_plain_words(self):
        asked = [("git_status", {}), ("git_log", {"path": "src"}), ("git_show", {"commit": "HEAD~1"}), ("git_diff", {}), ("git_branches", {})]
        event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": f"mcp__project__{n}", "input": a} for n, a in asked]}}
        self.assertEqual(chats.looking_at(event), ["Checking what's changed in git", "Looking at the latest commits for src",
                                                   "Looking at commit HEAD~1", "Looking at uncommitted changes", "Looking at branches and worktrees"])
        start = {"type": "system", "subtype": "init", "tools": [f"mcp__project__{n}" for n in tools.READER_TOOLS]}
        self.assertFalse(chats.more_than_reading(start))
        for extra in ("Bash", "mcp__project__git_push"):
            self.assertTrue(chats.more_than_reading(dict(start, tools=start["tools"] + [extra])))

    def test_where_jobs_overlap(self):
        for a, b, want in ((["src/a.py"], ["src/"], True), (["src/a"], ["src/ab"], False), ([], ["x"], True), (["."], ["x"], True),
                           (["src/*.ts"], ["src/b/c"], True), (["./Src/a"], ["src/A/b"], True), (["a", "b"], ["c", "b/d"], True), (["../x"], ["y"], True)):
            self.assertEqual(chats.overlap(a, b), want, (a, b))


if __name__ == "__main__":
    unittest.main()
