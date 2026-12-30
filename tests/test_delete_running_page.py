"""Deleting a chat with a job that isn't finished, on the page: the warning, "Keep it", the list before an undo, what came of it,
putting the job's changes back again, and the choice for each chat when several are selected."""
import os
import subprocess
import sys
from unittest import mock

import test_delete_page as deleting
from helpers import ROOT
from test_delete_page import ASK, GONE, TROUBLE, click
from test_footprint import Job
from test_sidebar_page import FOCUS, ROWS, SidebarTest, key

sys.path.insert(0, str(ROOT))
from baton import runs  # noqa: E402

BODY = "document.getElementById('ask-body').textContent"
BUTTONS = f"[...{ASK}.querySelectorAll('.buttons button:not([hidden])')].map(b => [b.textContent, b.disabled])"
CARD = "((document.getElementById('undo-card') || {}).textContent || '')"
CARD_BUTTONS = "[...document.querySelectorAll('#undo-card button')].map(b => b.textContent)"


def choose(chat, how):
    return f"document.querySelector('input[name=\"way-{chat}\"][value=\"{how}\"]').click()"


class Running(SidebarTest):
    three = deleting.DeletePage.three
    menu_delete = deleting.DeletePage.menu_delete
    all_chats = deleting.DeletePage.all_chats

    def asked_job(self, chat="asks", title="Pick a name", meanwhile=None):
        """A job that changed a clean file, made one, and now waits for your answer. It has no process, so it can be stopped at once."""
        with mock.patch.dict(os.environ, {"BATON_HOME": str(self.home)}):
            job = Job(self.project.resolve())
            at = runs.now()
            job.att.update(plan="first", tool="claude", model="sonnet", effort="medium", model_id=None, started=at, ended=at, session="s", tokens={"input": 0, "output": 0, "cached": 0},
                           said_at=[], errors=[], blocked=[], not_run=[], detail="", outcome="needs_decision")
            job.edit("notes.txt", "the job's\n")
            job.edit("<i>made.txt", "the job's\n")
            if meanwhile:
                meanwhile()  # a change the job has no recorded edit of
            job.stop()
            job.run.state.update(status="needs_decision", decision="Which name?", task="name the timer")
            job.run.write_state()
        self.make_chat(chat, title, ago=30, jobs=[job.run.id])
        return job.run.id

    def setUp(self):
        super().setUp()
        (self.project / "notes.txt").write_text("before\n")
        (self.project / ".git").rmdir()
        for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(self.project), *command], check=True, capture_output=True)

    def going_job(self, chat="going", title="Warm the oven"):
        run = self.make_run("20260101-100000-cccc", "warm <b>the</b> oven", "running", ago=5)
        self.make_chat(chat, title, ago=40, jobs=[run])
        return run

    def read(self, name):
        path = self.project / name
        return path.read_text() if path.exists() else None

    def test_the_warning_links_to_the_job_and_cancel_is_the_default(self):
        run = self.going_job()
        page = self.browse("chat/going")
        self.menu_delete("menu-c-going")
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(BUTTONS), [["Cancel", False], ["Delete when it finishes", False], ["Stop, undo and delete", False]])
        self.assertEqual(page.js(f"[{FOCUS}, document.getElementById('ask-cancel').className, document.getElementById('ask-yes').className, !!{ASK}.querySelector('#ask-body b, #ask-body i')]"),
                         ["ask-cancel", "btn main", "btn", False])
        self.assertIn("warm <b>the</b> oven", page.js(BODY))
        self.enter()
        page.wait(f"!{ASK}.open")
        self.menu_delete("menu-c-going")
        page.wait(f"{ASK}.open")
        page.js(f"{ASK}.querySelector('#ask-body button.link').click()")
        page.wait(f"!{ASK}.open && location.hash === '#job/{run}'")
        self.assertEqual(self.get("state")["deleted"], [])

    def test_delete_when_it_finishes_and_keep_it(self):
        self.going_job()
        page = self.browse("chat/going")
        self.menu_delete("menu-c-going")
        page.wait(f"{ASK}.open")
        page.js(click("ask-after"))
        page.wait(f"!{ASK}.open && !!document.getElementById('leaving')")
        self.assertIn("This chat is deleted when", page.js("document.getElementById('leaving').textContent"))
        self.assertEqual(page.js(f"[{GONE}.hidden, {TROUBLE}]"), [True, False])
        page.js(key("keep-it") + ".click()")
        page.wait("!document.getElementById('leaving')")
        self.assertIsNone(self.get("chat?id=going")["leaving"])

    def test_a_waiting_job_greys_out_waiting_then_shows_the_list_the_result_and_the_way_back(self):
        self.asked_job()
        page = self.browse("chat/asks")
        self.menu_delete("menu-c-asks")
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(BUTTONS), [["Cancel", False], ["Delete when it finishes", True], ["Stop, undo and delete", False]])
        self.assertIn("It waits for your answer, so it can't finish by itself.", page.js(BODY))
        page.js(click("ask-yes"))
        page.wait("!!document.querySelector('#undo-card button')")
        said = self.settled(CARD)
        for words in ("Nothing has been put back yet", "Would be put back (2 files)", "notes.txt", "<i>made.txt"):
            self.assertIn(words, said)
        self.assertEqual(page.js(f"[{CARD_BUTTONS}, !!document.querySelector('#undo-card i'), {TROUBLE}]"), [["Undo and delete", "Keep the changes"], False, False])
        self.assertEqual(self.read("notes.txt"), "the job's\n")
        page.js(key("undo-undo") + ".click()")
        page.wait(f"!{GONE}.hidden && !{key('c-asks')}")
        self.assertIn("Put back 2 files.", page.js(f"{GONE}.textContent"))
        self.assertIn("not the files that were put back", page.js(f"{GONE}.textContent"))
        self.assertEqual((self.read("notes.txt"), self.read("<i>made.txt")), ("before\n", None))
        page.js(click("gone-undo"))
        page.wait(f"!!document.querySelector('#undo-card') && !!{key('undo-redo')}")
        self.assertEqual(page.js(CARD_BUTTONS), ["Delete chat", "Put the job's changes back"])
        self.assertIn("Put back 2 files", page.js(CARD))
        page.js(key("undo-redo") + ".click()")
        page.wait(f"{CARD}.includes(\"the job's changes are back\")")
        self.assertEqual((self.read("notes.txt"), self.read("<i>made.txt")), ("the job's\n", "the job's\n"))
        page.js(key("undo-delete") + ".click()")
        page.wait(f"!{GONE}.hidden && !{key('c-asks')}")
        self.assertEqual(([c["id"] for c in self.get("state")["deleted"]], self.read("notes.txt"), page.js(TROUBLE)), (["asks"], "the job's\n", False))

    def test_keep_the_changes(self):
        self.asked_job()
        page = self.browse("chat/asks")
        self.menu_delete("menu-c-asks")
        page.wait(f"{ASK}.open")
        page.js(click("ask-yes"))
        page.wait(f"!!{key('undo-keep')}")
        page.js(key("undo-keep") + ".click()")
        page.wait("!document.getElementById('undo-card') && document.getElementById('messages').textContent.includes('You kept the changes')")
        self.assertEqual(self.read("notes.txt"), "the job's\n")

    def test_several_leaves_open_jobs_out_unless_you_choose(self):
        self.going_job()
        self.asked_job()
        self.three()
        page = self.all_chats()
        page.js(click("all-select"))
        for name in ("first", "going", "asks"):
            page.js(key("a-" + name) + ".click()")
        page.js(click("all-delete"))
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(BUTTONS), [["Cancel", False], ["Delete 1 chat", False]])
        self.assertEqual(page.js("[...document.querySelectorAll('#ask-list input:checked')].map(i => i.value)"), ["", ""])
        self.assertEqual(page.js("[...document.querySelectorAll('#ask-list input:disabled')].map(i => i.name + ' ' + i.value)"), ["way-asks after"])
        page.js(choose("going", "after"))
        self.assertEqual(page.js(BUTTONS)[1], ["Delete 2 chats", False])
        page.js(click("ask-yes"))
        page.wait(f"!{ASK}.open && {ROWS}.length === 4")
        said = page.js(f"{GONE}.textContent")
        self.assertIn("Deleted.", said)
        self.assertIn("1 chat is deleted when its job finishes.", said)
        self.assertEqual([c["id"] for c in self.get("state")["deleted"]], ["first"])
        self.assertIsNotNone(self.get("chat?id=going")["leaving"])
        self.assertIsNone(self.get("chat?id=asks")["undo"])

    def test_all_left_out_can_delete_nothing_and_escape_still_closes(self):
        self.going_job()
        self.asked_job()
        page = self.all_chats()
        page.js(click("all-select"))
        for name in ("going", "asks"):
            page.js(key("a-" + name) + ".click()")
        page.js(click("all-delete"))
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(BUTTONS)[1], ["Delete 0 chats", True])
        self.escape()
        page.wait(f"!{ASK}.open")

    def test_the_warning_and_the_list_fit_a_narrow_window(self):
        self.asked_job(title="A title that goes on and on " * 3)
        page = self.browse("chat/asks")
        inside = "[...document.querySelectorAll('{}')].every(e => {{ const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }})"
        self.menu_delete("menu-c-asks")
        page.wait(f"{ASK}.open")
        self.size(375)
        self.assertTrue(page.js(inside.format("#ask-delete, #ask-delete button")))
        page.js(click("ask-yes"))
        page.wait(f"!!{key('undo-undo')}")
        self.assertTrue(page.js(inside.format("#undo-card, #undo-card button")))
