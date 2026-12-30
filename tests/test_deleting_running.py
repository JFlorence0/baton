"""Deleting a chat with a job that isn't finished: "Delete when it finishes", and "Stop, undo and delete" (baton/deleting.py)."""
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from app_helpers import wait_for
from helpers import PROJECT_CONFIG, ROOT
from test_cards import PASS, CardTest
from test_deleting import Opened
from test_footprint import Job, RecordTest
from test_onward import Pretend, block, job, parts
from test_undo import Cut, tree

sys.path.insert(0, str(ROOT))
from baton import app, chats, deleting, footprint, jobs, onward, runs, sounds, undo, watch  # noqa: E402


class Leaving(Pretend):
    """"Delete when it finishes", in a chat that keeps going, with pretend jobs. The project isn't in git."""

    def open(self):
        super().open()
        self.bin = self.chats.deleting
        self.bin.go = lambda work, chat_id: work(chat_id)  # right away, instead of on a thread

    def ask(self):
        return self.bin.delete(self.chat["project"], [{"id": "c1"}])["ask"][0]

    def leave(self, how="after"):
        return self.bin.delete(self.chat["project"], [{"id": "c1", "how": how, "seen": self.ask()["seen"]}])

    def stays(self, words, paused):
        """The delete was called off, you were told once, and nothing starts by itself."""
        self.assertEqual((list(self.chats.all), list(self.chats.bin), self.chat.get("leaving"), self.news), (["c1"], [], None, ["kept"]))
        self.assertIn(words, self.kinds("note")[-1]["text"])
        self.assertEqual((bool(self.chat.get("paused")), "Carry on" in self.kinds("note")[-1]["text"]), (paused, paused))
        sent = len(self.sent)
        self.tick(100)
        self.assertEqual((len(self.sent), self.news.count("kept")), (sent, 1))

    def test_it_goes_when_the_job_is_done_and_what_is_lined_up_never_starts(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c", ["a/"]))
        self.begins("a")
        f = self.ask()
        self.assertEqual(([(o["name"], o["why"]) for o in f["open"]], f["ways"], f["after_why"]), ([("a", "running"), ("b", "lined up"), ("c", "lined up")], ["after", "undo"], None))
        self.assertEqual(self.leave(), {"deleted": [], "leaving": ["c1"], "undo": []})
        self.tick()
        self.assertEqual(self.chats.listed(self.chat["project"], {})[0]["leaving"], {"at": self.now, "jobs": ["a"]})
        self.assertIn("once its job finishes", self.why("c"))
        for call, args in ((self.chats.send, ("c1", "and this", False)), (self.chats.control, ("c1", "off"))):
            with self.assertRaisesRegex(chats.No, "Keep it"):
                call(self.chat["project"], *args)
        self.restart()  # it's in the chat's file
        self.assertEqual(list(self.chats.all), ["c1"])
        self.ends("a")
        self.assertEqual((list(self.chats.bin), self.started(), self.news, self.kinds("summary")), (["c1"], ["a"], [], []))
        self.bin.restore(self.chat["project"], ["c1"])
        self.chat = self.chats.all["c1"]
        self.tick()
        self.assertEqual((self.started(), self.chat.get("leaving"), self.why("b")), (["a"], None, "paused"))

    def test_keep_it_lets_what_is_lined_up_go_on(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.begins("a")
        self.leave()
        with self.assertRaises(chats.No):
            self.bin.keep(self.chat["project"], "c1", True)
        self.bin.keep(self.chat["project"], "c1", False)
        self.ends("a")
        self.assertEqual((self.started(), list(self.chats.all), self.chat["paused"] if "paused" in self.chat else None), (["a", "b"], ["c1"], None))
        with self.assertRaises(chats.No):
            self.bin.keep(self.chat["project"], "c1", False)

    def test_a_job_that_fails_keeps_the_chat_and_is_not_repaired_by_itself(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.begins("a")
        self.leave()
        self.ends("a", "not_finished", message="it broke")
        self.stays("“a” failed, so this chat wasn't deleted", True)
        self.onward.carry_on(self.chat)
        self.tick()
        self.assertEqual(self.started(), ["a", "a"])

    def test_a_job_that_needs_you_keeps_the_chat(self):
        self.says(job("a"))
        self.begins("a")
        self.leave()
        self.run_as("a", "needs_decision", decision="Blue?")
        self.tick()
        self.assertEqual(self.news.pop(0), "needs_decision")
        self.stays("“a” waits for your answer", False)
        f = self.ask()
        self.assertEqual((f["ways"], f["after_why"]), (["undo"], "It waits for your answer, so it can't finish by itself."))
        with self.assertRaisesRegex(chats.No, "waits for your answer"):
            self.leave()

    def test_one_you_stop_yourself_and_stop_all(self):
        for how in ("stop", "stop_all"):
            with self.subTest(how):
                self.chat, self.news[:] = None, []
                self.says(job("a"))
                self.begins("a")
                self.leave()
                if how == "stop_all":
                    self.onward.halt(self.chat)
                self.ends("a", "stopped")
                self.assertIn("“a” was stopped, so this chat wasn't deleted", self.kinds("note")[-1]["text"])
                self.assertEqual((list(self.chats.all), self.news), (["c1"], ["kept"]))

    def test_one_whose_plan_runs_out_or_that_is_cut_off_goes_on_and_then_the_chat_goes(self):
        self.says(job("a"))
        self.begins("a")
        self.leave()
        self.ends("a", "out_of_plans", out=["claude"], limits=[{"tool": "claude", "resets": None, "time": "2026-01-01T10:00:00"}])
        self.assertEqual((self.states(), list(self.chats.all)), ({"a": "out"}, ["c1"]))
        self.step("a")["wait"]["tools"] = {"claude": {"hit": self.now, "until": self.now}}
        self.tick(400)
        self.assertEqual(self.started(), ["a", "a+"])
        self.begins("a")
        self.now += 1
        self.run_as("a", "running", pid=None)
        self.alive.clear()
        self.tick()
        self.tick(onward.SURE)
        self.assertEqual(self.started(), ["a", "a+", "a+"])
        self.ends("a")
        self.assertEqual((list(self.chats.bin), self.news), (["c1"], []))

    def test_a_job_still_choosing_its_route(self):
        self.says(job("a"))
        self.assertEqual([o["why"] for o in self.ask()["open"]], ["starting"])
        self.leave()
        self.turned_away("a", 5, "balance: 90% used")  # sent off again, with the same words
        self.assertEqual((len(self.sent), self.states()), (2, {"a": "starting"}))
        self.ends("a")
        self.assertEqual(list(self.chats.bin), ["c1"])

    def test_one_that_is_refused_keeps_the_chat(self):
        self.says(job("a"))
        self.leave()
        self.turned_away("a", 3, "refused: run it yourself: make x")
        self.assertIn("“a” was refused", self.kinds("note")[-1]["text"])
        self.assertEqual(list(self.chats.all), ["c1"])

    def test_paused_and_lined_up_only(self):
        self.says(parts("a", "b") + job("a") + job("b", ["a/"]))
        self.begins("a")
        self.onward.halt(self.chat)
        self.ends("a", "stopped")
        f = self.ask()
        self.assertEqual((f["ways"], f["after_why"]), (["undo"], "It goes on only when you press Carry on."))
        self.step("a").update(state="done")
        self.assertEqual((self.ask()["ways"], [o["started"] for o in self.ask()["open"]]), (["now"], [False]))
        self.assertEqual([d["id"] for d in self.leave("now")["deleted"]], ["c1"])

    def test_what_the_chat_model_still_asks_for_is_lined_up_and_a_result_is_not_looked_at(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.begins("a")
        self.leave()
        self.chats.said(self.chat, job("c"), "sonnet medium", "s1")
        self.ends("a", changes_next=["b is different now"])
        self.assertEqual((self.started(), self.questions, list(self.chats.bin)), (["a"], [], ["c1"]))

    def test_a_chat_that_does_not_keep_going(self):
        self.says(job("a"))
        self.begins("a")
        self.chat["keep"] = False
        self.leave()
        self.chats.said(self.chat, block("job", task="more", touches=["z/"]), "sonnet medium", "s1")
        self.assertIn("once its job finishes", self.kinds("held")[0]["text"])
        self.run_as("a", "error")
        self.tick()
        self.stays("“do a” didn't finish", False)

    def test_one_sound_when_it_is_called_off_and_none_when_it_goes(self):
        for status, want in (("done", []), ("error", ["A chat wasn't deleted"])):
            with self.subTest(status):
                self.chat, self.chats.bin = None, {}
                self.says(job("a"))
                self.begins("a")
                self.chat["keep"] = False
                bell = sounds.Bell(self.watch, self.chats, lambda: sounds.DEFAULTS, play=lambda *a: None, clock=lambda: self.now)
                self.chats.heard = bell.replied
                self.leave()
                self.run_as("a", status)
                self.now += 1
                self.tick()  # the chat's own look comes first here, and the bell's after it
                for _ in range(4):
                    bell.tick()
                    self.now += 3
                self.assertEqual([n["title"] for n in bell.news], want)


class Undoing(Opened, RecordTest):
    """"Stop, undo and delete", with real files and git. Only the stopping is pretend."""

    def setUp(self):
        super().setUp()
        self.put(".baton.json", json.dumps(PROJECT_CONFIG))
        self.commit()
        self.put("mine.txt", "yours, from before\n")
        self.now, self.news, self.jobs, self.alive = time.time(), [], {}, None
        for where, name, pretend in ((jobs, "stop_fully", self.stop), (watch, "report", lambda run: "its report")):
            one = mock.patch.object(where, name, pretend)
            one.start()
            self.addCleanup(one.stop)
        self.open()

    def open(self):
        super().open()
        self.bin.go = lambda work, chat_id: work(chat_id)
        self.chats.heard = lambda chat, what, job=None: self.news.append(what)

    def reopen(self):
        self.open()
        self.bin.go_on()

    def stop(self, run):
        self.assertEqual(deleting.undo_state(self.chats.all["c"]), "stopping")
        if self.alive:
            return False, self.alive
        if runs.Run(run.dir).state["status"] == "running":
            self.jobs[run.id].stop()
        return True, "stopped"

    def job(self):
        """One that changed a file you had changed already, a clean one, and made one."""
        one = Job(self.project)
        self.jobs[one.run.id] = one
        for path in ("mine.txt", "old.txt", "made/new.txt"):
            one.edit(path, "the job's\n")
        return one

    def begin(self, *more, **chat):
        """A chat with this job in it, stopped, and the list shown."""
        self.before = tree(self.project)
        one = self.job()
        self.after = tree(self.project)
        for change in more:
            change()
        self.chat("c", one.run.id, **chat)
        self.assertEqual(self.bin.delete(str(self.project), [{"id": "c", "how": "undo", "seen": self.finding("c")["seen"]}]), {"deleted": [], "leaving": [], "undo": ["c"]})
        return one

    def shown(self):
        return self.bin.undo_of(str(self.project), "c")

    def do(self, what):
        return self.bin.do(str(self.project), "c", what)

    def test_nothing_is_put_back_until_you_say_so_and_then_all_of_it(self):
        self.begin()
        s = self.shown()
        [row] = s["jobs"]
        self.assertEqual((s["state"], s["can"], row["back_count"], row["stays"], row["built_on"]), ("asking", ["undo", "keep"], 3, [], []))
        self.assertEqual((tree(self.project), self.chats.listed(str(self.project), {})[0]["asks"]), (self.after, 1))
        self.do("undo")
        self.assertEqual((tree(self.project), self.gone(), self.news), (self.before, ["c"], []))
        self.assertEqual(self.bin.listed(str(self.project))[0]["stayed"], [])  # yours from before is uncommitted, and not the job's
        self.bin.restore(str(self.project), ["c"])
        self.assertEqual((tree(self.project), self.shown()["state"], self.shown()["can"]), (self.before, "done", ["delete", "redo"]))
        [said] = [m for m in self.chats.all["c"]["messages"] if m["kind"] == "undo"]
        self.assertIn("Baton put back 3 files", said["text"])
        self.do("redo")
        self.assertEqual((tree(self.project), self.shown()["way"], self.shown()["can"]), (self.after, "redo", ["delete"]))
        self.assertEqual(list(self.chats.all), ["c"])
        self.do("delete")
        self.assertEqual((self.gone(), tree(self.project)), (["c"], self.after))

    def test_what_stays_is_in_the_list_and_does_not_hold_the_delete_back(self):
        self.begin(lambda: self.put("stray.txt", "a script\n"))
        self.assertEqual([(f["path"], f["why"]) for f in self.shown()["jobs"][0]["stays"]], [("stray.txt", footprint.UNSURE)])
        self.do("undo")
        self.assertEqual((self.gone(), self.bin.listed(str(self.project))[0]["stayed"]), (["c"], ["stray.txt"]))
        self.assertIn("stray.txt (not sure who changed this)", self.saved_chat("c")["messages"][-1]["text"])

    def test_a_file_that_could_not_be_put_back_after_all_keeps_the_chat(self):
        self.begin()
        self.put("old.txt", "yours, a moment ago\n")
        self.do("undo")
        s = self.shown()
        self.assertEqual((s["state"], s["can"], s["jobs"][0]["back_count"], [(f["path"], f["why"]) for f in s["jobs"][0]["stays"]]), ("done", ["delete", "redo"], 2, [("old.txt", undo.LATER)]))
        self.assertEqual((self.gone(), self.news, (self.project / "old.txt").read_text()), ([], ["undo_left"], "yours, a moment ago\n"))
        self.assertEqual([d["id"] for d in self.do("delete")["deleted"]], ["c"])
        with self.assertRaises(chats.No):
            self.do("delete")

    def test_keep_the_changes(self):
        waits = {"id": "s1", "name": "next", "task": "t", "touches": [], "flags": [], "part": None, "job": None, "jobs": [], "after": [], "needs": [], "why": "", "state": "waiting", "repairs": 0}
        self.begin(keep=True, steps=[waits])
        self.do("keep")
        self.chats.tick()
        chat = self.chats.all["c"]
        self.assertEqual((tree(self.project), self.shown(), chat["steps"][0]["state"], bool(chat["paused"]), self.gone()), (self.after, None, "waiting", True, []))
        with self.assertRaisesRegex(chats.No, "no undo"):
            self.do("undo")

    def test_when_something_of_the_job_is_still_alive_nothing_is_undone(self):
        self.alive = "something that it started is still going"
        self.begin()
        s = self.shown()
        self.assertEqual((s["state"], s["why"], s["can"], self.news), ("stuck", "Something that it started is still going", ["undo", "keep"], ["undo_left"]))
        self.do("undo")
        self.assertEqual((self.shown()["state"], tree(self.project)), ("stuck", self.after))
        self.alive = None
        self.do("undo")  # it's gone now, so you get the list first
        self.assertEqual((self.shown()["state"], tree(self.project)), ("asking", self.after))
        self.do("undo")
        self.assertEqual((tree(self.project), self.gone()), (self.before, ["c"]))

    def test_a_job_that_went_on_after_the_list_gives_a_new_one(self):
        one = self.begin()
        one.run = runs.Run(one.run.dir)
        one.go_on()
        one.edit("sub/deep.txt", "the job's\n")
        self.do("undo")
        self.assertEqual((self.shown()["state"], self.shown()["jobs"][0]["back_count"], (self.project / "old.txt").read_text()), ("asking", 4, "the job's\n"))
        self.do("undo")
        self.assertEqual((tree(self.project), self.gone()), (self.before, ["c"]))

    def test_a_finished_job_that_built_on_it_is_named(self):
        later = []

        def build():
            later.append(Job(self.project))
            later[0].stop()
        self.begin(build)
        [built] = self.shown()["jobs"][0]["built_on"]
        self.assertEqual((built["job"], sorted(built["files"])), (later[0].run.id, ["made/new.txt", "mine.txt", "old.txt"]))

    def test_a_job_that_asked_you_something_does_not_ask_any_more(self):
        one = Job(self.project)
        one.edit("old.txt", "the job's\n")
        one.stop()
        one.run.state["status"] = "needs_decision"
        one.run.write_state()
        self.chat("c", one.run.id)
        self.bin.delete(str(self.project), [{"id": "c", "how": "undo", "seen": self.finding("c")["seen"]}])
        self.do("undo")
        self.assertEqual((self.gone(), (self.project / "old.txt").read_text(), bool(runs.Run(one.run.dir).state["dismissed"])), (["c"], "one\n", True))

    def test_nothing_starts_in_the_project_while_files_are_put_back(self):
        self.begin()
        step = {"id": "s1", "name": "next", "task": "t", "touches": ["z/"], "flags": [], "attached": [], "part": None, "job": None, "jobs": [], "after": [], "needs": [], "free": True, "why": "", "state": "waiting", "repairs": 0}
        waits, plain, sent, seen = self.chat("waits", keep=True, steps=[step]), self.chat("plain"), [], {}
        self.chats.onward.spawn = lambda argv, job, cwd=None: sent.append(job) or mock.Mock(wait=lambda: 0)
        page = app.App(str(self.project))
        page.watch, page.chats = self.watch, self.chats
        page.bell = mock.Mock(waiting=[])
        real, outside = undo.undo, Job(self.project)
        outside.stop()

        def meanwhile(run):
            self.chats.tick()
            seen.update(why=waits["steps"][0]["why"], restart=page.busy_with(), sent=list(sent), other=self.bin.putting("/elsewhere"), inside=self.bin.putting(str(self.project / "sub")))
            free = []
            look = threading.Thread(target=lambda: free.append(self.chats.lock.acquire(timeout=1)) or (free[0] and self.chats.lock.release()))
            look.start()
            look.join()
            seen["lock"] = free
            for name, call in (("send", lambda: self.chats.send(str(self.project), "plain", "do it", True)), ("pick up", lambda: page.may_go_on(outside.run)),
                               ("the same chat", lambda: self.chats.send(str(self.project), "c", "hello", False)), ("again", lambda: self.finding("c"))):
                seen[name] = self.refused(call)
            return real(run)
        with mock.patch.object(undo, "undo", side_effect=meanwhile):
            self.do("undo")
        self.assertEqual((seen["why"], seen["restart"], seen["sent"], seen["other"], seen["inside"], seen["lock"]),
                         ("waits until files have been put back in this project", "the files have been put back", [], False, True, [True]))
        for name in ("send", "pick up"):
            self.assertIn("putting files back in this project", seen[name], name)
        for name in ("the same chat", "again"):
            self.assertIn("being worked on", seen[name], name)
        self.assertEqual((self.gone(), page.busy_with(), plain["messages"]), (["c"], None, []))
        self.chats.tick()
        self.assertEqual(len(sent), 1)  # and then it does

    def cut(self, *where):
        """The app is killed right there, and started again."""
        with mock.patch.object(*where, side_effect=Cut), self.assertRaises(Cut):
            self.do("undo")
        self.assertTrue(self.bin.putting(str(self.project)) or where[1] == "go_or_tell")
        self.reopen()
        self.assertEqual((tree(self.project), self.gone(), undo.unfinished()), (self.before, ["c"], []))
        [said] = [m for m in self.saved_chat("c")["messages"] if m["kind"] == "undo"]
        self.assertEqual(said["jobs"][0]["back_count"], 3)

    def test_the_app_is_killed_before_a_file_is_touched(self):
        self.begin()
        self.cut(undo, "patches")

    def test_the_app_is_killed_halfway(self):
        self.begin()
        real, done = undo.Carry.swap, []

        def one_file(carry, f):
            if done:
                raise Cut
            done.append(f["path"])
            return real(carry, f)
        with mock.patch.object(undo.Carry, "swap", one_file), self.assertRaises(Cut):
            self.do("undo")
        half = tree(self.project)
        self.assertNotIn(half, (self.before, self.after))
        self.open()
        self.assertTrue(self.bin.putting(str(self.project)))  # from the first moment, before anything is finished
        self.bin.go_on()
        self.assertEqual((tree(self.project), self.gone(), undo.unfinished()), (self.before, ["c"], []))

    def test_the_app_is_killed_after_the_files_and_before_that_is_saved(self):
        self.begin()
        self.cut(deleting, "row_of")

    def test_the_app_is_killed_before_the_chat_is_deleted(self):
        self.begin()
        self.cut(self.bin, "go_or_tell")

    def test_the_app_is_killed_while_the_job_is_stopped(self):
        with mock.patch.object(deleting.Deleting, "stop_one", side_effect=Cut), self.assertRaises(Cut):
            self.begin()
        self.reopen()
        self.assertEqual((self.shown()["state"], tree(self.project)), ("asking", self.after))

    def test_an_undo_that_cant_be_finished_yet_says_so_and_goes_on_later(self):
        self.begin()
        with mock.patch.object(undo.Carry, "swap", side_effect=Cut), self.assertRaises(Cut):
            self.do("undo")
        self.project.rename(self.tmp / "unplugged")
        self.reopen()
        u = deleting.brief_undo(self.chats.all["c"])
        self.assertEqual((u["state"], u["can"], self.news, self.bin.putting(str(self.project))), ("stuck", ["undo"], ["undo_left"], False))
        self.assertIn("isn't there", u["why"])
        (self.tmp / "unplugged").rename(self.project)
        self.do("undo")
        self.assertEqual((tree(self.project), self.gone()), (self.before, ["c"]))

    def test_a_mistake_of_batons_own_is_said_and_never_holds_up_a_restart(self):
        self.begin()
        del self.bin.go  # the real one
        with mock.patch.object(undo, "undo", side_effect=ZeroDivisionError), mock.patch.object(deleting.traceback, "print_exc"):
            self.do("undo")
            wait_for(lambda: self.news, what="the news")
        self.assertEqual((self.shown()["state"], self.shown()["why"], self.bin.at_work()), ("stuck", "Baton hit a mistake of its own (ZeroDivisionError)", None))

    def test_two_open_jobs_in_one_chat(self):
        self.before = tree(self.project)
        one, two = self.job(), Job(self.project)
        self.jobs[two.run.id] = two
        two.edit("sub/deep.txt", "the other's\n")
        self.chat("c", one.run.id, two.run.id)
        self.bin.delete(str(self.project), [{"id": "c", "how": "undo", "seen": self.finding("c")["seen"]}])
        self.assertEqual(sorted(r["back_count"] for r in self.shown()["jobs"]), [1, 3])
        self.do("undo")
        self.assertEqual((tree(self.project), self.gone()), (self.before, ["c"]))

    def test_several_chats_each_in_its_own_way(self):
        self.job()
        [one] = self.jobs.values()
        other = Job(self.project)
        self.chat("c", one.run.id)
        self.chat("after", other.run.id)
        self.chat("clear")
        ask = {f["id"]: f["seen"] for f in self.delete("c", "after", "clear")["ask"]}
        half = self.bin.delete(str(self.project), [{"id": "c", "how": "undo", "seen": ask["c"]}, {"id": "after"}, {"id": "clear"}])
        self.assertEqual((sorted(half), self.gone(), self.shown()), (["ask"], [], None))  # all of them or none
        got = self.bin.delete(str(self.project), [{"id": "c", "how": "undo", "seen": ask["c"]}, {"id": "after", "how": "after", "seen": ask["after"]}, {"id": "clear"}])
        self.assertEqual(([d["id"] for d in got["deleted"]], got["leaving"], got["undo"], self.shown()["state"]), (["clear"], ["after"], ["c"], "asking"))


class InTheApp(CardTest):
    """The real app, real jobs and real processes. Only the AI tools are pretend."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, BATON_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def send(self, text, **more):
        return self.post("chat/send", text=text, direct=True, **more)["chat"]

    def answer(self, chat, how):
        [f] = self.post("chats/delete", chats=[{"id": chat}])["ask"]
        self.assertIn(how, f["ways"])
        return self.post("chats/delete", chats=[{"id": chat, "how": how, "seen": f["seen"]}])

    def undo_in(self, chat, *states):
        def look():
            got = self.get(f"chat/undo?id={chat}")["undo"]
            return got and got["state"] in states and got
        return wait_for(look, 40, f"the undo to be {states}")

    def deleted(self):
        return [d["id"] for d in self.get("state")["deleted"]]

    def test_a_worker_that_ignores_a_polite_stop(self):
        self.put("old.txt", "one\nyours\n")
        before = tree(self.project)
        self.scenario(claude=[{"do": "hangs", "stubborn": True, "write": {"old.txt": "the job's\n", "new.txt": "x\n"}}])
        self.open_app()
        chat = self.send("feature: add a timer")
        pids = wait_for(lambda: (self.fake / "hanging").exists() and (self.fake / "hanging").read_text().split(), what="the worker")
        wait_for(lambda: len(self.state()["attempts"][-1]["files"]) >= 2, what="its edits")
        self.assertEqual(self.answer(chat, "undo")["undo"], [chat])
        s = self.undo_in(chat, "asking", "stuck")
        self.assertEqual((s["state"], sorted(f["path"] for f in s["jobs"][0]["back"])), ("asking", ["new.txt", "old.txt"]), s)
        self.assertFalse(any(runs.started_at(int(p)) for p in pids))
        self.assertNotEqual(tree(self.project), before)
        self.post("chat/undo", chat=chat, do="undo")
        wait_for(lambda: self.deleted() == [chat], 30, "the chat to go")
        self.assertEqual(tree(self.project), before)
        self.post("chats/restore", chats=[chat])
        self.assertEqual(self.get("state")["chats"][0]["undo"]["can"], ["delete", "redo"])

    def test_the_app_is_killed_halfway_through_an_undo(self):
        before = tree(self.project)
        self.scenario(claude=[{"do": "hangs", "write": {"old.txt": "the job's\n", "gone.txt": "the job's\n"}}])
        self.open_app()
        chat = self.send("feature: add a timer")
        wait_for(lambda: (self.fake / "hanging").exists() and len(self.state()["attempts"][-1]["files"]) >= 2, what="its edits")
        self.answer(chat, "undo")
        self.undo_in(chat, "asking")
        run = runs.Run(self.runs()[-1])
        with open(self.home / "undo.lock", "a") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)  # so it can't get far
            self.post("chat/undo", chat=chat, do="undo")
            self.assertEqual(self.undo_in(chat, "undoing")["can"], [])
            self.assertIn("putting files back", self.post("chat/send", 400, text="feature: another", direct=True)["error"])
            self.close_app(signal.SIGKILL)
        real, done = undo.Carry.swap, []

        def one_file(carry, f):
            if done:
                raise Cut
            done.append(f)
            return real(carry, f)
        with mock.patch.object(undo.Carry, "swap", one_file), contextlib.suppress(Cut):
            undo.undo(run)
        self.assertEqual([r.id for r in undo.unfinished()], [run.id])
        self.open_app()
        wait_for(lambda: self.deleted() == [chat], 30, "the undo to be finished")
        self.assertEqual((tree(self.project), undo.unfinished()), (before, []))

    def test_one_that_is_still_choosing_its_route(self):
        self.scenario(codex=[{"do": "sort:feature", "seconds": 20}], claude=["ok"])
        self.open_app()
        chat = self.send("add a timer")
        self.answer(chat, "undo")
        self.assertEqual(self.undo_in(chat, "asking")["jobs"], [])
        self.post("chat/undo", chat=chat, do="undo")
        wait_for(lambda: self.deleted() == [chat], what="the chat to go")
        self.assertEqual((self.runs(), self.git_status()), ([], ""))

    def git_status(self):
        return subprocess.run(["git", "status", "--porcelain"], cwd=self.project, capture_output=True, text=True).stdout

    def test_it_goes_when_it_finishes_and_keep_it(self):
        self.scenario(claude=[{"do": "ok", "script": [["edit", "old.txt", "two\n"], ["until", "go"], PASS]}])
        self.open_app()
        chat = self.send("feature: add a timer")
        wait_for(lambda: self.runs() and self.calls("claude"), what="the worker")
        self.answer(chat, "after")
        self.assertEqual(self.get("state")["chats"][0]["leaving"]["jobs"], ["feature: add a timer"])
        self.post("chat/leaving", chat=chat, on=False)
        self.post("chat/leaving", 400, chat=chat, on=False)
        self.answer(chat, "after")
        (self.fake / "go").write_text("")
        wait_for(lambda: self.deleted() == [chat], 30, "the chat to go")
        self.assertEqual(((self.project / "old.txt").read_text(), self.get("state")["deleted"][0]["stayed"]), ("two\n", ["old.txt"]))


del CardTest, RecordTest, Pretend  # their own tests run in their own files


if __name__ == "__main__":
    unittest.main()
