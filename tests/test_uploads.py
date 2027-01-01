"""The upload cards and the jobs that wait for them. Starting aws, its ending and the comparison are all pretended: nothing here starts
a process or reaches the network."""
import hashlib
import json
import re
import stat
import threading
import unittest
from unittest import mock

from app_helpers import AppTest
from helpers import PROJECT_CONFIG
from picture_helpers import SMALL, png
from test_onward import Pretend, block, job, parts

from baton import app, carry, chats, deleting, jobs, onward, prompts, runs, s3, search, sounds, terminals, uploads

PREFIX = "s3://example-bucket/blog/"
PUBLIC = "https://example-bucket.s3.us-east-2.amazonaws.com/blog/"
ALLOWED = [{"prefix": PREFIX, "public_address": PUBLIC}]
SECRET = "An error occurred (AccessDenied) when calling the PutObject operation: arn:aws:iam::42:user/sam"
SENT = {"code": 0, "stopped": False, "problem": "", "output": "{}"}
THERE = {"code": 254, "stopped": False, "problem": "", "output": "An error occurred (PreconditionFailed) when calling the PutObject operation: no"}
DENIED = {"code": 254, "stopped": False, "problem": "", "output": SECRET}
DIFFERENT = "A different file is shown at the public address, perhaps a cached copy."


def upload(name="cover.png", to=None, id="u1"):
    return block("upload", id=id, file=name, to=to or PREFIX + name.rpartition("/")[2])


class Cards(Pretend):
    def setUp(self):
        self.begun, self.todo, self.closed, self.compared = [], [], [], []
        self.ending, self.shows = SENT, None  # how aws ends, and what the comparison says: None is a match
        super().setUp()
        self.set_config(upload_destinations=ALLOWED)
        self.put("cover.png")
        patched = mock.patch.object(jobs, "outcome", self.outcome)
        patched.start()
        self.addCleanup(patched.stop)

    def open(self):
        super().open()
        mine = self.chats.uploads
        mine.start, mine.ending, mine.same, mine.close, mine.thread = self.starts, self.ends_as, self.compares, self.closes, self.todo.append
        mine.pause = lambda seconds: self.fail("it should have ended")

    def put(self, name, data=SMALL["png"]):
        (self.project / name).write_bytes(data)

    # What stands in for the terminal and curl
    def starts(self, name, argv, folder, terminal):
        self.begun.append((name, argv, folder, terminal))
        (runs.home() / "terminals" / terminal).mkdir(parents=True)

    def ends_as(self, terminal):
        if not (runs.home() / "terminals" / terminal).is_dir():
            raise chats.No("That terminal was closed.")
        return self.ending

    def compares(self, public, data):
        self.compared.append((public, data))
        return self.shows

    def closes(self, terminal):
        self.closed.append(terminal)

    def works(self):
        """Let every follower do its work."""
        while self.todo:
            self.todo.pop(0)()

    # The chat
    def off(self, reply, text="please"):
        """The same as says(), in a chat with Keep going off. Returns what you'd hear."""
        if not self.chat:
            self.says("Hello.")
            self.chat["keep"] = False
        self.chats.add(self.chat, "you", text=text, direct=False)
        heard = self.chats.said(self.chat, reply, "sonnet medium", "s1")
        self.tick()
        return heard

    def cards(self):
        return self.kinds("upload")

    def card(self, n=-1):
        return self.cards()[n]

    def page(self, m=None):
        """The card as the page gets it."""
        m = m or self.card()
        return next(x for x in self.chats.shown(self.chat["project"], self.chat["id"])["messages"] if x["id"] == m["id"])

    def press(self, do="upload", m=None, mark=None):
        m = m or self.card()
        self.chats.uploads.act(self.chat["project"], self.chat["id"], m["id"], do, mark or self.page(m)["mark"])

    def refused(self, words, do="upload", m=None, mark=None):
        with self.assertRaises(chats.No) as caught:
            self.press(do, m, mark)
        self.assertIn(words, str(caught.exception))

    def goes(self, do="upload", m=None, ending=SENT, shows=None):
        """Press a button and see the upload through."""
        self.ending, self.shows = ending, shows
        self.press(do, m)
        self.works()
        self.tick()

    def state(self, n=-1):
        return self.card(n)["state"]


class Making(Cards):
    def test_a_card_has_what_the_page_needs_and_nothing_private(self):
        self.says("Here it is.\n" + upload())
        [m] = self.cards()
        self.assertEqual({k: m[k] for k in ("upload", "name", "size", "width", "height", "type", "to", "public", "state", "sent", "replace", "error", "terminal")},
                         {"upload": "u1", "name": "cover.png", "size": len(SMALL["png"]), "width": 8, "height": 6, "type": "image/png", "to": PREFIX + "cover.png",
                          "public": PUBLIC + "cover.png", "state": "ready", "sent": False, "replace": False, "error": "", "terminal": None})
        self.assertEqual(self.kinds("chat")[0]["text"], "Here it is.")
        kept = self.home / "chats" / "c1" / m["stored"]
        self.assertEqual((kept.read_bytes(), stat.S_IMODE(kept.stat().st_mode)), (SMALL["png"], 0o600))
        shown = self.page()
        self.assertFalse({"path", "stored", "sha256", "terminal"} & set(shown))
        self.assertTrue(shown["mark"])
        self.assertEqual(self.news, ["upload"])
        self.assertEqual(self.chats.uploads.picture(self.chat["project"], "c1", m["id"]), ("image/png", SMALL["png"]))

    def test_a_mistake_makes_no_card_and_gives_the_real_reason(self):
        for reply, why in ((upload("gone.png"), "There's no file at"), (upload(to="s3://other/cover.png"), "upload_destinations"),
                           (upload(to=PREFIX + "cover.jpg"), "should end in .png"), (upload("*.png"), "name one file"),
                           (block("upload", id="u1", file="cover.png"), "exactly an id"), (block("upload", id="u1", file="cover.png", to=PREFIX, acl="x"), "exactly an id"),
                           ("```baton-upload\nnope\n```\n", "isn't valid JSON"), (upload() + upload(to=PREFIX + "b.png"), "used twice"), ("```baton-upload\n{", "cut off")):
            with self.subTest(why=why):
                self.chat, self.questions = None, []
                self.says(reply)
                self.assertIn(why, self.questions[0])
                self.assertEqual(len(self.cards()), 1 if "twice" in why else 0)

    def test_an_open_or_live_card_is_used_again_but_not_a_declined_one(self):
        self.says(upload())
        self.says(upload(id="u2"))
        self.assertEqual([m["upload"] for m in self.cards()], ["u2"])
        self.goes()
        self.says(upload())
        self.assertEqual((len(self.cards()), self.state()), (1, "live"))
        self.put("cover.png", png(9, 9))
        self.says(upload())
        self.assertEqual(len(self.cards()), 2)
        self.press("decline")
        self.says(upload())
        self.assertEqual([m["state"] for m in self.cards()], ["live", "declined", "ready"])

    def test_a_live_card_is_not_used_again_once_another_picture_went_there(self):
        self.says(upload())
        self.goes()
        self.put("cover.png", png(9, 9))
        self.says(upload())
        self.goes(ending=THERE, shows=DIFFERENT)
        self.goes("replace")
        self.put("cover.png")
        self.says(upload())
        self.assertEqual([m["state"] for m in self.cards()], ["live", "live", "ready"])

    def test_several_cards_each_go_by_themselves(self):
        self.put("b.png", png(5, 5))
        self.says(upload() + upload("b.png", id="u2") + parts("one", "both", "other") + job("one", needs=["u1"]) + job("both", needs=["u1", "u2"]) + job("other"))
        self.assertEqual(self.started(), ["other"])
        self.assertEqual(self.why("both"), "waits for you to upload “cover.png” and “b.png”")
        self.assertEqual(self.onward.asks(self.chat), 2)
        self.goes(m=self.card(1))
        self.assertEqual((self.started(), self.why("both")), (["other"], "waits for you to upload “cover.png”"))
        self.goes(m=self.card(0))
        self.assertEqual(self.started(), ["other", "one", "both"])


class Clicking(Cards):
    def test_nothing_starts_before_the_click_and_then_with_exactly_these_arguments(self):
        self.says(upload())
        for _ in range(3):
            self.tick(60)
        self.restart()
        self.works()
        self.assertEqual((self.begun, self.compared, self.state()), ([], [], "ready"))
        self.press()
        m = self.card()
        self.assertEqual((m["state"], self.begun), ("uploading", []))  # saved first, then started
        saved = json.loads((self.home / "chats" / "c1.json").read_text())["messages"][-1]
        self.assertEqual((saved["state"], saved["terminal"]), ("uploading", m["terminal"]))
        self.works()
        kept = str((self.home / "chats" / "c1" / m["stored"]).absolute())
        argv = ["aws", "s3api", "put-object", "--bucket", "example-bucket", "--key", "blog/cover.png", "--body", kept, "--content-type", "image/png",
                "--no-cli-pager", "--no-cli-auto-prompt", "--if-none-match", "*"]
        self.assertEqual(self.begun, [("Upload cover.png", argv, self.chat["project"], m["terminal"])])
        self.assertEqual(self.compared, [(PUBLIC + "cover.png", SMALL["png"])])
        self.assertEqual((m["state"], m["sent"], self.closed), ("live", True, [m["terminal"]]))

    def test_the_settings_cache_control_goes_along(self):
        self.set_config(upload_destinations=[dict(ALLOWED[0], cache_control="no-cache")])
        self.says(upload())
        self.goes()
        argv = self.begun[0][1]
        self.assertEqual(argv[argv.index("--cache-control") + 1], "no-cache")

    def test_a_wrong_mark_and_a_double_click(self):
        self.says(upload())
        self.refused("changed since the page showed it", mark="x")
        mark = self.page()["mark"]
        self.press(mark=mark)
        self.refused("changed since the page showed it", mark=mark)
        self.refused("can't be done with this card now")
        self.works()
        self.refused("changed since the page showed it", mark=mark)
        self.assertEqual(len(self.begun), 1)

    def test_each_try_has_its_own_mark(self):
        self.says(upload())
        self.goes(ending=DENIED)
        first = self.page()["mark"]
        self.goes(ending=DENIED)
        self.assertNotEqual(self.page()["mark"], first)
        self.refused("changed since", mark=first)

    def test_only_the_buttons_a_state_has(self):
        self.says(upload())
        for do in ("replace", "check", "delete", ""):
            self.refused("can", do)
        self.goes(ending=DENIED)
        self.refused("can't be done", "check")  # it never left
        self.goes()
        for do in ("upload", "replace", "check", "decline"):
            self.refused("can't be done", do)

    def test_a_file_that_changed_refreshes_the_card_and_sends_nothing(self):
        self.says(upload())
        old = self.card()["stored"]
        self.put("cover.png", png(30, 20))
        self.refused("picture changed since this card was made, so nothing was sent")
        self.works()
        m = self.card()
        self.assertEqual((self.begun, m["state"], m["width"], m["height"]), ([], "ready", 30, 20))
        self.assertEqual([p.name for p in (self.home / "chats" / "c1").iterdir()], [m["stored"]])
        self.assertNotEqual(m["stored"], old)
        self.goes()
        self.assertEqual((self.compared, self.state()), ([(PUBLIC + "cover.png", png(30, 20))], "live"))

    def test_a_file_that_is_gone_sends_nothing(self):
        self.says(upload())
        (self.project / "cover.png").unlink()
        self.refused("Nothing was sent: There's no file at")
        self.assertEqual((self.todo, self.state()), ([], "ready"))

    def test_a_setting_that_changed_sends_nothing(self):
        self.says(upload())
        self.set_config(upload_destinations=[])
        self.refused("upload_destinations")
        self.assertEqual((self.todo, self.state()), ([], "ready"))
        self.set_config(upload_destinations=[dict(ALLOWED[0], public_address="https://cdn.example.com/")])
        self.refused("public address changed")
        self.assertEqual((self.todo, self.card()["public"]), ([], "https://cdn.example.com/cover.png"))
        self.goes()
        self.assertEqual(self.compared[0][0], "https://cdn.example.com/cover.png")

    def test_a_copy_that_was_lost_is_made_again(self):
        self.says(upload())
        (self.home / "chats" / "c1" / self.card()["stored"]).unlink()
        self.goes()
        self.assertEqual((self.state(), self.compared[0][1]), ("live", SMALL["png"]))

    def test_declining_and_uploading_after_all(self):
        self.says(upload())
        self.press("decline")
        self.assertEqual((self.state(), self.onward.asks(self.chat)), ("declined", 0))
        self.goes()
        self.assertEqual(self.state(), "live")

    def test_no_model_job_or_request_can_press_a_button(self):
        self.says(upload() + block("change", decision="u1", answer="Upload") + block("upload", id="u2", file="cover.png", to=PREFIX + "cover.png", state="live")
                  + block("job", task="do a", touches=["a/"], do="upload"))
        self.says(block("upload", id="u1", file="cover.png", to=PREFIX + "cover.png", do="upload"))
        self.works()
        self.assertEqual((self.state(), self.begun), ("ready", []))
        project = self.chat["project"]
        page = app.App.__new__(app.App)
        page.settings, page.chats = {"project": project}, self.chats
        m = self.card()
        for what in ("api/chat/start", "api/chat/override", "api/chat/decide", "api/chat/migrated"):
            with self.assertRaises(chats.No):
                page.act(what, {"project": project, "chat": "c1", "message": m["id"], "answers": {"u1": "yes"}})
        with self.assertRaises(chats.No):
            page.act("api/chat/upload", {"project": "/elsewhere", "chat": "c1", "message": m["id"], "do": "upload", "mark": self.page()["mark"]})
        with self.assertRaises(chats.No):
            page.act("api/chat/upload", {"project": project, "chat": "c1", "message": m["id"], "do": "upload"})
        self.assertEqual((self.todo, self.state()), ([], "ready"))
        page.act("api/chat/upload", {"project": project, "chat": "c1", "message": m["id"], "do": "upload", "mark": self.page()["mark"]})
        self.assertEqual(self.state(), "uploading")
        self.assertEqual(page.upload_picture({"chat": "c1", "message": m["id"]}), ("image/png", SMALL["png"]))
        for asked in ({"chat": "c1", "message": "m1"}, {"chat": "c2", "message": m["id"]}, {"chat": "c1"}):
            with self.assertRaises(chats.No):
                page.upload_picture(asked)

    def test_a_worker_cannot_start_one(self):
        self.chats.uploads.start = uploads._start
        self.says(upload())
        with mock.patch.dict("os.environ", BATON_WORKER="1"), mock.patch.object(terminals, "_start", side_effect=AssertionError):
            self.goes()
        self.assertEqual((self.state(), self.card()["error"]), ("failed", "A worker can't start programs in a terminal."))


class Ending(Cards):
    def setUp(self):
        super().setUp()
        self.says(upload())

    def test_something_else_is_there_and_is_replaced_only_when_you_say_so(self):
        self.goes(ending=THERE, shows=DIFFERENT)
        m = self.card()
        self.assertEqual((m["state"], m["sent"], m["error"]), ("exists", False, DIFFERENT))
        self.refused("can't be done")
        self.goes("replace")
        self.assertEqual((m["state"], m["replace"]), ("live", True))
        self.assertIn("--if-none-match", self.begun[0][1])
        self.assertEqual([a for a in self.begun[0][1] if a not in ("--if-none-match", "*")], self.begun[1][1])

    def test_the_old_one_can_be_kept(self):
        self.goes(ending=THERE, shows=DIFFERENT)
        self.press("decline")
        self.assertEqual(self.state(), "declined")

    def test_the_same_picture_there_already_is_live(self):
        self.goes(ending=THERE)
        self.assertEqual((self.state(), len(self.compared), self.card()["sent"]), ("live", 1, False))

    def test_a_failed_upload_can_be_tried_again(self):
        self.news.clear()
        self.goes(ending=DENIED)
        m = self.card()
        self.assertEqual((m["state"], m["sent"], m["error"], self.compared, self.news), ("failed", False, SECRET, [], ["upload"]))
        first = m["terminal"]
        self.goes()
        self.assertEqual((m["state"], m["error"], len(self.begun)), ("live", "", 2))
        self.assertEqual(self.closed, [first, m["terminal"]])

    def test_one_that_cannot_start(self):
        self.chats.uploads.start = mock.Mock(side_effect=chats.No("There's no folder x any more."))
        self.goes()
        self.assertEqual((self.state(), self.card()["error"], self.card()["sent"]), ("failed", "There's no folder x any more.", False))

    def test_a_failed_comparison_is_never_live_and_can_be_checked_again(self):
        self.goes(shows="curl: (22) 403")
        m = self.card()
        self.assertEqual((m["state"], m["sent"], m["error"], self.closed), ("failed", True, "curl: (22) 403", []))
        self.goes("check", shows=DIFFERENT)
        self.assertEqual((m["state"], m["error"]), ("failed", DIFFERENT))
        self.goes("check")
        self.assertEqual((m["state"], len(self.begun), len(self.compared)), ("live", 1, 3))  # checking sends nothing

    def test_without_the_copy_it_is_not_called_live(self):
        self.goes(shows="curl: (22) 403")
        (self.home / "chats" / "c1" / self.card()["stored"]).write_bytes(b"something else")
        self.goes("check")
        self.assertEqual((self.state(), len(self.compared)), ("failed", 1))

    def test_a_terminal_that_is_gone(self):
        self.press()
        self.chats.uploads.start = lambda *a: None
        self.works()
        self.assertEqual((self.state(), self.card()["sent"], self.card()["error"]), ("failed", True, uploads.LOST))
        self.goes("check")
        self.assertEqual(self.state(), "live")

    def test_nobody_saw_how_it_ended(self):
        self.goes(ending={"code": None, "stopped": False, "output": "", "problem": "The Mac restarted or the program's helper was ended, so nobody saw how it went."})
        self.assertEqual((self.state(), self.card()["sent"]), ("failed", True))

    def test_an_unreadable_terminal_is_looked_at_again(self):
        tries = iter([chats.No("Try again in a moment."), None, SENT])

        def ending(terminal):
            got = next(tries)
            if isinstance(got, Exception):
                raise got
            return got
        pauses = []
        self.chats.uploads.ending, self.chats.uploads.pause = ending, pauses.append
        self.press()
        self.works()
        self.assertEqual((self.state(), len(pauses)), ("live", 2))

    def test_a_mistake_of_batons_own_ends_as_failed(self):
        self.chats.uploads.same = mock.Mock(side_effect=ZeroDivisionError)
        with mock.patch("traceback.print_exc"):
            self.press()
            self.works()
        self.assertEqual((self.state(), self.card()["sent"], self.chats.uploads.following), ("failed", True, {}))

    def test_live_is_reached_only_through_a_matching_comparison(self):
        for ending in (SENT, THERE, DENIED, dict(SENT, stopped=True), dict(SENT, problem="x"), dict(SENT, code=None)):
            self.goes("replace" if self.state() == "exists" else "upload", ending=ending, shows="no match")
            self.assertIn(self.state(), ("failed", "exists"))

    def test_the_wait_and_the_comparison_do_not_hold_the_lock(self):
        free = []

        def look(answer):
            def other():
                free.append(self.chats.lock.acquire(timeout=2))
                if free[-1]:
                    self.chats.lock.release()
            t = threading.Thread(target=other)
            t.start()
            t.join()
            return answer
        mine = self.chats.uploads
        mine.start, mine.ending, mine.same = lambda *a: look(None), lambda t: look(SENT), lambda p, d: look(None)
        self.press()
        self.works()
        self.assertEqual((free, self.state()), ([True] * 3, "live"))


class Restarting(Cards):
    def test_while_uploading(self):
        self.says(upload())
        self.press()
        begin = self.todo.pop()
        self.chats.uploads.see_through = lambda *a: None
        begin()
        self.starts("", [], "", self.card()["terminal"])  # aws was started, and the app died
        self.begun.clear()
        self.restart()
        self.assertEqual(len(self.todo), 1)
        self.tick()
        self.assertEqual(len(self.todo), 1)  # one follower
        self.works()
        self.assertEqual((self.state(), self.begun), ("live", []))

    def test_before_aws_was_started(self):
        self.says(upload())
        self.press()
        self.todo.clear()
        self.restart()
        self.works()
        self.assertEqual((self.state(), self.card()["sent"], self.begun), ("failed", True, []))

    def test_while_verifying(self):
        self.says(upload() + job("a"))
        self.press()
        self.todo.clear()
        self.card().update(state="verifying", sent=True)
        self.chats.save(self.chat)
        self.restart()
        self.works()
        self.tick()
        self.assertEqual((self.state(), self.begun, len(self.compared), self.started()), ("live", [], 1, ["a"]))

    def test_an_old_follower_does_not_touch_a_newer_try(self):
        self.says(upload())
        self.press()
        old = self.todo.pop()
        self.card().update(state="failed", sent=True)
        self.press()
        old()
        self.assertEqual((self.state(), self.begun), ("uploading", []))
        self.assertEqual(len(self.chats.uploads.following), 1)
        self.works()
        self.assertEqual(self.state(), "live")


class KeepGoing(Cards):
    def test_a_job_waits_until_it_is_live_and_is_told_so(self):
        self.says(upload() + parts("page", "docs") + job("page", needs=["u1"]) + job("docs"))
        self.assertEqual((self.started(), self.why("page"), self.news), (["docs"], "waits for you to upload “cover.png”", ["upload"]))
        self.assertEqual(self.shown()["page"], ("open", "waits for you to upload “cover.png”"))
        self.assertTrue(self.step("page")["timing"]["waits"][-1]["human"])
        self.press()
        self.assertFalse(self.step("page")["timing"]["waits"][-1]["human"])  # your part is done
        self.tick()
        self.assertEqual((self.started(), self.why("page")), (["docs"], "waits until “cover.png” is live"))
        self.works()
        self.tick()
        self.assertEqual(self.started(), ["docs", "page"])
        task = self.sent[-1][-1]
        self.assertIn(f"{PUBLIC}cover.png (image/png, 8 x 6 pixels)", task)
        self.assertIn("don't check or fetch it", task)
        self.assertIsNone(re.search(r"upload|publish|deploy|push", task.removeprefix("do page"), re.I))

    def test_an_upload_no_job_names_holds_every_job_of_that_answer(self):
        self.says(upload() + parts("a", "b") + job("a") + job("b"))
        self.assertEqual(self.started(), [])
        self.goes()
        self.assertEqual(self.started(), ["a", "b"])

    def test_a_failed_upload_keeps_its_jobs_waiting(self):
        self.says(upload() + job("a"))
        self.goes(ending=DENIED)
        self.assertEqual((self.started(), self.why("a"), self.onward.asks(self.chat)), ([], "waits for you, because uploading “cover.png” didn't work", 1))
        self.assertEqual(self.kinds("summary"), [])

    def test_declining_skips_what_needs_it_and_uploading_after_all_starts_it(self):
        self.says(upload() + parts("a", "b", "c") + job("a", needs=["u1"]) + job("b", after=["a"]) + job("c"))
        self.press("decline")
        self.tick()
        self.assertEqual(self.states(), {"a": "left", "b": "left", "c": "starting"})
        self.assertEqual((self.why("a"), self.why("b")), ("skipped: you chose not to upload “cover.png”", "skipped: “a” was skipped"))
        self.ends("c")
        self.assertEqual(len(self.kinds("summary")), 1)
        self.goes()
        self.assertEqual(self.started(), ["c", "a"])

    def test_a_plan_waits_too_and_its_parts_do_not(self):
        self.says(upload() + block("job", task="plan the page", plan_first=True))
        self.assertEqual((self.sent, len(self.cards())), ([], 1))
        self.goes()
        self.assertIn(PUBLIC + "cover.png", self.sent[0][-1])
        self.assertIn("--plan-only", self.sent[0])

    def test_a_part_of_a_plan_that_is_only_an_upload(self):
        self.says(block("job", task="plan the page", plan_first=True))
        plan = {"title": "The page", "decisions": [], "parts": [{"name": "picture", "task": f"Upload cover.png to {PREFIX}"}, {"name": "page", "task": "Show it", "after": ["picture"]}]}
        self.run_as("plan the page", "running")
        (self.home / "runs" / self.job_of("plan the page") / "plan.md").write_text("The plan")
        self.ends("plan the page", plan_only=True, answer="```baton-plan\n" + json.dumps(plan) + "\n```")
        self.assertEqual((len(self.cards()), len(self.sent), self.step("picture")["only_upload"]), (1, 1, True))
        self.goes()
        self.assertEqual((self.states()["picture"], self.shown()["picture"], self.step("picture")["jobs"]), ("done", ("done", ""), []))
        self.assertEqual(self.started()[-1], "page")

    def test_a_task_that_only_asks_for_an_upload(self):
        self.says(parts("picture", "page") + block("job", task=f"Upload cover.png to {PREFIX}", part="picture") + job("page", after=["picture"]))
        self.assertEqual(self.shown()["picture"], ("open", "waits for you to upload “cover.png”"))
        self.goes()
        self.assertEqual(self.started(), ["page"])
        self.ends("page")
        self.assertIn(f"Live at {PUBLIC}cover.png.", self.kinds("summary")[0]["text"])
        self.chat = None
        self.says(block("job", task=f"Upload cover.png to {PREFIX}"))
        self.assertEqual((len(self.cards()), self.chat["steps"], self.questions), (1, [], []))

    def test_a_task_with_a_file_that_is_not_there_makes_nothing(self):
        self.says(block("job", task=f"Upload cover.png and gone.png to {PREFIX} and show them on the page"))
        self.assertEqual((self.cards(), self.sent), ([], []))
        self.assertIn("There's no file at", self.questions[0])

    def test_a_later_job_that_names_an_address_waits_for_its_card(self):
        self.says(upload())
        self.says(parts("a", "b", "c") + block("job", task=f"Show {PUBLIC}cover.png.", touches=["a/"], part="a") + block("job", task=f"Note {PREFIX}cover.png", touches=["b/"], part="b")
                  + block("job", task=f"Show {PUBLIC}cover.png2", touches=["c/"], part="c"))
        self.assertEqual(self.started(), ["c"])
        self.goes()
        self.assertEqual(self.started(), ["c", "a", "b"])

    def test_a_change_to_a_waiting_part(self):
        self.says(upload() + parts("a", "b") + job("a", ["x/"]) + job("b", ["x/"], after=["a"], needs=["u1"]))
        self.goes()
        self.put("b.png", png(5, 5))
        self.says(block("change", part="b", task=f"Show {PREFIX}b.png") + upload("b.png", id="u9"))
        self.assertEqual(self.step("b")["needs"], [uploads.ref(m) for m in self.cards()])

    def test_direct_requests(self):
        project = str(self.project.resolve())
        self.chat = self.chats.all[self.chats.send(project, None, f"Upload cover.png to {PREFIX}", True)]
        self.assertEqual((len(self.cards()), self.chat["steps"]), (1, []))
        self.chats.send(project, self.chat["id"], f"Upload cover.png to {PREFIX} and then show it in the post", True)
        self.tick()
        self.assertEqual((len(self.cards()), self.sent, len(self.chat["steps"])), (1, [], 1))
        self.goes()
        self.assertIn("is finished", self.sent[0][-1])
        self.chats.send(project, self.chat["id"], f"Upload gone.png to {PREFIX}", True)
        self.assertIn("There's no file at", self.kinds("note")[-1]["text"])
        self.assertEqual((len(self.cards()), self.questions), (1, []))  # and no model was asked

    def test_switching_it_off_keeps_the_jobs_waiting_for_their_picture(self):
        self.says(upload() + parts("a", "b", "c", "p") + job("a", needs=["u1"]) + job("b", needs=["u1"], after=["a"])
                  + block("job", task=f"Upload cover.png to {PREFIX}", part="p"))
        self.onward.switch(self.chat, False)
        self.assertEqual([(m["task"], m.get("waits", False), len(m["uploads"])) for m in self.kinds("held")], [("do a", True, 1), ("do b", False, 1)])
        self.goes()
        self.assertEqual([argv[-1][:4] for argv in self.sent], ["do a"])  # b also came after a, so it has its button
        self.assertEqual(self.shown()["p"], ("done", ""))
        self.chats.yours(self.chat["project"], "c1", self.kinds("held")[1]["id"], "held")
        self.assertIn(PUBLIC, self.sent[-1][-1])

    def test_what_the_chat_model_is_told(self):
        self.says(upload())
        self.goes(ending=DENIED)
        self.chats.add(self.chat, "you", text="Well?", direct=False)
        for text in (chats.told(self.card()), self.onward.told(self.chat, True), chats.message_for(self.chat, None, 0)):
            self.assertIn(PUBLIC + "cover.png", text)
            self.assertIn("didn't work", text)
            for private in ("AccessDenied", "arn:", str(self.project), self.card()["sha256"]):
                self.assertNotIn(private, text)
        self.assertEqual(self.page()["error"], SECRET)  # only you see it


class WithoutKeepGoing(Cards):
    def held(self):
        return self.kinds("held")

    def start(self, m):
        self.chats.yours(self.chat["project"], self.chat["id"], m["id"], "held")

    def test_every_job_waits_and_starts_by_itself(self):
        heard = self.off(upload() + block("job", task="do a", touches=["a/"]) + block("job", task="do b", touches=["b/"]))
        self.assertIsNone(heard)
        self.assertEqual(([m["text"] for m in self.held()], self.onward.asks(self.chat)), (["Starts by itself once “cover.png” is live."] * 2, 1))
        for m in self.held():
            with self.assertRaises(chats.No):
                self.start(m)
        self.goes(ending=DENIED)
        self.assertEqual(self.sent, [])
        self.goes()
        self.assertEqual([argv[-1][:4] for argv in self.sent], ["do a", "do b"])
        self.assertIn(PUBLIC + "cover.png", self.sent[0][-1])
        self.assertTrue(all(m["done"] and m["itself"] for m in self.held()))
        self.tick()
        self.assertEqual(len(self.sent), 2)

    def test_it_starts_after_a_restart_too(self):
        self.off(upload() + block("job", task="do a"))
        self.press()
        self.works()
        self.restart()
        self.assertEqual(len(self.sent), 1)

    def test_one_whose_files_another_job_has_keeps_its_button(self):
        self.off(block("job", task="do a", touches=["src/"]))
        self.off(upload() + block("job", task="do b", touches=["src/x.py"]))
        self.goes()
        [m] = self.held()
        self.assertEqual((len(self.sent), m.get("done"), m["waits"]), (1, None, False))
        self.assertIn("Start it when that one is done", m["text"])
        self.alive.clear()
        self.codes = {argv: (1, "") for argv in [x["job"] for x in self.kinds("job")]}
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.start(m)
        self.assertIn(PUBLIC, self.sent[-1][-1])

    def test_declining_keeps_it_held(self):
        self.off(upload() + block("job", task="do a"))
        self.press("decline")
        self.tick()
        self.assertEqual((self.sent, self.onward.asks(self.chat)), ([], 0))
        with self.assertRaises(chats.No):
            self.start(self.held()[0])
        self.goes()
        self.assertEqual(len(self.sent), 1)

    def test_only_an_upload_mistakes_and_a_part(self):
        self.assertIsNone(self.off("Press it.\n" + upload()))
        self.assertEqual(self.off(upload("gone.png")), "not_started")
        self.assertIn("There's no file at", self.kinds("note")[-1]["text"])
        self.off(parts("picture", "page") + block("job", task=f"Upload cover.png to {PREFIX}", touches=[], part="picture"))
        self.assertEqual((len(self.cards()), self.held(), self.shown()["picture"]), (1, [], ("open", "waits for you to upload “cover.png”")))
        self.goes()
        self.assertEqual((self.shown()["picture"], self.sent), (("done", ""), []))

    def test_a_live_picture_holds_nothing_up(self):
        self.off(upload())
        self.goes()
        self.off(block("job", task=f"Show {PUBLIC}cover.png"))
        self.assertIn("Baton confirmed that", self.sent[0][-1])

    def test_a_plan_waits_too(self):
        self.off(upload() + block("job", task="plan it", plan_first=True))
        self.assertEqual(self.sent, [])
        self.goes()
        self.assertIn("--plan-only", self.sent[0])

    def test_direct_requests(self):
        project = str(self.project.resolve())
        self.chat = self.chats.all[self.chats.send(project, None, f"Upload cover.png to {PREFIX}", True, keep=False)]
        self.assertEqual((len(self.cards()), self.held(), self.sent), (1, [], []))
        self.chats.send(project, self.chat["id"], f"Upload cover.png to {PREFIX} and then show it in the post", True)
        self.assertEqual((len(self.held()), self.sent), (1, []))
        self.goes()
        self.assertEqual(len(self.sent), 1)
        self.chats.send(project, self.chat["id"], f"Upload gone.png to {PREFIX}", True)
        self.assertIn("There's no file at", self.kinds("note")[-1]["text"])


class Around(Cards):
    def test_a_refused_upload_points_at_the_setting(self):
        for to, hinted in (("s3://elsewhere/x/", True), (PREFIX, False)):
            self.chat = None
            self.says(block("job", task=f"Look, then upload the picture to {to}."))
            self.turned_away(self.chat["steps"][0]["name"], 3, "Baton refused this.")
            [m] = self.kinds("refused")
            self.assertEqual("upload_hint" in m, hinted)
            if hinted:
                self.assertIn("s3://elsewhere/x/ yet", m["upload_hint"])
                self.assertIn("upload_destinations", m["upload_hint"])

    def test_deleting_and_expiry(self):
        self.says(upload())
        bin = self.chats.deleting
        self.assertIsNone(bin.deadline(self.chat, {}))
        self.press()
        with self.assertRaises(chats.No) as caught:
            bin.delete(self.chat["project"], [{"id": "c1"}])
        self.assertIn("is uploading a picture right now", str(caught.exception))
        self.assertIsNone(bin.deadline(self.chat, {}))
        self.works()
        self.assertEqual(self.state(), "live")
        self.assertIsNotNone(bin.deadline(self.chat, {}))
        self.assertEqual(len(bin.delete(self.chat["project"], [{"id": "c1"}])["deleted"]), 1)

    def test_search_carrying_over_and_sounds(self):
        self.says(upload())
        for words in ("cover.png", "example-bucket blog", "amazonaws"):
            self.assertEqual(search.search([self.chat], words, {})[0]["message"], self.card()["id"])
        self.assertEqual(search.search([self.chat], self.card()["sha256"][:20], {}), [])
        self.assertIn(f"cover.png to {PREFIX}cover.png", carry.note(self.chat, self.watch, "x"))
        self.goes()
        self.assertNotIn("isn't live yet", carry.note(self.chat, self.watch, "x"))
        self.assertEqual((sounds.kind_of("upload"), "upload" in sounds.TITLES), ("needs", True))
        bell = sounds.Bell(self.watch, self.chats, lambda: sounds.DEFAULTS, play=lambda *a: None, clock=lambda: self.now)
        bell.replied(self.chat, "upload")
        self.now += 5
        bell.tick()
        self.assertEqual([(n["title"], n["body"], n["chat"]) for n in bell.told()], [(sounds.TITLES["upload"], "Chat “Bread” in project", "c1")])

    def test_an_open_card_is_ongoing_work(self):
        self.says(upload())
        turn = self.chats.add(self.chat, "you", text="What is bread?", direct=False)
        cfg = self.watch.config(self.chat["project"])
        ongoing = (None, "there is ongoing work or an open decision")
        self.assertEqual(self.chats.trial_question(self.chat, turn, cfg), ongoing)
        self.press()
        self.assertEqual(self.chats.trial_question(self.chat, turn, cfg), ongoing)
        self.works()
        self.assertNotEqual(self.chats.trial_question(self.chat, turn, cfg), ongoing)

    def test_an_exact_replacement_is_only_text(self):
        flag = onward.shortcuts.argument({"text": "x"})
        self.assertEqual(self.onward.pictures({"messages": []}, f"Upload cover.png to {PREFIX}", [flag]), ([], False, None))

    def test_prompts(self):
        on, off, without = prompts.chat("/x", True, True, ALLOWED), prompts.chat("/x", True, False, ALLOWED), prompts.chat("/x", True, True)
        for text in (on, off):
            self.assertIn(f'{{"id": "u1", "file": "~/Downloads/cover.webp", "to": "{PREFIX}cover.webp"}}', text)
            self.assertIn(f"  - {PREFIX} (public address {PUBLIC})", text)
        self.assertIn('"needs": ["u1"]', on)
        self.assertNotIn('"needs": ["u1"]', off)
        self.assertNotIn("baton-upload", without)
        self.assertIn("upload_destinations is missing", without)
        self.assertIn("Never deploy, publish, upload", prompts.EXTERNAL)


class Page(AppTest):
    """The preview, from the running app."""
    def test_only_a_cards_kept_copy_is_given(self):
        project, folder = str(self.project.resolve()), self.home / "chats" / "c1"
        (self.project / ".baton.json").write_text(json.dumps(dict(PROJECT_CONFIG, upload_destinations=ALLOWED)))
        folder.mkdir(parents=True)
        data = SMALL["png"]
        (folder / "upload-2-ab.png").write_bytes(data)
        card = {"id": "m2", "n": 2, "kind": "upload", "at": 1, "upload": "u1", "name": "cover.png", "file": "cover.png", "path": str(self.project / "cover.png"), "stored": "upload-2-ab.png",
                "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "width": 8, "height": 6, "type": "image/png", "to": PREFIX + "cover.png",
                "public": PUBLIC + "cover.png", "state": "ready", "sent": False, "replace": False, "error": "", "terminal": None, "text": "Upload cover.png"}
        you = {"id": "m1", "n": 1, "kind": "you", "at": 1, "text": "please", "direct": False}
        (folder.parent / "c1.json").write_text(json.dumps({"id": "c1", "project": project, "title": "Bread", "created": 1, "updated": 1, "count": 2, "messages": [you, card], "sessions": {},
                                                           "reported": {}, "busy": None, "first_back": 0, "keep": True}))
        self.open_app()
        status, headers, _ = self.ask("GET", "/api/upload/picture?chat=c1&message=m2")
        self.assertEqual((status, headers["Content-Type"], headers["Content-Length"]), (200, "image/png", str(len(data))))
        for asked in ("chat=c1&message=m1", "chat=c1&message=../../x", "chat=nope&message=m2", ""):
            self.assertEqual(self.ask("GET", "/api/upload/picture?" + asked)[0], 400, asked)
        self.assertEqual(self.ask("GET", "/api/upload/picture?chat=c1&message=m2", secret=False)[0], 403)
        self.assertIn("changed since", self.post("chat/upload", 400, chat="c1", message="m2", do="upload", mark="x")["error"])
        [shown] = [m for m in self.get("chat?id=c1")["messages"] if m["kind"] == "upload"]
        self.assertEqual(self.post("chat/upload", chat="c1", message="m2", do="decline", mark=shown["mark"]), {})
        self.assertEqual(self.get("chat?id=c1")["messages"][1]["state"], "declined")


del AppTest, Pretend

if __name__ == "__main__":
    unittest.main()
