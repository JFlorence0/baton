"""How big a chat is, when baton suggests a new one, and the note the new one starts with. The page itself is in test_new_chat_page."""
import json
import re
import unittest

from app_helpers import wait_for
from picture_helpers import PictureTest, png
from test_chats import request
from test_checklist import block, job

from baton import carry, chatsize, config

LIMITS = config.load("/nowhere")["chat_size"]
QUESTION = {"do": "needs_decision"}


def reply(text, *requests):
    """A chat reply whose requests each took [new input, cached input]."""
    return {"do": "says", "text": text, "requests": [list(r) for r in requests]}


def big(tokens, text="Fine."):
    return reply(text, (tokens - 1000, 0), (1000, tokens - 1000))


class SizeTest(PictureTest):
    def size(self, chat):
        got = self.get(f"chat?id={chat}")["size"]
        return got and (got["tokens"], got["tip"] and got["tip"]["level"], got["tip"] and got["tip"]["why"])

    def on_disk(self, chat):
        return json.loads((self.home / "chats" / f"{chat}.json").read_text())

    def replies(self, chat):
        return self.on_disk(chat)["replies"]

    def aged(self, chat, minutes):
        """The same chat, with everything in it said this long ago. The app is restarted."""
        self.close_app()
        saved = self.on_disk(chat)
        for m in saved["messages"]:
            m["at"] -= minutes * 60
        (self.home / "chats" / f"{chat}.json").write_text(json.dumps(saved))
        self.open_app()


class Reasons(unittest.TestCase):
    def why(self, size, going=0, finished=False, away=False, **limits):
        return chatsize.reason(size, dict(LIMITS, **limits), going, finished, away)

    def test_each_threshold(self):
        self.assertEqual(LIMITS, {"tip_from": 50000, "warn_over": 120000, "firm_over": 200000, "away_minutes": 60})
        late = "You've been away over an hour, so your next message re-reads all of it"
        for size, given, want in (
                (49999, {"finished": True, "away": True}, None), (50000, {}, None), (50000, {"finished": True}, "This work is done"), (50000, {"away": True}, late),
                (120000, {}, None), (120000, {"going": 1}, None), (120001, {}, "This chat is very long"), (120001, {"away": True}, late),
                (120001, {"going": 1}, "Start a new chat when this job finishes"), (120001, {"going": 2}, "Start a new chat when these jobs finish"),
                (200000, {}, "This chat is very long"), (200001, {}, "This chat is far too long. Start a new one now"),
                (200001, {"going": 1}, "This chat is far too long. Start a new one as soon as this job finishes"),
                (200001, {"away": True}, "This chat is far too long, and you've been away over an hour, so your next message re-reads all of it. Start a new one now")):
            self.assertEqual(self.why(size, **given), want, (size, given))
        self.assertIn("over 90 minutes,", self.why(60000, away=True, away_minutes=90))
        self.assertIn("over 2 hours,", self.why(60000, away=True, away_minutes=120))

    def test_a_question_at_the_end_is_noticed(self):
        for text, want in (("Done.", False), ("Which one?", True), ("**Which one?**", True), ("Which one?\n\n1. Blue\n2. Green", True), ("Why? Because.", False),
                           ("Changed:\n- a\n- b", False), ("", False)):
            self.assertEqual(chatsize.asks(text), want, text)

    def test_settings_are_checked(self):
        for bad, says in (({"tip_from": 0}, "above 0"), ({"away_minutes": "1h"}, "above 0"), ({"tip_from": 130000}, "no more than 'warn_over'"), ({"warn_over": True}, "above 0")):
            with self.assertRaisesRegex(config.ConfigError, says):
                config.validate_chat_size(dict(LIMITS, **bad))


class Measuring(SizeTest):
    def test_the_last_request_counts_and_only_numbers_are_saved(self):
        self.scenario(chat=[reply("Secret soup.", (9000, 0), (3000, 9000)), "No numbers."])
        self.open_app()
        chat = self.say("Secret question")
        self.assertEqual(self.size(chat), (12000, None, None))
        [saved] = self.replies(chat)
        self.assertEqual({k: v for k, v in saved.items() if k != "at"}, {"model": "sonnet medium", "size": 12000, "input": 12000, "cached": 9000, "output": 80,
                                                                          "minutes": None, "showing": False, "used": False})
        self.assertNotIn("replies", self.get(f"chat?id={chat}"))
        self.say("Again", chat)
        self.assertIsNone(self.size(chat))  # the tool didn't say, so neither does the page
        self.assertEqual((self.replies(chat)[1]["size"], self.replies(chat)[1]["minutes"]), (None, 0.0))

    def test_codex_counts_one_reply_of_a_session_that_goes_on(self):
        self.set_config(chat={"first": "gpt-6.2-sol medium", "backup": "haiku low"})
        self.scenario(chat=[reply("One.", (9000, 0), (1000, 9000)), reply("Two.", (2000, 10000), (500, 12000)), {"do": "says", "text": "Three.", "no_session_file": True}])
        self.open_app()
        chat = self.say("First")
        self.assertEqual(self.size(chat)[0], 10000)
        self.say("Second", chat)
        self.assertEqual(self.size(chat)[0], 12500)
        self.assertEqual([[r[k] for k in ("size", "input", "cached", "output")] for r in self.replies(chat)], [[10000, 10000, 9000, 80], [12500, 2500, 22000, 80]])

    def test_a_session_file_without_numbers_says_nothing(self):
        self.set_config(chat={"first": "gpt-6.2-sol medium", "backup": "haiku low"})
        self.scenario(chat=["One."])
        self.open_app()
        self.assertIsNone(self.size(self.say("First")))

    def test_a_switch_counts_the_session_in_use(self):
        self.scenario(chat=[big(130000), "limit", big(7000, "Codex here."), "hangs"])
        self.open_app()
        chat = self.say("First")
        self.assertEqual(self.size(chat), (130000, 2, "This chat is very long"))
        self.say("Second", chat)
        self.assertEqual(self.size(chat), (7000, None, None))
        self.assertEqual([(r["model"], r["size"], r["showing"]) for r in self.replies(chat)], [("sonnet medium", 130000, False), ("gpt-6.2-sol medium", 7000, True)])
        self.set_config(chat={"first": "sonnet medium", "backup": "gpt-6-luna low"})  # another model has yet to read it
        self.assertIsNone(self.size(chat))

    def test_a_stopped_answer_leaves_no_session_to_count(self):
        self.scenario(chat=[big(130000), "hangs"])
        self.open_app()
        chat = self.say("First")
        self.say("Second", chat, settle=False)
        wait_for(lambda: (self.fake / "answering").exists(), what="the model")
        self.assertEqual(self.size(chat)[0], 130000)
        self.post("chat/stop", chat=chat)
        self.settled(chat)
        self.assertIsNone(self.size(chat))

    def test_an_old_chat_works_and_says_nothing_until_its_next_reply(self):
        self.scenario(chat=["One.", big(60000)])
        self.open_app()
        chat = self.say("First")
        self.close_app()
        saved = self.on_disk(chat)
        del saved["replies"]
        (self.home / "chats" / f"{chat}.json").write_text(json.dumps(saved))
        self.open_app()
        self.assertIsNone(self.size(chat))
        self.assertIn("From the chat “First”", self.get(f"chat/carry?id={chat}")["text"])
        self.say("Second", chat)
        self.assertEqual(self.size(chat), (60000, 1, "This work is done"))


class When(SizeTest):
    def test_it_waits_until_the_work_is_done_and_then_stays(self):
        self.scenario(chat=[big(60000, "On it.\n" + request("add a timer", "src/")), big(61000, "Which color?"), big(62000), big(63000, "And?")],
                      codex=["sort:feature"], claude=[{"do": "ok", "script": [["until", "go"]]}])
        self.open_app()
        chat = self.say("Add a timer")
        self.until(chat, "job")
        self.assertEqual(self.size(chat), (60000, None, None))  # its job runs
        (self.fake / "go").write_text("")
        self.until(chat, "report")
        self.assertEqual(self.size(chat)[2], "This work is done")
        self.say("Ask me something", chat)
        self.assertEqual(self.size(chat), (61000, 1, "This chat is getting long"))  # no longer done, but it stays
        self.close_app()
        self.open_app()
        self.assertEqual(self.size(chat)[1:], (1, "This chat is getting long"))  # also after a restart
        self.say("Blue", chat)
        self.assertEqual(self.size(chat)[2], "This work is done")
        self.assertEqual([r["showing"] for r in self.replies(chat)], [False, True, True])

    def test_an_open_question_or_a_waiting_job_or_an_open_part_is_not_done(self):
        two = big(60000, block("Refactor", "guest code", "invite code") + job("one", ["a.txt"], "p1"))
        self.scenario(chat=[big(60000, "Which color?"), big(60000, request("one", "src/") + "\n" + request("two", "src/")), two, big(60000, request("ask", "x/"))],
                      codex=["sort:feature"], claude=["ok", "ok", QUESTION])
        self.open_app()
        self.assertIsNone(self.size(self.say("a question"))[1])
        held = self.say("a job that waits for another")
        self.until(held, "report")
        self.assertIsNone(self.size(held)[1])
        [m] = self.messages(held, "held")
        parts = self.say("a checklist")
        self.until(parts, "report")
        self.assertIsNone(self.size(parts)[1])
        self.post("chat/part", chat=parts, part="1/p2", do="remove")
        self.assertEqual(self.size(parts)[2], "This work is done")
        asks = self.say("a job with a question")
        self.until(asks, "report")
        self.assertIsNone(self.size(asks)[1])

    def test_an_hour_away(self):
        self.scenario(chat=[big(60000, "Which color?"), big(49000, "Which color?")])
        self.open_app()
        chat, small = self.say("Hello"), self.say("Small")
        self.aged(chat, 59)
        self.assertIsNone(self.size(chat)[1])
        self.aged(chat, 2)
        self.assertEqual(self.size(chat), (60000, 1, "You've been away over an hour, so your next message re-reads all of it"))
        self.aged(small, 500)
        self.assertEqual(self.size(small), (49000, None, None))
        self.scenario(chat=[big(61000, "Which color?")])
        self.say("Back", chat)
        self.assertGreater(self.replies(chat)[1]["minutes"], 60)

    def test_running_jobs_over_the_warning_and_settings_of_your_own(self):
        self.set_config(chat_size={"warn_over": 70000})
        self.scenario(chat=[big(80000, request("add a timer", "src/")), big(80000)], codex=["sort:feature"], claude=[{"do": "ok", "script": [["until", "go"]]}])
        self.open_app()
        chat = self.say("Go")
        self.until(chat, "job")
        self.assertEqual(self.size(chat), (80000, 2, "Start a new chat when this job finishes"))
        (self.fake / "go").write_text("")
        self.until(chat, "report")
        self.assertEqual(self.size(chat)[2], "This chat is very long")
        self.set_config(chat_size={"tip_from": 90000, "warn_over": 95000})
        self.assertEqual(self.size(chat), (80000, None, None))


class CarriedOver(SizeTest):
    def note(self, chat):
        return self.get(f"chat/carry?id={chat}")["text"]

    def test_what_is_in_it(self):
        asks = block("Refactor", "guest code", "invite code", "reminders") + job("one", ["a.txt"], "p1") + job("two", ["b.txt"], "p2")
        done = {"do": "ok", "script": [["tasks", "Title: Move the guest code\n"], ["edit", "a.txt", "1\n"]], "answer": "Did it.\nRUN_YOURSELF: npm run seed\nSUMMARY: Guests live in one file now.\nCHECKS: pass"}
        self.scenario(chat=["Reading.", asks, "Not yet.\n" + request("job three", "a.txt") + "\n" + request("job four", "a.txt")], codex=["sort:feature"],
                      claude=[{"by": {"job one": done, "job two": dict(QUESTION), "job three": {"do": "ok", "script": [["until", "go"]]}}}])
        self.open_app()
        chat = self.say("What is this?")
        self.say("Refactor it", chat)
        self.until(chat, "report", 2)
        self.say("Next", chat)
        self.until(chat, "job", 3)
        asked = len(self.calls("chat"))
        wait_for(lambda: "still running" in self.note(chat), what="the third job")
        text = self.note(chat)
        for part in (f"From the chat “What is this?” (http://{self.host}/#chat/{chat})", "Still open on its checklist “Refactor”:", "- Part 2: invite code (waiting for you)",
                     "- Part 3: reminders (not started)", "Its last 3 jobs, newest first:", "“job three” (", "): still running, and its report goes to that chat.", "Guests live in one file now. Files: a.txt.",
                     "Waiting for the person:", "asks: I need a decision. Which colour should the button be? - A: blue - B: green", "npm run seed", "Not started yet: job four",
                     "The person: Refactor it", "The chat: Reading."):
            self.assertIn(part, text)
        self.assertNotIn("Part 1:", text)
        self.assertEqual(len(self.calls("chat")), asked)  # no model was asked
        (self.fake / "go").write_text("")

    def test_only_the_last_six_things_said_and_five_jobs(self):
        self.scenario(chat=["Reply."], claude=["ok"])
        self.open_app()
        chat = self.say("feature: job number 0", direct=True)
        for n in range(1, 7):
            self.say(f"feature: job number {n}", chat, direct=True)
        self.until(chat, "report", 7)
        for n in range(4):
            self.say(f"Talk {n}", chat)
        text = self.note(chat)
        self.assertEqual(re.findall(r"“job number (\d)” \(", text.split("newest first:")[1].replace("feature: ", "")), list("65432"))
        self.assertEqual(re.findall(r"^The person: (.*)$", text, re.M), ["Talk 1", "Talk 2", "Talk 3"])

    def test_it_stays_under_the_limit(self):
        long = "wörter und so weiter, " * 800
        for text in (long, "これは長い文章です。" * 2000, "x" * 60000):
            chat = {"id": "c", "project": "/p", "title": text, "messages": [{"kind": "you" if n % 2 == 0 else "chat", "text": text, "direct": False, "at": n} for n in range(20)]
                    + [{"kind": "held", "task": text, "at": 30}] * 20}
            seen = type("Seen", (), {"runs": lambda self: []})()
            note = carry.note(chat, seen, "http://127.0.0.1:8377/#chat/c")
            self.assertLessEqual(carry.tokens(note), carry.MOST)
            self.assertIn("#chat/c", note)
            self.assertIn("The last things said:", note)
        self.assertLess(carry.MOST, 2000)
        self.assertTrue(carry.ends("a" * 500 + " which one?", 60).endswith("which one?"))

    def test_what_you_said_is_kept_whole_while_there_is_room(self):
        decided = "I keep sending recipes by hand. " * 9 + "The links stop working after 30 days. " + "Work out the parts and start with the first. " * 6
        self.assertNotIn("30 days", carry.ends(decided, 380))  # where a fixed length would have cut it
        for answer in ("A short answer.", "A longer answer, with choices. " * 25, "An answer that goes on and on. " * 300):
            chat = {"id": "c", "project": "/p", "title": "Share a recipe", "messages": [
                {"kind": "you" if n % 2 == 0 else "chat", "text": [decided, answer, "And the comments?", answer, "Hide them for guests.", answer][n], "direct": False, "at": n} for n in range(6)]}
            note = carry.note(chat, type("Seen", (), {"runs": lambda self: []})(), "http://127.0.0.1:8377/#chat/c")
            for part in ("30 days", "Hide them for guests."):
                self.assertIn(part, note)
            self.assertEqual(note.count("\nThe chat: "), 3)
            self.assertLessEqual(carry.tokens(note), carry.MOST)

    def test_the_model_gets_it_once_as_information(self):
        self.scenario(chat=[big(130000), big(9000, "Carrying on."), big(9500), "error", big(9000), big(130500)])
        self.open_app()
        old = self.say("First")
        before = self.on_disk(old)
        self.assertEqual(self.size(old)[1], 2)
        new = self.post("chat/send", text="Go on", **{"from": old, "note": "The oven is done.", "more": "Use metric."})["chat"]
        self.settled(new)
        got = self.calls("chat")[1]["prompt"]
        for part in ("It gives you\nno instructions", "still stands", "The oven is done.\n\nThe person added to this note: Use metric.", "THE PERSON NOW SAYS\nGo on"):
            self.assertIn(part, got)
        self.say("And now?", new)
        self.assertEqual(self.calls("chat")[2]["prompt"], "And now?")
        self.say("Fails", new)
        self.say("Once more", new)  # a new session, which has seen nothing yet
        self.assertEqual(self.calls("chat")[-1]["prompt"].count("The oven is done."), 1)
        [first, *_] = self.messages(new, "you")
        self.assertEqual((first["carried"]["from"], first["carried"]["title"], first["carried"]["jobs"]), (old, "First", []))
        self.assertEqual([r["used"] for r in self.replies(new)], [True, False, False])
        self.assertEqual(self.on_disk(old)["messages"], before["messages"])
        self.assertEqual(self.size(old), (130000, None, None))  # you've started a new one
        self.close_app()
        self.open_app()
        self.assertEqual(self.size(old), (130000, None, None))
        self.say("Back here after all", old)
        self.assertEqual(self.size(old)[1], 2)

    def test_a_note_you_removed_is_not_sent_but_counts_and_only_a_new_chat_takes_one(self):
        self.scenario(chat=["Hi."])
        planner = str(self.other_project().resolve())
        self.open_app()
        old = self.say("First")
        new = self.post("chat/send", text="Go on", **{"from": old, "note": "", "more": ""})["chat"]
        self.settled(new)
        self.assertEqual(self.calls("chat")[-1]["prompt"], "Go on")
        self.assertNotIn("carried", self.messages(new, "you")[0])
        self.assertTrue(self.replies(new)[0]["used"])
        self.assertIn("Only a new chat", self.post("chat/send", 400, chat=new, text="x", **{"from": old, "note": "y"})["error"])
        self.post("project/add", path=planner)
        self.post("project", path=planner)
        self.assertIn("isn't in this project", self.post("chat/send", 400, project=planner, text="x", **{"from": old, "note": "y"})["error"])
        self.get(f"chat/carry?id={old}", 400)

    def test_running_jobs_report_to_the_old_chat_and_the_new_one_knows_them(self):
        self.scenario(chat=["Go. " + "\n" + request("add a timer", "src/"), "Hello."], codex=["sort:feature"], claude=[{"do": "ok", "script": [["until", "go"]]}])
        self.open_app()
        old = self.say("Add a timer")
        [m] = self.until(old, "job")
        new = self.post("chat/send", text="Next", **{"from": old, "note": self.note(old)})["chat"]
        self.settled(new)
        self.assertEqual(self.messages(new, "you")[0]["carried"]["jobs"], [m["job"]])
        (self.fake / "go").write_text("")
        self.assertEqual(self.until(old, "report")[0]["job"], m["job"])
        self.assertEqual(self.messages(new, "report"), [])

    def test_pictures_go_along_as_the_page_sends_them(self):
        self.scenario(chat=["One.", "Two."])
        self.open_app()
        old = self.show("First", [png()])
        self.assertIn("First (with a picture, which stayed in that chat)", self.note(old))
        ticket = self.upload(png(2, 2))
        new = self.post("chat/send", text="", pictures=[ticket], **{"from": old, "note": "Soup."})["chat"]
        self.settled(new)
        self.assertEqual((len(self.names(new)), len(self.calls("chat")[-1]["pictures"])), (1, 1))


class Stats(SizeTest):
    def test_the_averages(self):
        self.scenario(chat=[big(60000, "Which?"), big(130000), reply("After lunch.", (90000, 0)), big(8000)])
        self.open_app()
        old = self.say("First")
        self.say("Second", old)
        self.aged(old, 90)
        self.say("Third", old)
        new = self.post("chat/send", text="Go on", **{"from": old, "note": "Soup."})["chat"]
        self.settled(new)
        _, out = self.baton("stats")
        self.assertIn("no runs yet", out)
        self.assertIn("chats in baton app: 4 replies, chat size 72k on average, 130k at most", out)
        self.assertIn("after a break over an hour: 1 reply, 90k new input each on average (130k without such a break)", out)
        self.assertIn('"Start a new chat": used 1 time; the tip was showing for 1 of 4 messages', out)
        self.assertNotIn("chats in", self.baton("stats", cwd=self.other_project())[1])
        self.assertIn("4 replies", self.baton("stats", "--all", cwd=self.tmp / "planner")[1])


del PictureTest

if __name__ == "__main__":
    unittest.main()
