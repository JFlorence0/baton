"""The sidebar, All chats, the Settings menu and the title bar of the app's page, in a real browser. The page asks for news every
1.5 seconds and draws itself every second, so what must stay is looked at again after REFRESHES of those."""
import json
import re
import time
import unittest

from app_helpers import AppTest
from browser import Browser
from sidebar_helpers import HOUR, Made
from test_dashboard import CHROME

REFRESHES = 3.5  # seconds: at least two of the page's looks at the server
TITLES = "[...document.querySelectorAll('#list .item.chat .open .title')].map(e => e.textContent)"
ROWS = "[...document.querySelectorAll('#all-list .all-row .title')].map(e => e.textContent)"
FOCUS = "document.activeElement.id || document.activeElement.getAttribute('data-k')"


def key(name):
    return f"document.querySelector('[data-k=\"{name}\"]')"


def overlay(left=80, right=116, height=38):
    """Makes the page draw as it does in an installed app whose title bar is its own: a headless Chrome has no such window. The rules for it
    are made to count, with the room a Mac's window buttons (left) and Chrome's own (right) take."""
    return ("(function () { var n = 0; [...document.styleSheets[0].cssRules].forEach(function (r) { if (r.media && r.media.mediaText.includes('window-controls-overlay')) { n++;"
            " r.media.mediaText = r.media.mediaText.replace('(display-mode: window-controls-overlay)', 'all'); } });"
            f" [['left', {left}], ['right', {right}], ['height', {height}]].forEach(function (b) {{ document.documentElement.style.setProperty('--bar-' + b[0], b[1] + 'px'); }}); return n; }})()")


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class SidebarTest(Made, AppTest):
    page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, where="", allowed="granted"):
        self.open_app()
        before = f"window.allowed = '{allowed}'; Object.defineProperty(Notification, 'permission', {{ get: function () {{ return window.allowed; }} }});"
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(where), before)
        self.page.wait("document.querySelector('#list').textContent && !document.querySelector('#list.away')")
        return self.page

    def size(self, width, height=900):
        self.page.do("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)

    def press(self, name, code, number, text=None, modifiers=0):
        for kind in ("keyDown" if text else "rawKeyDown", "keyUp"):
            self.page.do("Input.dispatchKeyEvent", type=kind, key=name, code=code, windowsVirtualKeyCode=number, modifiers=modifiers, **({"text": text} if text and kind == "keyDown" else {}))

    def enter(self):
        self.press("Enter", "Enter", 13, "\r")

    def escape(self):
        self.press("Escape", "Escape", 27)

    def tab(self, back=False):
        self.press("Tab", "Tab", 9, modifiers=8 if back else 0)

    def type(self, text):
        self.page.do("Input.insertText", text=text)

    def click(self, x, y):
        for kind in ("mousePressed", "mouseReleased"):
            self.page.do("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)

    def chats(self, n):
        """n chats, "Chat 0" the newest, each a day older than the one before."""
        for i in range(n):
            self.make_chat(f"c{i:02}", f"Chat {i}", ago=60 + 24 * HOUR * i, says=[("you", f"Question {i}"), ("chat", f"Answer {i}")])

    def settled(self, what):
        """What this gives now, and that it's the same after the page has refreshed."""
        first = self.page.js(what)
        time.sleep(REFRESHES)
        self.assertEqual(self.page.js(what), first)
        return first


class Finding(SidebarTest):
    HITS = "[...document.querySelectorAll('#list .hit')].map(e => [e.querySelector('.title').textContent, (e.querySelector('.cut') || {}).textContent || '', [...e.querySelectorAll('mark')].map(m => m.textContent)])"
    LINE = "['new-chat', 'search-open', 'search-box'].map(id => !document.getElementById(id).hidden)"

    def setUp(self):
        super().setUp()
        self.make_run("r1", "feature: warm the oven", title="Preheat reminder")
        self.make_chat("c1", "Bread timer", ago=2 * HOUR, says=[("you", "Can the dough rest?")] + [("chat", f"Line {i}\n\n" * 6) for i in range(12)])
        self.make_chat("c2", "Shopping list", ago=HOUR, says=[("you", "<b>Sort</b> it")], jobs=["r1"])

    def test_the_line_turns_into_a_search_and_back(self):
        page = self.browse()
        self.assertEqual(page.js(self.LINE), [True, True, False])
        self.assertEqual(page.js("[document.getElementById('new-chat').textContent, document.getElementById('new-chat').getBoundingClientRect().top === document.getElementById('search-open').getBoundingClientRect().top]"), ["+ New", True])
        lists = page.js("document.getElementById('list').textContent")
        page.js("document.getElementById('search-open').focus()")
        self.enter()
        self.assertEqual((page.js(self.LINE), page.js(FOCUS)), ([False, False, True], "search"))
        self.type("dough")
        page.wait(self.HITS + ".length === 1")
        self.assertEqual(self.settled(self.HITS), [["Bread timer", "You: Can the dough rest?", ["dough"]]])
        self.assertEqual(page.js(f"[document.getElementById('search').value, {FOCUS}, document.querySelectorAll('#list .group').length]"), ["dough", "search", 0])
        self.assertRegex(page.js("document.querySelector('#list .hit .state').textContent"), r"\d")  # when
        self.escape()
        self.assertEqual((page.js(self.LINE), page.js(FOCUS)), ([True, True, False], "search-open"))
        page.wait(f"document.getElementById('list').textContent === {json.dumps(lists)}")  # once the results have faded out
        page.js("document.getElementById('search-open').click()")
        self.assertEqual(page.js("document.getElementById('search').value"), "")
        page.js("document.getElementById('search-close').click()")
        self.assertEqual((page.js(self.LINE), page.js(FOCUS)), ([True, True, False], "search-open"))

    def test_titles_and_jobs_are_found_as_you_type_and_shown_as_text(self):
        page = self.browse()
        page.js("document.getElementById('search-open').click()")
        for typed, want in (("pre", ["Shopping list", "Job: Preheat reminder", ["Pre"]]), ("shop", ["Shopping list", "", ["Shop"]]), ("<b>sort", ["Shopping list", "You: <b>Sort</b> it", ["<b>Sort"]])):
            page.js("document.getElementById('search').select()")
            self.type(typed)
            page.wait(f"JSON.stringify({self.HITS}) === {json.dumps(json.dumps([want], separators=(',', ':')))}")
        page.js("document.getElementById('search').select()")
        self.type("zebra")
        page.wait("document.getElementById('search-says').textContent === 'Nothing found for \u201czebra\u201d.'")
        self.assertEqual(self.calls(), [])  # no model was asked

    def test_a_result_opens_at_its_message_and_the_search_stays(self):
        page = self.browse()
        page.js("document.getElementById('search-open').click()")
        self.type("dough")
        page.wait(self.HITS + ".length === 1")
        self.tab()  # the X
        self.tab()
        self.assertEqual(page.js(FOCUS), "s-c1")
        self.enter()
        page.wait("location.hash === '#chat/c1' && !document.querySelector('#scroll.away')")
        self.assertTrue(page.js("(function () { var r = document.querySelector('.you').getBoundingClientRect(), s = document.getElementById('scroll').getBoundingClientRect(); return r.top >= s.top && r.bottom <= s.bottom; })()"))
        self.assertEqual(page.js(f"[{self.HITS}.length, document.getElementById('search').value]"), [1, "dough"])


class ChatList(SidebarTest):
    def test_five_then_ten_more_at_a_time_and_nothing_folds_back(self):
        self.chats(18)
        page = self.browse()
        self.assertEqual(self.settled(TITLES), [f"Chat {i}" for i in range(5)])
        page.js(key("more") + ".focus()")
        self.enter()
        self.assertEqual(self.settled(TITLES), [f"Chat {i}" for i in range(15)])
        self.assertEqual(page.js(FOCUS), "more")
        self.enter()
        self.assertEqual(self.settled(TITLES), [f"Chat {i}" for i in range(18)])
        self.assertEqual(page.js(f"[!!{key('more')}, !!{key('all-chats')}, {FOCUS}]"), [False, True, "c-c15"])  # on the first new one

    def test_one_that_runs_or_needs_you_always_shows(self):
        self.chats(8)
        self.make_run("going", "feature: long work", "running", ago=0)
        self.make_run("asks", "feature: which one", "needs_decision")
        self.make_run("broke", "feature: broke", "error")
        self.make_run("let-go", "feature: broke before", "error", dismissed=True)
        for n, (job, title) in enumerate((("going", "Old and running"), ("asks", "Old and asking"), ("broke", "Old and failed"), ("let-go", "Old and dismissed"))):
            self.make_chat("old-" + job, title, ago=24 * HOUR * (30 + n), jobs=[job])
        page = self.browse()
        self.assertEqual(self.settled(TITLES), [f"Chat {i}" for i in range(5)] + ["Old and running", "Old and asking", "Old and failed"])

    def test_the_scroll_position_stays_when_a_chat_comes_in_above(self):
        self.chats(18)
        self.scenario(chat=["Sure."])
        page = self.browse()
        page.js(key("more") + ".click()")
        page.js(key("more") + ".click()")
        self.size(1200, 420)
        page.js("document.getElementById('list').scrollTop = 200")
        where = key("c-c08") + ".getBoundingClientRect().top - document.getElementById('list').getBoundingClientRect().top"
        time.sleep(0.6)  # until they've glided into place
        before = self.settled(where)
        self.post("chat/send", text="A new one")
        page.wait(TITLES + "[0] === 'A new one'")
        time.sleep(1)
        self.assertAlmostEqual(page.js(where), before, delta=1)
        self.assertGreater(page.js("document.getElementById('list').scrollTop"), 220)


class EveryChat(SidebarTest):
    AT = "document.getElementById('all-scroll').scrollTop"
    READY = "location.hash === '#chats' && !document.getElementById('all').hidden && !document.querySelector('#all.away')"

    def test_opening_one_and_going_back_to_where_it_was(self):
        self.chats(40)
        page = self.browse()
        page.js(key("all-chats") + ".focus()")
        self.enter()
        page.wait(self.READY)
        self.assertEqual(page.js(ROWS), [f"Chat {i}" for i in range(40)])
        self.assertEqual(page.js("[document.getElementById('composer').offsetHeight, document.getElementById('scroll').offsetHeight, document.getElementById('side').offsetWidth]"), [0, 0, 300])
        self.assertEqual(page.js(FOCUS), "all-search")
        page.js(self.AT + " = 700")
        self.assertEqual(self.settled(self.AT), 700)
        for back in (lambda: page.js("document.getElementById('back').click()"), lambda: page.js("history.back()")):
            page.js(key("a-c20") + ".focus({ preventScroll: true })")
            self.enter()
            page.wait("location.hash === '#chat/c20' && !document.querySelector('#scroll.away') && document.querySelector('#chat-head h1').textContent === 'Chat 20'")
            self.assertEqual(page.js(f"[{FOCUS}, document.getElementById('all').hidden, document.getElementById('composer').hidden]"), ["back", True, False])
            time.sleep(REFRESHES)
            back()
            page.wait(self.READY)
            self.assertEqual(page.js(f"[{self.AT}, {FOCUS}]"), [700, "a-c20"])
        page.js(key("c-c01") + ".click()")  # from the sidebar, with the list open
        page.wait("location.hash === '#chat/c01' && !document.querySelector('#scroll.away')")
        page.js(key("c-c02") + ".click()")  # and on from there: no longer opened from the list
        page.wait("location.hash === '#chat/c02' && !document.querySelector('#scroll.away')")
        self.assertTrue(page.js("document.getElementById('back').hidden"))

    def test_its_rows_its_search_and_a_new_chat(self):
        self.make_run("r1", "feature: one", "done")
        self.make_run("r2", "feature: two", "running", ago=0)
        self.make_run("r3", "feature: three", "needs_decision")
        self.make_run("r4", "feature: four", "error", dismissed=True)
        for n, jobs in enumerate((["r1"], ["r1", "r2"], ["r3"], ["r4"], [])):
            self.make_chat(f"c{n}", f"Chat {n}", ago=60 + n * 24 * HOUR, says=[("you", f"About thing {n}")], jobs=jobs)
        page = self.browse("chats")
        page.wait(self.READY)
        self.assertEqual(page.js("document.querySelectorAll('#all-list .all-row > .open + .chat-menu-button').length"), 5)
        rows = page.js("[...document.querySelectorAll('#all-list .all-row')].map(e => [e.querySelector('.title + .sub').textContent, e.querySelector('.state').textContent])")
        self.assertEqual([state for _, state in rows], ["1 job · ✓ done", "2 jobs · 1 active", "1 job · 1 needs you", "1 job · ✕ error", "no jobs · idle"])
        for when, _ in rows:
            self.assertTrue(re.fullmatch(r"\d\d:\d\d|\w{3} \d\d \w{3}", when), when)
        page.js("document.getElementById('all-search').focus()")
        self.type("thing 3")
        page.wait(ROWS + ".length === 1")
        self.assertEqual(self.settled(f"[{ROWS}, document.getElementById('all-search').value]"), [["Chat 3"], "thing 3"])
        self.assertEqual(page.js("[...document.querySelectorAll('#all-list .cut mark')].map(m => m.textContent)"), ["thing", "3"])
        page.js(key("a-c3") + ".click()")
        page.wait("location.hash === '#chat/c3' && !document.querySelector('#scroll.away')")
        page.js("document.getElementById('back').click()")
        page.wait(self.READY)
        self.assertEqual(page.js(f"[{ROWS}, document.getElementById('all-search').value]"), [["Chat 3"], "thing 3"])
        page.js("document.getElementById('all-search').focus()")
        self.escape()
        self.assertEqual(page.js(ROWS + ".length"), 5)
        page.js("document.getElementById('all-new').click()")
        page.wait("!location.hash && !document.querySelector('#scroll.away') && !document.getElementById('composer').hidden")
        self.assertEqual(page.js(FOCUS), "text")


class Elsewhere(SidebarTest):
    JOBS = "[...document.querySelectorAll('#list .item.flat')].map(e => [e.querySelector('.title').textContent, e.querySelector('.state .dot').getAttribute('aria-label')])"

    def test_done_failed_and_stopped_ones_are_behind_show_done(self):
        self.make_run("runs", "feature: runs", "running", ago=0)
        self.make_run("waits", "feature: waits", "needs_decision")
        for n, (status, more) in enumerate((("done", {}), ("error", {}), ("stopped", {}), ("not_finished", {"dismissed": True}))):
            self.make_run(f"x{n}", f"feature: {status}", status, ago=HOUR * (2 + n), **more)
        page = self.browse()
        waits, runs = ["feature: waits", "Needs you: waiting for your answer"], ["feature: runs", "Running"]
        self.assertEqual(page.js(self.JOBS), [waits, runs, waits])  # needing you comes first, as before
        self.assertEqual(page.js(f"[{key('done')}.parentNode.textContent, !!{key('done')}.parentNode.querySelector('.dot.asks')]"), ["Show done (4)1 failed", True])
        page.js(key("done") + ".focus()")
        self.enter()
        page.wait(self.JOBS + ".length === 7")
        self.assertEqual(self.settled(self.JOBS)[3:], [["feature: done", "Finished"], ["feature: error", "Needs you: error"], ["feature: stopped", "Stopped"], ["feature: not_finished", "Dismissed: not finished"]])
        self.assertEqual(page.js(f"[{FOCUS}, {key('done')}.getAttribute('aria-expanded'), {key('done')}.textContent]"), ["done", "true", "Hide done (4)"])
        self.enter()
        page.wait(self.JOBS + ".length === 3")

    def test_a_long_list_is_reached_in_steps(self):
        for n in range(45):
            self.make_run(f"r{n:02}", f"feature: {n}", ago=HOUR * (n + 1))
        page = self.browse()
        self.assertEqual(page.js(key("done") + ".textContent"), "Show done (45)")
        page.js(key("done") + ".click()")
        page.wait(self.JOBS + ".length === 40")
        page.js(key("done-more") + ".click()")
        page.wait(self.JOBS + ".length === 45")
        self.assertEqual(self.settled(f"[{self.JOBS}.length, !!{key('done-more')}]"), [45, False])

    def test_without_any_the_section_is_not_there(self):
        self.chats(1)
        page = self.browse()
        self.assertNotIn("Other jobs", page.js("document.getElementById('list').textContent"))


class SettingsMenu(SidebarTest):
    OPEN = "document.getElementById('settings').classList.contains('open')"

    def test_it_opens_above_its_row_and_only_you_close_it(self):
        self.chats(2)
        page = self.browse()
        self.assertEqual(page.js("[...document.querySelectorAll('#settings > .bottom')].map(e => e.id)"), ["notify", "sounds", "voice", "app", "dictionary"])
        self.assertFalse(page.js(self.OPEN))
        page.js("document.getElementById('settings-open').focus()")
        self.enter()
        self.assertTrue(page.js(self.OPEN))
        page.js("document.getElementById('sound-more').click()")
        self.assertEqual(self.settled(f"[{self.OPEN}, document.getElementById('sound-fold').classList.contains('open')]"), [True, True])
        above, inside = page.js("(function () { var m = document.getElementById('settings').getBoundingClientRect(), r = document.getElementById('settings-open').getBoundingClientRect(), s = document.getElementById('side').getBoundingClientRect();"
                                " return [m.bottom <= r.top, m.left >= s.left && m.right <= s.right && m.top >= s.top && r.bottom <= s.bottom && s.bottom - r.bottom < 12]; })()")
        self.assertEqual((above, inside), (True, True))
        page.js("document.getElementById('settings-open').focus()")
        self.tab()
        self.assertEqual(page.js(FOCUS), "sound-on")
        self.escape()
        self.assertEqual(page.js(f"[{self.OPEN}, document.getElementById('settings').inert, {FOCUS}]"), [False, True, "settings-open"])
        self.enter()
        self.click(700, 300)
        self.assertFalse(page.js(self.OPEN))

    def test_every_setting_works_there_and_keeps_its_value(self):
        self.chats(1)
        page = self.browse(allowed="default")
        self.post("sounds", volume=35, done="Hero", on=False)
        page.wait("document.getElementById('sound-volume').value === '35'")
        self.assertEqual(page.js("[document.getElementById('sound-done').value, document.getElementById('sound-on').checked]"), ["Hero", False])
        page.js("document.getElementById('settings-open').click(); document.getElementById('sound-on').click()")
        page.wait("!document.getElementById('settings').inert && document.getElementById('sound-on').checked")
        deadline = time.time() + 5
        while not self.get("state")["sounds"]["on"] and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual({k: self.get("state")["sounds"][k] for k in ("on", "volume", "done")}, {"on": True, "volume": 35, "done": "Hero"})
        page.js("window.Notification.requestPermission = function () { window.allowed = 'granted'; return Promise.resolve('granted'); }")
        self.assertEqual(page.js(key("notify") + ".textContent"), "Turn on")
        page.js(key("notify") + ".click()")
        page.wait("/^NotificationsOn/.test(document.getElementById('notify').textContent)")
        self.assertTrue(page.js(self.OPEN))
        self.assertEqual(page.js("['voice-lang', 'voice-online', 'install', 'at-login', 'sound-needs', 'hear-done', 'hear-needs'].filter(id => !document.getElementById('settings').contains(document.getElementById(id)))"), [])

    def test_a_dot_says_that_something_needs_fixing(self):
        page = self.browse(allowed="denied")
        dot = "[!document.getElementById('settings-dot').hidden, document.getElementById('settings-open').textContent]"
        self.assertEqual(page.js(dot), [True, "Settings: notifications are blocked"])
        page.js("window.allowed = 'granted'")
        page.wait("document.getElementById('settings-dot').hidden")
        self.assertEqual(page.js(dot), [False, "Settings"])


class NarrowWindow(SidebarTest):
    def test_everything_fits_and_works(self):
        self.chats(8)
        page = self.browse(allowed="denied")
        self.size(420, 560)
        fits = "document.getElementById('body').scrollWidth <= 420"
        page.js("document.getElementById('show-list').click(); document.getElementById('search-open').click()")
        self.type("question 7")
        page.wait("document.querySelectorAll('#list .hit').length === 1")
        self.assertTrue(page.js(fits))
        self.escape()
        self.assertEqual(page.js("[document.getElementById('body').classList.contains('list'), document.getElementById('new-chat').hidden]"), [True, False])
        page.js("document.getElementById('settings-open').click(); ['sound-more', 'voice-more', 'app-more'].forEach(id => document.getElementById(id).click())")
        time.sleep(0.5)
        inside = "(function () { var m = document.getElementById('settings').getBoundingClientRect(), s = document.getElementById('side').getBoundingClientRect(); return m.top >= s.top && m.bottom < s.bottom && m.left >= 0 && m.right <= 420; })()"
        self.assertEqual(page.js(f"[{inside}, {fits}]"), [True, True])
        self.escape()
        page.js(key("all-chats") + ".click()")
        page.wait(EveryChat.READY)
        self.assertEqual(page.js(f"[document.getElementById('body').classList.contains('list'), document.getElementById('show-list').getAttribute('aria-expanded'), {fits}, {ROWS}.length]"), [False, "false", True, 8])
        page.js(key("a-c07") + ".click()")
        page.wait("location.hash === '#chat/c07'")


class TitleBar(SidebarTest):
    LOOKS = "(function () { var s = getComputedStyle(document.getElementById('top')); return [s.padding, s.minHeight, s.getPropertyValue('app-region') || s.getPropertyValue('-webkit-app-region') || 'none', document.getElementById('top').offsetHeight]; })()"
    BOXES = ("[...document.querySelectorAll('#top > *, #top button')].filter(e => e.offsetWidth && getComputedStyle(e).visibility !== 'hidden' && !e.closest('.panel') && !e.classList.contains('gap'))"
             ".map(e => { var r = e.getBoundingClientRect(); return [e.id || e.className || e.tagName, r.left, r.right, r.top, r.bottom]; })")

    def test_a_tab_or_a_window_without_the_overlay_looks_as_before(self):
        self.chats(1)
        page = self.browse()
        padding, low, region, _ = page.js(self.LOOKS)
        self.assertEqual((padding, low), ("8px 16px", "auto"))
        self.assertNotEqual(region, "drag")
        self.assertEqual(json.loads(self.ask("GET", "/manifest.webmanifest", secret=False)[2])["display_override"], ["window-controls-overlay"])

    def test_the_header_is_the_bar_clear_of_the_buttons_and_can_be_dragged(self):
        self.chats(1)
        page = self.browse()
        self.assertEqual(page.js(overlay()), 4)
        region = "getComputedStyle({}).getPropertyValue('app-region') || getComputedStyle({}).getPropertyValue('-webkit-app-region')"
        for width in (1200, 1000, 900, 800, 500):
            self.size(width)
            time.sleep(0.3)
            boxes = page.js(self.BOXES)
            for name, left, right, _, _ in boxes:
                self.assertGreaterEqual(left, 80, (width, name))
                self.assertLessEqual(right, width - 116, (width, name))
            if width > 880:
                self.assertEqual(page.js("document.getElementById('top').offsetHeight"), 39, width)  # as high as the bar, with its line below
            self.assertGreaterEqual(page.js("document.querySelector('#top .gap').offsetWidth"), 40, width)
            self.assertEqual(page.js(region.replace("{}", "document.getElementById('top')")), "drag")
            for button in ("pick", "usage", "projects", "usage-more"):
                el = f"document.getElementById('{button}')"
                self.assertEqual(page.js(region.replace("{}", el)), "no-drag", button)
            for button, menu in (("pick", "projects"), ("usage", "usage-more")):
                page.js(f"document.getElementById('{button}').click()")
                time.sleep(0.3)
                left, right = page.js(f"(function () {{ var r = document.getElementById('{menu}').getBoundingClientRect(); return [r.left, r.right]; }})()")
                self.assertTrue(left >= 0 and right <= width, (width, menu, left, right))
                self.escape()


if __name__ == "__main__":
    unittest.main()
