"""Deleting chats on the page: the menu, the way back, the warning, several at once and Recently deleted."""
import json
import subprocess
import time

import test_sidebar_page as sidebar
from test_sidebar_page import FOCUS, ROWS, SidebarTest, key

DAY = 86400
GONE = "document.getElementById('gone')"
ASK = "document.getElementById('ask-delete')"
ROW_TITLES = "[...document.querySelectorAll('#binned-list .binned-row > div > div:first-child')].map(e => e.textContent)"
TROUBLE = "document.getElementById('trouble').classList.contains('on')"


def click(what):
    return f"document.getElementById('{what}').click()"


class DeletePage(SidebarTest):
    def setUp(self):
        super().setUp()
        for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"]):
            if command[0] == "init":
                (self.project / ".git").rmdir()
            subprocess.run(["git", "-C", str(self.project), *command], check=True, capture_output=True)

    def three(self):
        for n, name in enumerate(("first", "second", "third")):
            self.make_chat(name, f"The <b>{name}</b> chat", ago=60 * (n + 1), says=[("you", f"About {name}")])

    def left_something(self, chat="left", title="Left a file"):
        """A chat whose job edited a file that isn't committed. The job is from before baton noted the project, so it isn't sure."""
        run = self.make_run("20260101-100000-aaaa", "bake bread")
        path = self.home / "runs" / run / "state.json"
        state = json.loads(path.read_text())
        state["attempts"][0]["files"] = ["<i>new.txt"]
        path.write_text(json.dumps(state))
        (self.project / "<i>new.txt").write_text("x")
        self.make_chat(chat, title, ago=30, jobs=[run])

    def menu_delete(self, button):
        self.page.wait(f"!!{key(button)}")
        self.page.js(key(button) + ".click()")
        self.page.js(click("chat-delete"))

    def all_chats(self):
        page = self.browse("chats")
        page.wait(sidebar.EveryChat.READY)
        return page

    def test_delete_the_open_chat_moves_on_and_undo_brings_it_back(self):
        self.three()
        page = self.browse("chat/second")
        self.menu_delete("menu-c-second")
        page.wait(f"location.hash === '#chat/third' && !{GONE}.hidden && !{key('c-second')}")
        page.wait(f"{FOCUS} === 'gone-undo'")
        self.assertEqual(page.js(f"[document.getElementById('gone-says').textContent, {ASK}.open]"), ["Deleted.", False])
        time.sleep(sidebar.REFRESHES)
        self.assertEqual(page.js(f"[{TROUBLE}, location.hash]"), [False, "#chat/third"])
        page.js(click("gone-undo"))
        page.wait(f"location.hash === '#chat/second' && !!{key('c-second')} && {GONE}.hidden")
        self.assertEqual(page.js(TROUBLE), False)

    def test_the_way_back_goes_after_ten_seconds(self):
        self.three()
        page = self.browse("chat/first")
        self.menu_delete("menu-c-third")
        page.wait(f"!{GONE}.hidden")
        time.sleep(8)
        self.assertEqual(page.js(f"[{GONE}.hidden, location.hash]"), [False, "#chat/first"])
        page.wait(f"{GONE}.hidden", seconds=5)

    def test_deleted_in_another_window_is_no_error(self):
        self.three()
        page = self.browse("chat/first")
        page.wait(f"!!{key('c-first')}")
        self.post("chats/delete", chats=[{"id": "first"}])
        page.wait("location.hash === '#chat/second'")
        time.sleep(sidebar.REFRESHES)
        self.assertEqual(page.js(f"[{TROUBLE}, location.hash]"), [False, "#chat/second"])

    def test_deleting_the_only_chat_leaves_a_new_one_and_a_way_to_it(self):
        self.make_chat("only", "Only one", says=[("you", "hello")])
        page = self.browse("chat/only")
        self.menu_delete("menu-c-only")
        page.wait(f"location.hash === '#' || location.hash === ''")
        page.wait(f"!!{key('all-chats')}")
        page.js(key("all-chats") + ".click()")
        page.wait("!document.getElementById('binned').hidden")
        self.assertEqual(page.js(f"[{ROW_TITLES}, {TROUBLE}, document.getElementById('all-select').hidden]"), [["Only one"], False, True])

    def test_uncommitted_changes_are_asked_about_as_text(self):
        self.left_something()
        page = self.browse("chat/left")
        self.menu_delete("menu-c-left")
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(f"[{FOCUS}, document.getElementById('ask-yes').textContent, !!{ASK}.querySelector('#ask-body i, #ask-body b')]"), ["ask-cancel", "Delete chat", False])
        said = page.js("document.getElementById('ask-body').textContent")
        self.assertIn("Left a file", said)
        self.assertIn("Baton can't be sure", said)
        self.assertIn("bake bread", said)
        self.enter()  # on Cancel
        page.wait(f"!{ASK}.open && {FOCUS} === 'menu-c-left'")
        self.assertEqual(self.get("state")["deleted"], [])
        self.menu_delete("menu-c-left")
        page.wait(f"{ASK}.open")
        page.js(click("ask-yes"))
        page.wait(f"!{ASK}.open && !{GONE}.hidden && !{key('c-left')}")
        self.assertEqual([c["id"] for c in self.get("state")["deleted"]], ["left"])
        self.assertTrue((self.project / "<i>new.txt").exists())

    def test_select_several_and_delete_them_with_one_list(self):
        self.three()
        self.left_something()
        page = self.all_chats()
        page.js(click("all-select"))
        self.assertEqual(page.js("[document.getElementById('all-bar').hidden, document.getElementById('all-delete').disabled]"), [False, True])
        for name in ("first", "left", "third"):
            page.js(key("a-" + name) + ".click()")
        self.assertEqual(self.settled(f"[document.getElementById('all-count').textContent, {key('a-first')}.getAttribute('aria-checked'), {key('a-second')}.getAttribute('aria-checked'), location.hash]"),
                         ["3 selected", "true", "false", "#chats"])
        page.js(click("all-delete"))
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(f"[{ASK}.querySelectorAll('#ask-list section').length, document.getElementById('ask-yes').textContent]"), [1, "Delete 3 chats"])
        self.assertIn("2 other chats with nothing to ask about are deleted too.", page.js("document.getElementById('ask-body').textContent"))
        page.js(click("ask-yes"))
        page.wait(f"!{ASK}.open && {ROWS}.length === 1")
        self.assertEqual(page.js(f"[document.getElementById('gone-says').textContent.startsWith('Deleted 3 chats.'), document.getElementById('all-bar').hidden, {ROW_TITLES}.length, location.hash]"),
                         [True, True, 3, "#chats"])
        page.js(click("gone-undo"))
        page.wait(f"{ROWS}.length === 4 && document.getElementById('binned').hidden")

    def test_escape_leaves_selecting(self):
        self.three()
        page = self.all_chats()
        page.js(click("all-select"))
        page.js(key("a-first") + ".click()")
        self.escape()
        self.assertEqual(page.js(f"[document.getElementById('all-bar').hidden, {key('a-first')}.getAttribute('role'), {FOCUS}]"), [True, None, "all-select"])

    def test_recently_deleted_restores_and_deletes_for_good(self):
        self.three()
        self.make_chat("old", "Old <b>one</b>", deleted={"at": time.time() - DAY, "stayed": ["<i>a</i>.txt"], "stayed_count": 1})
        self.make_chat("older", "Older", deleted={"at": time.time() - 2 * DAY})
        page = self.all_chats()
        self.assertEqual(page.js(ROW_TITLES), ["Old <b>one</b>", "Older"])
        said = page.js("document.getElementById('binned').textContent")
        self.assertIn("session files, which Baton doesn't delete", said)
        self.assertIn("1 uncommitted file stayed", said)
        self.assertEqual(page.js("!!document.querySelector('#binned-list i, #binned-list b')"), False)
        page.js(key("restore-old") + ".click()")
        page.wait(f"!!{key('a-old')} && {ROW_TITLES}.length === 1")
        page.js(key("forget-older") + ".click()")
        page.wait(f"{ASK}.open")
        self.assertEqual(page.js(FOCUS), "ask-cancel")
        self.escape()
        page.wait(f"!{ASK}.open")
        self.assertEqual([c["id"] for c in self.get("state")["deleted"]], ["older"])
        page.js(key("forget-older") + ".click()")
        page.js(click("ask-yes"))
        page.wait(f"!{ASK}.open && document.getElementById('binned').hidden")
        self.assertEqual((self.get("state")["deleted"], page.js(TROUBLE)), ([], False))

    def test_it_fits_a_narrow_window(self):
        self.left_something("left", "A title that goes on and on " * 4)
        self.make_chat("old", "Another long title " * 6, deleted={"at": time.time()})
        page = self.all_chats()
        self.size(375)
        inside = "[...document.querySelectorAll('{}')].every(e => {{ const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }})"
        self.assertTrue(page.js(inside.format("#binned-list button, .all-buttons button")))
        page.js(click("all-select"))
        page.js(key("a-left") + ".click()")
        self.assertTrue(page.js(inside.format("#all-bar button")))
        page.js(click("all-delete"))
        page.wait(f"{ASK}.open")
        self.assertTrue(page.js(inside.format("#ask-delete, #ask-delete button")))
