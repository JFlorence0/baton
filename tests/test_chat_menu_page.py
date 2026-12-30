"""Renaming a saved chat and using its row menu with a mouse or keyboard."""
import json
import os
import shutil
from unittest.mock import patch

from helpers import BatonTest
from sidebar_helpers import Made
import test_sidebar_page as sidebar
from test_sidebar_page import FOCUS, REFRESHES, SidebarTest, key
from baton.app import App
from baton.chats import No


class RenameAPI(Made, BatonTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        self.make_chat("c1", "Old name", says=[("you", "About bread")])
        self.make_chat("elsewhere", "Another project", project=self.tmp / "other")
        self.path = self.home / "chats" / "c1.json"
        with patch.dict(os.environ, BATON_HOME=str(self.home)):
            self.app = App(str(self.project))

    def rename(self, title, chat="c1", project=None):
        with patch.dict(os.environ, BATON_HOME=str(self.home)):
            return self.app.act("api/chat/rename", {"project": project or str(self.project), "chat": chat, "title": title})

    def test_title_is_saved_and_searchable_without_changing_activity(self):
        old = json.loads(self.path.read_text())
        title = "<b>New name</b>"
        self.rename("  " + title + "  ")
        self.assertEqual(json.loads(self.path.read_text()), dict(old, title=title))
        with patch.dict(os.environ, BATON_HOME=str(self.home)):
            self.assertEqual(self.app.chat({"id": "c1"})["title"], title)
            self.assertEqual(self.app.chats.listed(self.app.project, {})[0]["title"], title)
            self.assertEqual(self.app.search({"q": "old name"})["chats"], [])
            self.assertEqual(self.app.search({"q": "new name"})["chats"][0]["name"], title)

    def test_validation_and_project_scope(self):
        old = self.path.read_bytes()
        for title in (None, 42, "", " \t", "word\n", "two\r\nlines", "two\u2028lines", "nul\0", "x" * 121):
            with self.subTest(title=title), self.assertRaises(No):
                self.rename(title)
        for chat, project in (("missing", None), ("elsewhere", None), ("c1", "/other")):
            with self.subTest(chat=chat, project=project), self.assertRaises(No):
                self.rename("Valid", chat, project)
        self.assertEqual(self.path.read_bytes(), old)
        self.rename("🧁" * 120)
        self.assertEqual(json.loads(self.path.read_text())["title"], "🧁" * 120)

    def test_a_failed_save_leaves_the_previous_title_in_memory(self):
        with patch("baton.chats.runs.save_private", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.rename("Unsaved")
        self.assertEqual(self.app.chats.get(str(self.project), "c1")["title"], "Old name")


class ChatMenu(SidebarTest):
    def setUp(self):
        super().setUp()
        self.make_chat("here", "Selected chat", ago=60, says=[("you", "About bread")])
        self.make_chat("waits", "A decision with a very long title " * 3, keep=True,
                       says=[("decisions", {"items": [{"id": "d1", "question": "One or two?", "options": ["One", "Two"], "answer": None}]})])

    def test_hover_focus_selected_and_needs_you(self):
        page = self.browse("chat/here")
        regular, selected, asking = map(key, ("menu-c-waits", "menu-c-here", "menu-ask-waits"))
        self.assertEqual(page.js(f"[{regular}, {selected}, {asking}].map(b => getComputedStyle(b).opacity)"), ["0", "1", "0"])
        x, y = page.js(f"(() => {{ const r = {regular}.parentElement.getBoundingClientRect(); return [r.left + 16, r.top + 10]; }})()")
        page.do("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        self.assertEqual(page.js(f"getComputedStyle({regular}).opacity"), "1")
        page.do("Input.dispatchMouseEvent", type="mouseMoved", x=600, y=120)
        page.js(key("c-waits") + ".focus()")
        self.tab()
        self.assertEqual(page.js(f"[{FOCUS}, getComputedStyle({regular}).opacity]"), ["menu-c-waits", "1"])
        page.js(asking + ".focus()")
        self.press("ArrowDown", "ArrowDown", 40)
        self.assertEqual(page.js(FOCUS), "chat-rename")
        self.press("ArrowUp", "ArrowUp", 38)
        self.assertEqual(page.js(FOCUS), "chat-delete")
        self.escape()
        self.assertEqual(page.js(f"[{FOCUS}, {asking}.getAttribute('aria-expanded'), location.hash]"), ["menu-ask-waits", "false", "#chat/here"])

    def test_titles_and_dots_have_room_at_both_widths(self):
        self.make_run("pending", "feature: pick a name", "needs_decision")
        self.make_chat("job", "A very long chat with a status dot " * 3, jobs=["pending"])
        page = self.browse("chats")
        page.wait(sidebar.EveryChat.READY)
        for width in (1200, 375):
            with self.subTest(width=width):
                self.size(width)
                for prefix in ("a", "c"):
                    if width < 760 and prefix == "c":
                        page.js("document.getElementById('show-list').click()")
                    row = key(prefix + "-job")
                    self.assertTrue(page.js(f"""(() => {{
                        const open = {row}, button = {key('menu-' + prefix + '-job')}, left = button.getBoundingClientRect().left;
                        return left > 0 && open.querySelector('.dot') && button.parentElement === open.parentElement &&
                          [...open.querySelectorAll('.title, .dot')].every(e => e.getBoundingClientRect().right <= left);
                    }})()"""))

    def test_menu_survives_replacing_its_row_on_refresh(self):
        page = self.browse("chats")
        page.wait(sidebar.EveryChat.READY)
        button = key("menu-a-here")
        page.js(f"window.firstButton = {button}; firstButton.click()")
        self.post("chat/rename", chat="here", title="Updated in another tab")
        page.wait(f"{button} !== window.firstButton && {button}.getAttribute('aria-expanded') === 'true'")
        self.assertEqual(self.settled(f"[{FOCUS}, document.getElementById('chat-menu').hidden]"), ["chat-rename", False])
        self.escape()
        self.assertEqual(page.js(FOCUS), "menu-a-here")

    def test_rename_from_search_updates_the_open_chat_and_both_lists(self):
        page = self.browse("chat/here")
        page.js("document.getElementById('search-open').click()")
        self.type("bread")
        button = key("menu-s-here")
        page.wait(f"!!{button}")
        page.js(button + ".click()")
        self.escape()
        self.assertEqual(page.js(f"[{FOCUS}, document.getElementById('search').value]"), ["menu-s-here", "bread"])
        page.js(button + ".click()")
        self.enter()
        self.assertEqual(page.js(f"[{FOCUS}, document.getElementById('rename-title').value]"), ["rename-title", "Selected chat"])
        self.escape()
        page.wait(f"{FOCUS} === 'menu-s-here'")
        page.js(button + ".click()")
        self.enter()
        self.type("<b>Bread notes</b>")
        self.enter()
        page.wait(f"!document.getElementById('rename-chat').open && {button}.getAttribute('aria-label') === 'Actions for <b>Bread notes</b>'")
        self.assertEqual(page.js(f"[{FOCUS}, location.hash, document.querySelector('#chat-head h1').textContent, !!document.querySelector('#chat-head h1 b')]"),
                         ["menu-s-here", "#chat/here", "<b>Bread notes</b>", False])
        self.escape()
        page.wait("!!" + key("all-chats"), seconds=REFRESHES)
        page.js(key("all-chats") + ".click()")
        page.wait(sidebar.EveryChat.READY)
        self.assertEqual(page.js(key("a-here") + ".querySelector('.title').textContent"), "<b>Bread notes</b>")
