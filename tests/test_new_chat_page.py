"""The chat's size, the tip and the carried-over note in a real browser: what shows when, and that nothing is lost or sent by itself."""
import json
import unittest

from browser import Browser
from picture_helpers import png
from test_chats import request
from test_dashboard import CHROME
from test_new_chat import SizeTest, big
from test_update import UpdateTest

READY = "document.readyState === 'complete' && !document.querySelector('#composer.away') && !document.querySelector('#scroll.away')"
LINE = "(function () { var s = document.getElementById('size'); return s.hidden ? null : [document.getElementById('size-says').textContent, document.getElementById('tip-says').textContent, !document.getElementById('fresh').hidden, s.className]; })()"
PRESS = "document.getElementById('fresh').click()"
NEW = READY + " && !location.hash && !document.getElementById('carried').hidden"


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class InThePage(SizeTest):
    page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, chat):
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(f"chat/{chat}"))
        self.page.wait(READY)
        return self.page

    def go(self, chat):
        """Open a chat from the list, by its title."""
        self.page.js(f"[...document.querySelectorAll('#list .item.chat .open')].find(b => b.title === {json.dumps(chat)}).click()")
        self.page.wait(READY + f" && document.querySelector('#chat-head h1') && document.querySelector('#chat-head h1').textContent === {json.dumps(chat)}")

    def type(self, words, box="text"):
        self.page.js(f"(function () {{ var t = document.getElementById('{box}'); t.value = {json.dumps(words)}; t.dispatchEvent(new Event('input', {{ bubbles: true }})); }})()")

    def value(self, box):
        return self.page.js(f"document.getElementById('{box}').value")

    def color(self, of, what="color"):
        return self.page.js(f"getComputedStyle(document.querySelector('{of}')).{what}")


class TheLine(InThePage):
    def test_quiet_tip_warning_and_firm_in_light_and_dark(self):
        self.scenario(chat=[big(48600, "Which?"), big(85400), big(130000), big(210000), "No numbers."])
        self.open_app()
        chats = [self.say(t) for t in ("quiet", "tip", "warning", "firm", "unknown")]
        page = self.browse(chats[0])
        want = {"quiet": ["Chat size: 49k tokens", "", False, ""], "tip": ["Chat size: 85k tokens", "This work is done.", True, "tip"],
                "warning": ["Chat size: 130k tokens", "\u26a0\ufe0e This chat is very long.", True, "tip warn"],
                "firm": ["Chat size: 210k tokens", "\u26a0\ufe0e This chat is far too long. Start a new one now.", True, "tip warn"], "unknown": None}
        for title, line in want.items():
            self.go(title)
            self.assertEqual(page.js(LINE), line, title)
        self.go("warning")
        for theme, color in (("light", "rgb(138, 90, 0)"), ("dark", "rgb(251, 179, 21)")):
            page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}])
            self.assertEqual(self.color("#tip-says"), color)
        above = "document.getElementById('size').getBoundingClientRect().bottom <= document.querySelector('#composer .box').getBoundingClientRect().top"
        for width, stacked in ((1200, False), (380, True)):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            self.assertEqual(page.js("document.getElementById('tip-says').getBoundingClientRect().top >= document.getElementById('size-says').getBoundingClientRect().bottom"), stacked)
            self.assertTrue(page.js(above + " && [...document.querySelectorAll('#size *')].every(e => e.getBoundingClientRect().right <= innerWidth)"))
        self.assertFalse(page.js("document.getElementById('send').disabled"))  # it never keeps you from sending
        page.js("document.getElementById('new-chat').click()")
        page.wait(READY + " && !location.hash")
        self.assertIsNone(page.js(LINE))
        self.assertTrue(page.js("document.getElementById('carried').hidden"))


class TheButton(InThePage):
    def test_everything_unsent_moves_and_you_send_it(self):
        self.scenario(chat=[big(85000, "On it.\n" + request("add a timer", "src/")), big(6000, "Hello.")], codex=["sort:feature"], claude=[{"do": "ok", "script": [["until", "go"]]}])
        self.set_config(chat_size={"warn_over": 80000})
        self.open_app()
        old = self.say("Old one")
        [m] = self.until(old, "job")
        page = self.browse(old)
        self.assertEqual(page.js(LINE)[1:], ["\u26a0\ufe0e Start a new chat when this job finishes.", True, "tip warn"])
        self.type("not sent yet")
        page.paste([("image.png", "image/png", png(3, 2))])
        page.wait("document.querySelectorAll('#pics .pic').length === 1")
        page.js(PRESS)
        page.wait(NEW + " && document.querySelectorAll('#pics .pic').length === 1")
        self.assertEqual(self.value("text"), "not sent yet")
        self.assertIn("From the chat “Old one”", self.value("carried-text"))
        self.assertIn("add a timer", page.js("document.getElementById('carried-jobs').textContent"))
        self.assertEqual((len(self.calls("chat")), len(self.get("state")["chats"])), (1, 1))  # nothing was sent
        self.type("My own words.", "carried-text")
        self.type("Use metric.", "carried-more")
        self.go("Old one")
        page.wait("document.querySelectorAll('#pics .pic').length === 0")
        self.assertEqual(self.value("text"), "")  # moved, not copied
        page.js(PRESS)
        page.wait(NEW)
        self.assertEqual((self.value("carried-text"), self.value("carried-more"), self.value("text")), ("My own words.", "Use metric.", "not sent yet"))  # your changes are kept
        page.js("document.getElementById('send').click()")
        page.wait("document.querySelectorAll('.you .shots img').length === 1 && location.hash.length > 10")
        new = next(c["id"] for c in self.get("state")["chats"] if c["id"] != old)
        self.settled(new)
        self.assertIn("My own words.\n\nThe person added to this note: Use metric.", self.calls("chat")[-1]["prompt"])
        seen = page.wait("(document.querySelector('#messages .card') || {}).textContent")
        self.assertIn("Carried over from “Old one”", seen)
        self.assertIn("add a timer", page.wait("document.querySelector('.jobs-then').textContent"))
        self.assertTrue(page.js("document.getElementById('carried').hidden"))
        (self.fake / "go").write_text("")
        page.wait("/done/.test(document.querySelector('.jobs-then').textContent)", 20)
        page.js("[...document.querySelectorAll('#messages .old-jobs button')].find(b => b.textContent === 'Open the old chat').click()")
        page.wait(READY + f" && location.hash === '#chat/{old}'")
        self.assertEqual(page.wait(LINE), ["Chat size: 85k tokens", "", False, ""])
        self.assertEqual(len(self.messages(old, "you")), 1)

    def test_the_note_can_be_removed_and_words_already_there_stay(self):
        self.scenario(chat=[big(130000), "Hi."])
        self.open_app()
        old = self.say("Old one")
        page = self.browse(old)
        page.js("document.getElementById('new-chat').click()")
        page.wait(READY + " && !location.hash")
        self.type("first idea")
        self.go("Old one")
        self.type("second idea")
        page.js(PRESS)
        page.wait(NEW)
        self.assertEqual(self.value("text"), "first idea\n\nsecond idea")
        page.js("document.getElementById('carried-drop').click()")
        page.wait("document.getElementById('carried').hidden")
        page.js("document.getElementById('send').click()")
        page.wait("location.hash.length > 10 && document.querySelectorAll('.said').length === 1")
        self.assertEqual(self.calls("chat")[-1]["prompt"], "first idea\n\nsecond idea")

    def test_a_note_is_only_text_and_stays_with_its_project(self):
        self.scenario(chat=[big(130000, "<img src=x onerror=\"document.title='owned'\">"), "Hi."])
        planner = self.other_project()
        self.open_app()
        self.post("project/add", path=str(planner))
        page = self.browse(self.say("<b>Old</b>"))
        page.js(PRESS)
        page.wait(NEW)
        self.assertEqual(page.js("document.querySelectorAll('#carried img, #carried b').length"), 1)  # only the page's own heading
        self.type("Use metric.", "carried-more")
        page.js("[...document.querySelectorAll('#project-rows button')].find(b => /planner/.test(b.textContent)).click()")
        tab = "document.querySelector('#project-tabs button[data-k$=\"planner\"]')"
        page.wait("!!" + tab)
        page.js(tab + ".click()")
        page.wait(READY + f" && {tab}.getAttribute('aria-pressed') === 'true'")
        self.assertTrue(page.js("document.getElementById('carried').hidden"))
        page.js("[...document.querySelectorAll('#project-tabs button')].find(b => !/planner/.test(b.textContent)).click()")
        page.wait(NEW)
        self.assertEqual(self.value("carried-more"), "Use metric.")
        self.assertNotEqual(page.js("document.title"), "owned")


class AnUpdate(InThePage, UpdateTest):
    def test_the_note_and_what_you_added_stay(self):
        self.scenario(chat=[big(130000)])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        page = self.browse(self.say("Old one"))
        self.type("not sent yet")
        page.js(PRESS)
        page.wait(NEW)
        self.type("Mine.", "carried-text")
        self.type("Metric.", "carried-more")
        old = page.js("document.body.getAttribute('data-code')")
        self.change("app.html", "\n<!-- changed -->\n")
        page.wait("/Update ready/.test(document.getElementById('update-says').textContent)")
        page.js("document.getElementById('restart').click()")
        page.wait(f"document.body.getAttribute('data-code') !== '{old}' && {NEW}", 25)
        self.assertEqual([self.value(b) for b in ("text", "carried-text", "carried-more")], ["not sent yet", "Mine.", "Metric."])


del SizeTest, UpdateTest

if __name__ == "__main__":
    unittest.main()
