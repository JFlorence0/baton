"""Inactive chat cleanup, with a movable host clock and no running app or workers."""
import json
import os
import time
import unittest
from datetime import datetime
from unittest import mock

from browser import Browser
from helpers import PROJECT_CONFIG
from test_dashboard import CHROME
from test_deleting import DAY, Opened
from test_footprint import Job, RecordTest
from test_sidebar_page import key

from baton import app, deleting, runs


def local(day, hour=0):
    return datetime(2030, 1, day, hour).timestamp()


class Expiry(Opened, RecordTest):
    def setUp(self):
        super().setUp()
        self.put(".baton.json", json.dumps(PROJECT_CONFIG))
        self.commit()
        self.now = local(1)
        self.open()

    def tonight(self):
        return self.bin.tonight(str(self.project), self.watch.runs())

    def test_exact_cutoff_next_midnight_and_retention(self):
        self.chat("exact")
        self.now += 0.01
        self.chat("later")
        self.now = local(4) - 1
        self.bin.sweep()
        self.assertEqual((self.gone(), self.tonight()), ([], {"exact": local(4)}))
        self.now += 1
        self.bin.sweep()
        self.assertEqual((self.gone(), self.tonight()), (["exact"], {"later": local(5)}))
        self.assertEqual(self.bin.listed(str(self.project))[0]["until"], self.now + 14 * DAY)
        self.now += 14 * DAY - 1
        self.bin.sweep()
        self.assertIn("exact", self.gone())
        self.now += 1
        self.bin.sweep()
        self.assertTrue(self.saved_chat("exact")["cleared"])
        self.assertEqual(self.gone(), ["later"])

    def test_elapsed_hours_across_both_clock_changes(self):
        self.addCleanup(time.tzset)
        zone = mock.patch.dict(os.environ, TZ="America/Los_Angeles")
        zone.start()
        self.addCleanup(zone.stop)
        time.tzset()
        for start, due in [(datetime(2030, 3, 9), datetime(2030, 3, 13)),
                           (datetime(2030, 11, 2, 1), datetime(2030, 11, 5))]:
            self.assertEqual(deleting.midnight(start.timestamp() + deleting.IDLE), due.timestamp())

    def test_rollout_gives_a_full_warning_day_once(self):
        chat = self.chat("legacy", created=local(1) - 12 * DAY, updated=local(1) - 10 * DAY)
        self.chats.save(chat)
        self.now = local(1, 23)
        # First installation with this chat already on disk.
        (runs.home() / "app" / "expiry.json").unlink()
        self.open()
        self.bin.sweep()
        self.assertEqual((self.gone(), self.tonight()), ([], {}))
        self.now = local(2)
        self.open()
        self.bin.sweep()
        self.assertEqual(self.tonight(), {"legacy": local(3)})
        self.now = local(3)
        self.open()
        self.bin.sweep()
        self.assertEqual(self.gone(), ["legacy"])

    def test_restart_catches_up_all_projects_and_restore_sticks(self):
        for name, project in [("here", str(self.project)), ("there", str(self.tmp / "elsewhere"))]:
            self.chats.save(self.chat(name, project=project))
        self.now = local(3, 17)
        self.assertEqual(self.tonight(), {"here": local(4)})
        self.now = local(8, 12)
        self.open()
        with mock.patch.object(deleting.time, "sleep", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.bin.keep_clearing()
        self.assertEqual(set(self.chats.bin), {"here", "there"})
        self.assertEqual(self.bin.listed(str(self.project))[0]["at"], self.now)
        self.bin.restore(str(self.project), ["here"])
        self.open()
        self.bin.sweep()
        self.assertEqual(self.bin.deadline(self.chats.all["here"], {}), local(12))

    def test_background_wakes_at_midnight(self):
        self.chat("idle")
        self.now = local(4) - 3

        def sleep(seconds):
            if self.now == local(4):
                raise InterruptedError
            self.assertEqual(seconds, 3)
            self.now += seconds

        with mock.patch.object(deleting.time, "sleep", sleep), self.assertRaises(InterruptedError):
            self.bin.keep_clearing()
        self.assertEqual(self.gone(), ["idle"])

    def test_reading_and_polling_do_not_renew_but_messages_and_decisions_do(self):
        self.chat("read")
        sent, reply, decision = [self.chat(i) for i in ("sent", "reply", "decision")]
        m = self.chats.add(decision, "decisions", items=[{"id": "d1", "answer": None}])
        self.now = local(3, 12)
        for _ in range(2):
            self.chats.shown(str(self.project), "read")
            self.chats.listed(str(self.project), {})
            self.chats.tick()
        self.assertEqual(set(self.tonight()), {"read", "sent", "reply"})
        self.chats.send(str(self.project), "sent", "More", False)
        self.chats.add(reply, "chat", text="Answer")
        self.chats.onward.decide(decision, m["id"], {"d1": "Keep it"})
        self.assertEqual(self.tonight(), {"read": local(4)})
        self.now = local(4)
        self.bin.sweep()
        self.assertEqual(self.gone(), ["read"])
        for chat in (sent, reply, decision):
            self.assertEqual(self.bin.deadline(chat, {}), local(7))

    def test_protected_chats_are_neither_listed_nor_binned(self):
        for k in ("busy", "paused", "again", "holding", "nudges", "leaving"):
            self.chat(k, **{k: {"at": self.now}})
        self.chat("talking")
        self.chats.talking["talking"] = {}
        for state in ("asking", "undoing", "redoing", "stopping", "stuck", "done"):
            self.chat(state, undo={"state": state, "leave": True})
        for state in ("waiting", "starting", "resuming", "going", "asking", "held", "cut", "out", "failed", "stopped"):
            self.chat("step-" + state, keep=True, steps=[{"state": state, "job": None, "jobs": []}])
        for kind in ("held", "refused", "migration"):
            self.chats.add(self.chat("m-" + kind), kind)
        self.chats.add(self.chat("decide"), "decisions", items=[{"answer": None}])
        self.chats.add(self.chat("question"), "chat", text="Proceed?")
        self.chat("plan", plan={"list": None})
        self.chat("checklist", parts={"n": 1, "parts": [{"id": "p1", "name": "Fix", "jobs": [], "set": None}]})
        self.chat("missing", "missing-job")
        self.chat("starting-job", "job")["messages"][0]["starting"] = True
        self.now = local(3, 23)
        self.assertEqual(self.tonight(), {})
        self.now = local(4)
        self.bin.sweep()
        self.assertEqual(self.gone(), [])

    def done(self, name):
        job = Job(self.project)
        job.edit(name, "work\n")
        job.stop()
        job.run.state.update(status="done", updated=datetime.fromtimestamp(self.now).isoformat())
        job.run.write_state()
        self.chat(name, job.run.id)
        return job.run

    def test_job_activity_resumable_work_and_uncommitted_files(self):
        run = self.done("work")
        self.now = local(3, 12)
        self.assertEqual(self.tonight(), {})
        self.now = local(4)
        self.bin.sweep()
        self.assertEqual(self.gone(), [])
        self.assertEqual((self.project / "work").read_text(), "work\n")
        self.commit()
        for status in ("running", "stopped", "interrupted", "out_of_plans", "failed", "needs_decision"):
            run.state.update(status=status, dismissed=True)
            run.write_state()
            self.bin.sweep()
            self.assertEqual(self.gone(), [], status)
        run.state.update(status="done", updated=datetime.fromtimestamp(self.now).isoformat())
        run.write_state()
        self.bin.sweep()
        self.assertEqual(self.gone(), [])
        self.now = local(6, 12)
        self.chats.moving.add(run.id)
        self.assertEqual(self.tonight(), {})
        self.chats.moving.clear()
        self.assertEqual(self.tonight(), {"work": local(7)})
        self.now = local(7)
        self.bin.sweep()
        self.assertEqual(self.gone(), ["work"])
        self.assertTrue(runs.Run(run.dir).state["binned"])
        self.assertEqual((self.project / "work").read_text(), "work\n")

    def test_recheck_after_git_and_never_delete_from_a_cached_preview(self):
        run = self.done("work")
        self.commit()
        self.now = local(4) - 2
        self.assertEqual(self.tonight(), {"work": local(4)})
        self.put("work", "still editing\n")
        self.now += 2
        self.bin.sweep()
        self.assertEqual(self.gone(), [])
        self.commit()
        check = deleting.uncommitted

        def during_git(project):
            self.assertFalse(self.chats.lock._is_owned())
            self.chats.add(self.chats.all["work"], "you", text="Wait", direct=False)
            return check(project)

        with mock.patch.object(deleting, "uncommitted", side_effect=during_git) as inspect:
            self.bin.sweep()
            inspect.assert_called_once_with(str(self.project))
        self.assertEqual(self.gone(), [])
        self.assertFalse(runs.Run(run.dir).state.get("binned"))

    def test_a_reply_and_a_job_resuming_during_inspection_are_left_alone(self):
        run = self.done("work")
        self.commit()
        self.chat("reply")
        self.chat("idle")
        self.now = local(4)
        check = self.bin.look_into

        def changed(project, ids):
            result = check(project, ids)
            self.chats.talking["reply"] = {"stopped": False, "proc": None}
            run.state.update(status="running")
            run.write_state()
            return result

        with mock.patch.object(self.bin, "look_into", changed):
            self.bin.sweep()
        self.assertEqual(self.gone(), ["idle"])
        self.assertFalse(self.chats.talking["reply"]["stopped"])

    def test_uncertain_git_and_unfinished_tasks_keep_the_chat(self):
        run = self.done("old")
        self.commit()
        self.now = local(4)
        with mock.patch.object(deleting, "uncommitted", return_value=(None, "unknown")):
            self.bin.sweep()
        self.assertEqual(self.gone(), [])
        run.state["tasks"] = {"list": [{"is": "open", "text": "finish this"}]}
        run.write_state()
        self.bin.sweep()
        self.assertEqual(self.gone(), [])
        run.state["tasks"] = None
        run.state["attempts"][0]["tests"] = [{"command": "pytest", "failed": True, "before_edits": False}]
        run.write_state()
        self.bin.sweep()
        self.assertEqual(self.gone(), [])

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_sidebar_opens_tonights_chat_even_beyond_show_more(self):
        self.chat("old", title="Read <this>")
        self.chat("other", project="elsewhere")
        self.now = local(3, 12)
        for n in range(6):
            self.chat(str(n))
        # Serve the real page's requests from memory, over Chrome's pipe with no HTTP server.
        with mock.patch.object(app.chats, "Chats", return_value=self.chats):
            client = app.App(self.project)
        client.watch = self.watch
        client.login = lambda: None
        self.watch.plans = lambda *a, **kw: ([], {})
        state = client.state({})
        self.assertEqual([c["id"] for c in state["chats"] if c["expires"]], ["old"])
        answers = {"api/state": state, **{"api/chat?id=" + c["id"]: client.chat(c) for c in state["chats"]}}
        before = "window.answers = " + json.dumps(answers) + "; window.fetch = async p => Response.json(answers[p] || {});"
        page = self.tmp / "page.html"
        page.write_text(app.page())
        browser = Browser(CHROME, self.tmp / "chrome", page.as_uri(), before)
        self.addCleanup(browser.close)
        browser.wait(key("set-to-delete") + " !== null")
        self.assertTrue(browser.js(f"!!{key('more')} && !!{key('all-chats')} && !{key('c-old')} && !{key('expiry-old')}"))
        browser.js(key("set-to-delete") + ".click()")
        self.assertEqual(browser.js("""[...document.querySelectorAll('[data-k^="expiry-"]')].map(b => b.textContent)"""), ["Read <this>"])
        browser.js(key("expiry-old") + ".click()")
        browser.wait("location.hash === '#chat/old' && document.querySelector('#chat-head').textContent.includes('Read <this>')")
        browser.js("answers['api/state'].chats.forEach(c => c.expires = null)")
        browser.wait("document.querySelector('#list').textContent.includes('No chats are set to delete tonight.')")
        browser.js(key("all-chats") + ".click()")
        browser.wait("!document.querySelector('#all').hidden && document.querySelectorAll('#all-list .all-row').length === 7")
