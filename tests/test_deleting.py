"""Deleting chats: what each has to ask, hiding, restoring, and clearing away to numbers (baton/deleting.py)."""
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

from app_helpers import AppTest, wait_for
from helpers import PROJECT_CONFIG, ROOT
from sidebar_helpers import Made
from test_cleared import MARK, ClearedTest
from test_footprint import Job, RecordTest, git
from test_onward import Pretend, job, parts

sys.path.insert(0, str(ROOT))
from baton import changes, chats, cleared, deleting, footprint, runs, sounds, watch  # noqa: E402

DAY = 86400


class Opened:
    """The part of the app that has the chats, on made-up files and a clock the test moves. For a test with self.project and BATON_HOME set."""

    def open(self):
        """What starting the app does."""
        self.watch = watch.Watch()
        self.chats = chats.Chats(self.watch, clock=lambda: self.now)
        self.bin, self.asked = self.chats.deleting, []
        self.chats.start_reply = lambda chat, about=None: self.asked.append(chat["id"])

    def chat(self, chat_id, *jobs, **more):
        """A chat that asked for these runs."""
        chat = dict({"id": chat_id, "project": str(self.project), "title": f"Chat {chat_id}", "created": self.now, "updated": self.now, "count": 0, "messages": [], "sessions": {},
                     "reported": {}, "busy": None, "first_back": 0, "keep": False}, **more)
        self.chats.all[chat_id] = chat
        for run_id in jobs:
            self.chats.add(chat, "job", job=run_id, task=f"do {run_id}", touches=[], flags=[], starting=False)
        return chat

    def delete(self, *asked):
        """asked: ids, or (id, the mark of the finding you say yes to)."""
        return self.bin.delete(str(self.project), [{"id": a, "how": None} if isinstance(a, str) else {"id": a[0], "how": "now", "seen": a[1]} for a in asked])

    def finding(self, chat_id):
        return next(f for f in self.delete(chat_id)["ask"] if f["id"] == chat_id)

    def gone(self):
        return [c["id"] for c in self.bin.listed(str(self.project))]

    def refused(self, call, *args):
        with self.assertRaises(chats.No) as no:
            call(*args)
        return str(no.exception)

    def saved_chat(self, chat_id):
        return json.loads((runs.home() / "chats" / f"{chat_id}.json").read_text())


class Asking(Opened, RecordTest):
    def setUp(self):
        super().setUp()
        self.put(".baton.json", json.dumps(PROJECT_CONFIG))
        self.commit()
        self.now = time.time()
        self.open()

    def test_a_clear_chat_goes_at_once(self):
        done = Job(self.project)
        done.edit("old.txt", "two\n")
        done.stop()
        self.commit()
        self.put("mine.txt", "you wrote this later\n")
        self.chat("talk")
        self.chat("work", done.run.id)
        got = self.delete("talk", "work")["deleted"]
        self.assertEqual([(d["id"], d["title"], d["until"] - d["at"], d["stayed"]) for d in got], [("talk", "Chat talk", 14 * DAY, []), ("work", "Chat work", 14 * DAY, [])])
        self.assertEqual((self.chats.listed(str(self.project), {}), sorted(self.gone())), ([], ["talk", "work"]))
        self.assertTrue(runs.Run(done.run.dir).state["binned"])

    def test_what_a_job_left_uncommitted_is_asked_about(self):
        done = Job(self.project)
        done.edit("old.txt", "two\n")
        done.edit("sub/new.txt", "new\n")
        done.stop()
        self.chat("c", done.run.id)
        f = self.finding("c")
        self.assertEqual((f["clear"], f["count"], f["unknown"]), (False, 2, []))
        self.assertEqual([(x["path"], x["how"], x["why"], x["job"]) for x in f["files"]], [("old.txt", "changed", None, done.run.id), ("sub/new.txt", "new", None, done.run.id)])
        self.assertEqual(self.gone(), [])
        self.assertIn("ask", self.bin.delete(str(self.project), [{"id": "c", "how": "now"}]))  # you have to have seen it
        got = self.delete(("c", f["seen"]))["deleted"][0]
        self.assertEqual((got["stayed"], got["stayed_count"]), (["old.txt", "sub/new.txt"], 2))
        self.assertEqual((self.project / "old.txt").read_text(), "two\n")  # nothing in the project is touched

    def test_what_nobody_reported_is_not_sure_and_another_jobs_part_is_left_out(self):
        one, other = Job(self.project), Job(self.project)
        one.edit("old.txt", "one was here\n")
        other.edit("gone.txt", "the other was here\n")
        self.put("stray.txt", "a script\n")
        one.stop()
        other.stop()
        self.chat("c", one.run.id)
        self.assertEqual([(x["path"], x["why"]) for x in self.finding("c")["files"]], [("old.txt", None), ("stray.txt", footprint.UNSURE)])

    def test_a_stale_answer_is_asked_again(self):
        done = Job(self.project)
        done.edit("old.txt", "two\n")
        done.edit("gone.txt", "b\n")
        done.stop()
        self.chat("c", done.run.id)
        seen = self.finding("c")["seen"]
        self.assertEqual(self.finding("c")["seen"], seen)
        git(self.project, "commit", "-qm", "x", "old.txt")
        f = self.delete(("c", seen))["ask"][0]
        self.assertEqual([x["path"] for x in f["files"]], ["gone.txt"])
        self.assertIn("deleted", self.delete(("c", f["seen"])))

    def test_an_older_job_is_not_sure_unless_nothing_is_uncommitted(self):
        old = Job(self.project)
        old.edit("old.txt", "two\n")
        old.stop()
        (old.run.dir / "start" / "project.json.gz").unlink()
        self.chat("c", old.run.id)
        f = self.finding("c")
        self.assertEqual(([u["why"] for u in f["unknown"]], [(x["path"], x["why"]) for x in f["files"]]), ([footprint.OLD], [("old.txt", footprint.OLD)]))
        self.commit()
        self.assertIn("deleted", self.delete("c"))

    def test_a_job_whose_folder_is_gone_is_not_sure_either(self):
        self.chat("c", "20250101-000000-abcd")
        self.put("old.txt", "two\n")
        self.assertEqual([u["why"] for u in self.finding("c")["unknown"]], ["its folder is gone"])
        self.commit()
        self.assertIn("deleted", self.delete("c"))

    def test_when_git_has_no_answer(self):
        done = Job(self.project)
        done.stop()
        self.chat("c", done.run.id)
        with mock.patch.object(deleting.reader.Git, "status", side_effect=deleting.reader.No("no")):
            self.assertIn("git couldn't say", self.finding("c")["unknown"][0]["why"])
        with mock.patch.object(deleting.reader.Git, "of", return_value=None):
            self.assertEqual(self.finding("c")["unknown"][0]["why"], changes.NO_GIT)
        with mock.patch.object(deleting.reader.Git, "status", return_value=({}, [], True)):  # too many to list, but this job surely did nothing
            self.assertIn("deleted", self.delete("c"))

    def test_a_repository_inside_the_project(self):
        inner = self.project / "inner"
        inner.mkdir()
        git(inner, "init", "-q")
        self.put("inner/a.txt", "a\n")
        git(inner, "add", "-A")
        git(inner, "commit", "-qm", "x")
        git(self.project, "add", "inner")  # as a submodule, whose own changes the outer list leaves out
        git(self.project, "commit", "-qm", "x")
        done = Job(self.project)
        done.edit("inner/a.txt", "b\n")
        done.stop()
        self.chat("c", done.run.id)
        self.assertEqual([(x["path"], x["why"]) for x in self.finding("c")["files"]], [("inner", deleting.NESTED)])
        git(inner, "checkout", "a.txt")
        self.assertIn("deleted", self.delete("c"))

    def test_ignored_files_do_not_stop_it_but_are_said(self):
        self.put("ignored/a.txt", "a")
        done = Job(self.project)
        self.put("ignored/b.txt", "b")
        done.stop()
        self.chat("c", done.run.id)
        self.assertEqual(self.delete("c")["deleted"][0]["ignored"], ["ignored"])

    def test_a_job_that_only_planned_asks_nothing(self):
        plan = Job(self.project, plan_only=True)
        self.put("old.txt", "you did this\n")
        plan.stop()
        self.chat("c", plan.run.id)
        self.assertIn("deleted", self.delete("c"))

    def test_several_go_together_or_not_at_all(self):
        done = Job(self.project)
        done.edit("old.txt", "two\n")
        done.stop()
        self.chat("a")
        self.chat("b", done.run.id)
        ask = self.delete("a", "b")["ask"]
        self.assertEqual([(f["id"], f["clear"]) for f in ask], [("a", True), ("b", False)])
        self.assertEqual(self.gone(), [])
        self.assertIn("isn't in this project", self.refused(self.delete, "a", "nobody"))
        self.assertEqual(self.gone(), [])
        self.assertEqual(len(self.delete("a", ("b", ask[1]["seen"]))["deleted"]), 2)

    def test_open_jobs_are_asked_about(self):
        def says(chat_id):
            f = self.finding(chat_id)
            return [(o["name"], o["why"], o["started"]) for o in f["open"]], f["ways"], (f["after_why"] or "")[:20]
        going = Job(self.project)
        task = f"do {going.run.id}"
        self.chat("runs", going.run.id)
        self.assertEqual(says("runs"), ([(task, "running", True)], ["after", "undo"], ""))
        self.assertIn("(running)", self.refused(self.delete, ("runs", self.finding("runs")["seen"])))  # now isn't one of the ways
        going.run.state.update(status="needs_decision")
        going.run.write_state()
        self.assertEqual(says("runs"), ([(task, "waiting for your answer", True)], ["undo"], "It waits for your an"))
        going.run.state.update(status="running", pid=None)
        going.run.write_state()
        self.assertEqual(says("runs"), ([(task, "cut off", True)], ["undo"], "It was cut off, and "))
        step = {"id": "s1", "name": "part one", "task": "t", "flags": [], "part": None, "job": None, "jobs": [], "after": [], "why": "", "state": "waiting", "repairs": 0}
        self.chat("waits", keep=True, steps=[step])
        self.assertEqual(says("waits"), ([("part one", "lined up", False)], ["now"], ""))  # there's nothing to finish or undo
        self.chat("starts")
        self.chats.add(self.chats.all["starts"], "job", job="x", task="t", touches=[], flags=[], starting=True)
        self.assertEqual(says("starts"), ([("t", "starting", True)], ["after", "undo"], ""))
        self.assertEqual(self.gone(), [])
        going.run.state["dismissed"] = runs.now()  # dismissed is finished
        going.run.write_state()
        self.assertIn("deleted", self.delete("runs"))

    def test_a_job_that_begins_while_git_is_read(self):
        chat, real = self.chat("c", "20250101-000000-abcd"), deleting.uncommitted

        def slow(project):
            self.chats.add(chat, "job", job="new", task="new", touches=[], flags=[], starting=True)
            return real(project)
        with mock.patch.object(deleting, "uncommitted", side_effect=slow):
            self.assertIn("starting", [o["why"] for o in self.finding("c")["open"]])
        self.assertEqual(self.gone(), [])

    def test_git_is_read_without_the_lock(self):
        self.chat("c", "20250101-000000-abcd")
        free = []

        def look(project):
            def other():
                got = self.chats.lock.acquire(timeout=1)
                free.append(got)
                if got:
                    self.chats.lock.release()
            one = threading.Thread(target=other)
            one.start()
            one.join()
            return set(), None
        with mock.patch.object(deleting, "uncommitted", side_effect=look):
            self.delete("c")
        self.assertEqual(free, [True])

    def test_nonsense_is_refused(self):
        self.chat("c")
        for bad in (None, [], "c", ["c"], [{"id": 1}], [{"id": "c"}, {"id": "c"}], [{"id": "c", "how": "later"}], [{"id": "c", "how": "now", "seen": 3}]):
            self.refused(self.bin.delete, str(self.project), bad)
        for call in (self.bin.restore, self.bin.forget):
            for bad in (None, [], ["c"], [{"id": "c"}], ["../c"]):
                self.refused(call, str(self.project), bad)
        self.refused(self.bin.delete, "/elsewhere", [{"id": "c"}])

    def test_an_answer_in_progress_is_stopped_and_starts_nothing(self):
        chat, proc = self.chat("c", busy=self.now), mock.Mock(pid=2 ** 30, returncode=None)
        talk = self.chats.talking["c"] = {"proc": proc, "stopped": False, "reading": []}
        with mock.patch.object(chats, "end") as end:
            self.delete("c")
        self.assertTrue(talk["stopped"])
        end.assert_called_once_with(proc)
        with mock.patch.object(self.chats, "launch") as launch:
            self.assertIsNone(self.chats.said(chat, '```baton-job\n{"task": "x"}\n```', "m", "s"))
        launch.assert_not_called()
        self.chats.add(chat, "note", text="You stopped the answer.")  # what its thread still saves leaves it deleted
        self.assertTrue(self.saved_chat("c")["deleted"])
        with mock.patch.object(deleting, "ENDING", 0):
            self.assertIn("tries again", self.refused(self.bin.forget, str(self.project), ["c"]))
        self.chats.talking.clear()
        self.bin.sweep()
        self.chats.save(chat)  # a late save can't bring its text back
        self.assertEqual(self.saved_chat("c")["messages"], [])

    def test_an_unfinished_job_keeps_knowing_what_a_cleared_one_did(self):
        waits, done = Job(self.project), Job(self.project)
        done.edit("gone.txt", "b\n")
        done.stop()
        waits.edit("old.txt", "two\n")
        waits.stop()
        for a in (done.run.state["attempts"]):  # what a real attempt has, and clearing counts
            a.update(tokens={"input": 0, "cached": 0, "output": 0})
        done.run.write_state()
        before = footprint.compare(runs.Run(waits.run.dir))
        self.assertEqual([f["path"] for f in before["others"]], ["gone.txt"])
        self.chat("c", done.run.id)
        self.delete(("c", self.finding("c")["seen"]))
        self.bin.forget(str(self.project), ["c"])
        self.assertTrue(runs.Run(done.run.dir).state["cleared"])
        self.assertEqual(footprint.compare(runs.Run(waits.run.dir)), before)
        counter = changes.Counter(runs.Run(waits.run.dir))
        counter.ready()
        self.assertEqual(counter.others(), {"gone.txt"})


class Restoring(Pretend):
    """A chat that keeps going, with pretend jobs. The project isn't in git, so a delete has to be answered."""

    def deleted(self):
        project, bin_ = self.chat["project"], self.chats.deleting
        ask = bin_.delete(project, [{"id": "c1"}])["ask"][0]
        self.assertEqual({u["why"] for u in ask["unknown"]}, {changes.NO_GIT})
        self.assertIn("deleted", bin_.delete(project, [{"id": "c1", "how": "now", "seen": ask["seen"]}]))

    def test_nothing_starts_until_you_say_so(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.fails("a")
        self.assertEqual(self.states(), {"a": "failed", "b": "left"})
        self.chat["again"] = {"wait": None, "at": 0, "tries": 1}
        sent, asked = len(self.sent), len(self.questions)
        self.deleted()
        self.chats.tick()
        self.open()  # also after a restart
        self.assertEqual((self.chats.all, list(self.chats.bin)), ({}, ["c1"]))
        self.tick()
        self.chats.deleting.restore(str(self.project.resolve()), ["c1"])
        self.chat = self.chats.all["c1"]
        self.assertNotIn("deleted", self.chat)
        self.chats.part(self.chat["project"], "c1", self.step("a")["part"], "tick")  # which lets b start
        for _ in range(3):
            self.tick(100)
        self.assertEqual((len(self.sent), len(self.questions), self.chat["paused"]["why"], self.why("b")), (sent, asked, "you", "paused"))
        self.restart()
        self.assertEqual((len(self.sent), len(self.questions)), (sent, asked))
        self.onward.carry_on(self.chat)
        self.tick()
        self.assertEqual((len(self.sent), len(self.questions)), (sent + 1, asked + 1))

    def test_a_finished_chat_comes_back_as_it_was(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        self.ends("a")
        self.ends("b")
        before, run = json.dumps(self.chat), self.job_of("a")
        self.deleted()
        self.assertTrue(runs.Run(self.home / "runs" / run).state["binned"])
        self.chats.deleting.restore(self.chat["project"], ["c1"])
        self.assertEqual(json.dumps(self.chats.all["c1"]), before)
        self.assertNotIn("binned", runs.Run(self.home / "runs" / run).state)
        self.assertIn(run, [r.id for r in self.chats.runs()])

    def test_the_chat_decides_when_a_run_was_not_marked_yet(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        self.ends("a")
        self.ends("b")
        run = self.home / "runs" / self.job_of("a")
        quiet = mock.patch.object(deleting.traceback, "print_exc")
        quiet.start()
        self.addCleanup(quiet.stop)
        with mock.patch.object(runs.Run, "write_state", side_effect=OSError("crash")):
            self.deleted()
        self.assertNotIn("binned", runs.Run(run).state)
        self.assertEqual(self.chats.runs(), [])
        self.open()
        self.chats.deleting.sweep()
        self.assertTrue(runs.Run(run).state["binned"])
        with mock.patch.object(runs.Run, "write_state", side_effect=OSError("crash")):
            self.chats.deleting.restore(self.chat["project"], ["c1"])
        self.assertEqual(len(self.chats.runs()), 2)
        self.open()
        self.chats.deleting.sweep()
        self.assertNotIn("binned", runs.Run(run).state)

    def test_sounds_and_news_leave_it_out(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        self.ends("a")
        self.ends("b")
        played = []
        bell = sounds.Bell(self.watch, self.chats, lambda: sounds.DEFAULTS, play=lambda *a: played.append(a), clock=lambda: self.now)
        bell.replied(self.chat, "finished")
        self.now += 5
        bell.tick()
        self.assertEqual((len(played), len(bell.told())), (1, 1))
        bell.replied(self.chat, "finished")  # about to be told
        run = self.job_of("a")
        self.deleted()
        path = self.home / "runs" / run / "state.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), status="error", updated="2030-01-01T00:00:00")))
        for _ in range(4):
            self.now += 5
            bell.tick()
        self.assertEqual((len(played), bell.told()), (1, []))


class Clearing(Opened, ClearedTest):
    """On runs and chats with a marker word in every text field. The project isn't in git here either."""

    def setUp(self):
        super().setUp()
        self.open()

    def one(self, chat_id, *run_ids, **more):
        """A chat with its runs, as saved files."""
        for r in run_ids:
            self.make_run(r)
        messages = [{"id": f"m{n}", "n": n, "kind": "job", "at": self.now, "job": r, "task": self.word("task"), "touches": [], "flags": [], "starting": False} for n, r in enumerate(run_ids, 1)]
        self.make_chat(chat_id, **{"messages": messages, "steps": [], "parts": None, "plan": None, "deleted": None, "keep": False, **more})

    def away(self, *ids):
        """Deleted, whatever the runs left."""
        found = self.bin.delete(str(self.project), [{"id": i} for i in ids]).get("ask") or []
        if found:
            self.assertIn("deleted", self.delete(*((f["id"], f["seen"]) for f in found)))

    def test_fourteen_days_and_the_same_totals_throughout(self):
        self.one("c1", "r1", "r2")
        self.one("c2", "another")
        self.limits()
        self.open()
        before = self.views()
        self.away("c1")
        self.assertEqual(self.views(), before)
        self.now += 14 * DAY - 60
        self.bin.sweep()
        self.assertEqual(self.gone(), ["c1"])
        self.now += 120
        self.bin.sweep()
        self.now -= 14 * DAY + 60  # the totals are of the last week
        self.assertEqual((self.gone(), self.views()), ([], before))
        self.assertEqual([p for p in self.leftovers() if "r1" in p or "r2" in p or "c1" in p], [])
        self.assertTrue(any("another" in p for p in self.leftovers()))  # the other chat keeps everything
        self.assertIn("isn't in Recently deleted", self.refused(self.bin.restore, str(self.project), ["c1"]))
        self.open()
        self.assertEqual((list(self.chats.all), list(self.chats.bin), [r.id for r in self.chats.runs()]), (["c2"], [], ["another"]))

    def test_for_good_takes_pictures_uploads_and_job_logs_along(self):
        self.one("c1", "r1", spent=["left-behind"])
        (self.home / "jobs" / "left-behind.log").write_text(self.word("task"))
        self.limits()
        self.open()
        png = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR\0\0\0\1\0\0\0\1\x08\0\0\0\0" + b"\0" * 4 + b"\0\0\0\0IDAT" + b"\0" * 4 + b"\0\0\0\0IEND" + b"\0" * 4
        mine, runs_, other = (self.chats.waiting.add(png, where) for where in (("chat", str(self.project), "c1"), ("job", str(self.project), "r1"), ("chat", str(self.project), "")))
        self.away("c1")
        self.assertTrue((self.home / "chats" / "c1").exists())
        self.assertEqual(self.bin.forget(str(self.project), ["c1"]), {"forgotten": ["c1"]})
        self.assertEqual(self.leftovers(), [])
        self.assertEqual((list(self.chats.waiting.all), list((self.home / "jobs").iterdir()), (self.home / "app" / "clearing.json").exists()), ([other], [], False))
        self.assertNotIn(mine, self.chats.waiting.all)
        self.assertNotIn(runs_, self.chats.waiting.all)

    def test_a_crash_while_clearing_is_finished_later(self):
        class Crash(BaseException):
            pass
        for n, what in enumerate(("clear_run", "clear_chat", "_forget_elsewhere", "_remove")):
            with self.subTest(what):
                chat, run = f"k{n}", f"q{n}"
                self.one(chat, run, f"{run}b")
                self.open()
                self.away(chat)
                before = self.views()
                with mock.patch.object(cleared, what, side_effect=Crash):
                    with self.assertRaises(Crash):
                        self.bin.forget(str(self.project), [chat])
                self.open()
                self.assertEqual(self.gone(), [])
                self.refused(self.bin.restore, str(self.project), [chat])
                self.bin.sweep()
                self.assertEqual((self.leftovers(), self.views()), ([], before))
                self.assertFalse((self.home / "app" / "clearing.json").exists())

    def test_a_shared_plan_stays_until_the_newer_chat_is_cleared(self):
        self.one("old", "r1", plan={"run": "r1", "list": 1})
        self.one("new", "r2", plan={"run": "r1", "list": None})
        self.open()
        self.away("old")
        self.bin.forget(str(self.project), ["old"])
        self.assertEqual(sorted(p.name for p in (self.home / "runs" / "r1").iterdir()), ["plan.md", "state.json"])
        self.away("new")
        self.bin.sweep()
        self.assertTrue((self.home / "runs" / "r1" / "plan.md").exists())  # it can still be restored
        self.bin.forget(str(self.project), ["new"])
        self.assertEqual(self.leftovers(), [])

    def test_a_plan_that_both_deleted_chats_used_goes_with_them(self):
        self.one("old", "r1", plan={"run": "r1", "list": 1})
        flags = ["--plan", str(self.home / "runs" / "r1" / "plan.md"), "--part"]
        self.one("new", messages=[{"id": "m1", "n": 1, "kind": "held", "at": 1, "task": "t", "touches": [], "flags": flags, "text": "x"}])
        self.open()
        self.away("old", "new")
        self.bin.forget(str(self.project), ["old", "new"])
        self.assertEqual(self.leftovers(), [])

    def test_a_job_picked_up_in_the_terminal_holds_it_back(self):
        self.one("c1", "r1")
        self.open()
        self.away("c1")
        path = self.home / "runs" / "r1" / "state.json"
        ended = json.loads(path.read_text())
        path.write_text(json.dumps(dict(ended, status="running", pid=os.getpid(), pid_started=runs.started_at(os.getpid()))))
        self.assertIn("tries again", self.refused(self.bin.forget, str(self.project), ["c1"]))
        self.assertTrue((path.parent / "events.jsonl").exists())
        path.write_text(json.dumps(ended))
        self.bin.sweep()
        self.assertEqual(self.leftovers(), [])

    def test_a_damaged_note_of_when_never_makes_it_go_sooner(self):
        self.one("c1", deleted={"at": "yesterday"})
        self.one("c2", deleted=True)
        self.open()
        self.bin.sweep()
        self.assertEqual(sorted(self.gone()), ["c1", "c2"])
        self.bin.restore(str(self.project), ["c1", "c2"])
        self.assertEqual(sorted(self.chats.all), ["c1", "c2"])


class InTheApp(Made, AppTest):
    """The same through the real server."""

    def setUp(self):
        super().setUp()
        (self.project / ".git").rmdir()
        git(self.project, "init", "-q")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "x")

    def places(self):
        """Where a job or a chat with “bread” in it shows up."""
        s = self.get("state")
        out = {"chats": [c["id"] for c in s["chats"]], "other": [j["id"] for j in s["other"]], "done": [j["id"] for j in self.get("done?n=50")["jobs"]],
               "needs": s["projects"][0]["needs"], "search": [c["id"] for c in self.get("search?q=bread")["chats"]], "status": "bread" in self.baton("status")[1]}
        return out

    def test_a_deleted_chat_and_its_jobs_show_nowhere_until_it_is_restored(self):
        self.make_run("20260101-100000-aaaa", "bake bread", "error")
        self.make_run("20260101-100000-bbbb", "stir")
        self.make_chat("c1", "About bread", says=[("you", "bread please")], jobs=["20260101-100000-aaaa"])
        self.make_chat("c2", "Soup", ago=7200, jobs=["20260101-100000-bbbb"])
        self.open_app()
        before = self.places()
        self.assertEqual(before, {"chats": ["c1", "c2"], "other": [], "done": [], "needs": 1, "search": ["c1"], "status": True})
        got = self.post("chats/delete", chats=[{"id": "c1", "how": None}])["deleted"][0]
        self.assertEqual((got["id"], got["title"]), ("c1", "About bread"))
        self.assertEqual(self.places(), {"chats": ["c2"], "other": [], "done": [], "needs": 0, "search": [], "status": False})
        d = self.get("state")["deleted"]
        self.assertEqual([(x["id"], x["title"], x["until"] - x["at"], x["stayed"]) for x in d], [("c1", "About bread", 14 * DAY, [])])
        self.assertIn("was deleted", self.get("chat?id=c1", 400)["error"])
        self.assertIn("isn't in this project", self.get("job?id=20260101-100000-aaaa", 400)["error"])
        self.assertIn("isn't in this project", self.post("job/retry", 400, job="20260101-100000-aaaa")["error"])
        self.assertIn("was deleted", self.post("chat/send", 400, chat="c1", text="hello")["error"])
        self.assertIn("nothing unfinished", self.baton("continue")[1])
        self.close_app()
        self.open_app()
        self.assertEqual(self.places()["chats"], ["c2"])
        self.assertEqual(self.post("chats/restore", chats=["c1"]), {"restored": ["c1"]})
        self.assertEqual((self.places(), self.get("state")["deleted"]), (before, []))
        self.assertEqual(self.get("chat?id=c1")["messages"][0]["text"], "bread please")

    def test_what_is_due_goes_when_the_app_starts_and_the_rest_when_you_say_so(self):
        self.make_run("20260101-100000-aaaa", MARK)
        self.make_run("20260101-100000-bbbb", MARK)
        self.make_chat("c1", MARK, jobs=["20260101-100000-aaaa"], deleted={"at": time.time() - 14 * DAY - 5})
        self.make_chat("c2", MARK, jobs=["20260101-100000-bbbb"], deleted={"at": time.time() - 13 * DAY})
        self.open_app()

        def text():
            return sorted(p.name for p in self.home.rglob("*") if p.is_file() and p.suffix != ".tmp" and MARK.encode() in p.read_bytes() and p.parent.name != "20260101-100000-bbbb")
        wait_for(lambda: text() == ["c2.json"], what="the first one to be cleared")
        self.assertEqual([x["id"] for x in self.get("state")["deleted"]], ["c2"])
        self.assertIn("isn't in Recently deleted", self.post("chats/restore", 400, chats=["c1"])["error"])
        self.assertIn("another tab", self.post("chats/forget", 400, project="/elsewhere", chats=["c2"])["error"])
        self.post("chats/forget", chats=["c2"])
        self.assertEqual((text(), self.get("state")["deleted"]), ([], []))
        self.assertNotIn(MARK, (self.home / "runs" / "20260101-100000-bbbb" / "state.json").read_text())
        self.assertIn("feature", self.baton("stats")[1])

    def test_what_is_uncommitted_is_asked_about(self):
        self.make_run("20260101-100000-aaaa", "bread")  # from before baton kept a record of the project
        self.make_chat("c1", "Bread", jobs=["20260101-100000-aaaa"])
        (self.project / "new.txt").write_text("x")
        self.open_app()
        ask = self.post("chats/delete", chats=[{"id": "c1"}])["ask"][0]
        self.assertEqual((ask["clear"], ask["unknown"][0]["why"]), (False, footprint.OLD))
        self.assertEqual(self.places()["chats"], ["c1"])
        self.assertIn("deleted", self.post("chats/delete", chats=[{"id": "c1", "how": "now", "seen": ask["seen"]}]))


if __name__ == "__main__":
    unittest.main()
