"""The project list and the project tabs, in a real browser: picking, the limit, switching with unsent words and pictures, dots, restarts."""
import json
import time
import unittest

from browser import Browser
from picture_helpers import png
from sidebar_helpers import HOUR
from test_dashboard import CHROME
from test_dots_page import LOOK, DotTest
from test_sidebar_page import FOCUS, overlay
from test_update import UpdateTest

STILL = "!document.querySelector('.away')"
TABS = "[...document.querySelectorAll('#project-tabs button')].filter(b => !b.inert && b.offsetWidth).map(b => [b.textContent, b.getAttribute('aria-pressed')])"
ROWS = "[...document.querySelectorAll('#project-rows .pick-row')].map(b => [b.querySelector('.name').textContent, b.getAttribute('aria-checked'), b.disabled])"
NAME = "document.getElementById('pick-name').textContent"
TEXT = "document.getElementById('text').value"
THUMBS = "[...document.querySelectorAll('#pics .pic img')].map(i => i.naturalWidth)"
TOP = "document.getElementById('scroll').scrollTop"


def by_name(box, name):
    return f"[...document.querySelectorAll('#{box} button')].find(b => (b.querySelector('.name') || b.querySelector('.label')).textContent === {json.dumps(name)})"


class TabsTest(DotTest):
    def folders(self, *names, picked=(), seen=None):
        """These projects besides "project", known to baton. picked: by name; none is how it was before there were tabs. Call it before the app opens."""
        self.at = {"project": str(self.project.resolve()), **{n: str(self.other_project(n).resolve()) for n in names}}
        folder = self.home / "app"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "settings.json").write_text(json.dumps({"project": self.at["project"], "added": list(self.at.values()), "picked": [self.at[n] for n in picked],
                                                          "seen": seen or {"since": time.time() - 24 * HOUR, "jobs": {}}}))

    def go(self, name):
        """Click a project's tab, and wait until it's there."""
        self.page.js(by_name("project-tabs", name) + ".click()")
        self.arrived(name)

    def arrived(self, name):
        self.page.wait(f"{STILL} && ({by_name('project-tabs', name)} || document.body).getAttribute('aria-pressed') === 'true' && !document.getElementById('send').disabled")

    def write(self, words, box="text"):
        self.page.js(f"(function () {{ var t = document.getElementById('{box}'); t.value = {json.dumps(words)}; t.dispatchEvent(new Event('input', {{ bubbles: true }})); }})()")

    def tick(self, name):
        self.page.js(by_name("project-rows", name) + ".click()")

    def add_picture(self, width):
        self.page.paste([("image.png", "image/png", png(width, 2))])
        self.page.wait(f"{THUMBS}.indexOf({width}) >= 0")


class Picking(TabsTest):
    def test_up_to_three_and_the_rest_are_greyed_out_with_a_reason(self):
        self.folders("planner", "recipes", "garden")
        self.make_run("g", "feature: g", "needs_decision", project=self.at["garden"])
        page = self.browse()
        self.assertEqual(page.js(f"[{NAME}, {TABS}, document.getElementById('project-tabs').hidden]"), ["project", [], True])  # one: its name, as before
        self.assertEqual(page.js(f"{by_name('project-rows', 'project')}.disabled"), True)  # at least one stays
        page.js("document.getElementById('pick').click()")
        self.tick("planner")
        page.wait(TABS + ".length === 2")
        self.assertEqual(page.js(f"[{NAME}, {TABS}]"), ["Projects", [["project", "true"], ["planner", "false"]]])  # ticking doesn't switch
        self.tick("recipes")
        page.wait(TABS + ".length === 3")
        self.assertTrue(page.js("document.getElementById('projects').classList.contains('open')"))
        rows = {name: (on, off) for name, on, off in self.settled(ROWS)}
        self.assertEqual(rows, {"project": ("true", False), "planner": ("true", False), "recipes": ("true", False), "garden": ("false", True)})
        row = by_name("project-rows", "garden")
        self.assertIn("3 is the most. Untick one first.", page.js(row + ".textContent"))
        self.assertIn("1 needs you", page.js(row + ".textContent"))
        for theme in ("light", "dark"):
            self.emulate(theme, "reduce")
            self.assertEqual(page.js(f"[getComputedStyle({row}.querySelector('.name')).opacity, getComputedStyle({by_name('project-rows', 'project')}.querySelector('.name')).opacity]"), ["0.45", "1"], theme)
        self.assertEqual(page.js("document.querySelectorAll('#add-folder input').length"), 1)
        self.tick("project")  # the open one: its neighbour opens
        self.arrived("planner")
        page.wait(TABS + ".length === 2")
        self.assertEqual(page.js(TABS), [["planner", "true"], ["recipes", "false"]])
        self.assertFalse(page.js(row + ".disabled"))

    def test_add_folder_opens_it_or_says_there_is_no_room(self):
        self.folders("planner", picked=("project", "planner"))
        for name in ("recipes", "garden"):
            self.other_project(name)
        page = self.browse()
        page.js("document.getElementById('pick').click()")
        add = "document.querySelector('#add-folder .btn').click()"
        self.write(str(self.tmp / "recipes"), "folder")
        page.js(add)
        self.arrived("recipes")
        self.write(str(self.tmp / "garden"), "folder")
        page.js(add)
        page.wait("/Untick a project first/.test(document.getElementById('folder-says').textContent)")
        page.wait(ROWS + ".length === 4")
        self.assertEqual(page.js(TABS), [["project", "false"], ["planner", "false"], ["recipes", "true"]])

    def test_a_notification_from_a_project_without_room_says_so_and_you_stay(self):
        self.folders("planner", "recipes", "garden", picked=("project", "planner", "recipes"))
        self.make_chat("c1", "Mine", ago=60)
        self.make_run("g", "feature: g", "running", ago=0, project=self.at["garden"])
        page = self.browse()
        self.write("half a thought")
        page.js("window.Notification = function () { window.popped = this; this.close = function () {}; }; window.Notification.permission = 'granted'")
        state = self.home / "runs" / "g" / "state.json"
        state.write_text(json.dumps(dict(json.loads(state.read_text()), status="error")))
        page.wait("!!window.popped")
        page.js("window.popped.onclick()")
        page.wait("/garden isn't one of your 3/.test(document.getElementById('trouble-says').textContent)")
        self.arrived("project")
        self.assertEqual(self.settled(f"[{TEXT}, {TABS}[0][1], location.hash]"), ["half a thought", "true", "#chat/c1"])

    def test_by_keyboard(self):
        self.folders("planner", "recipes")
        page = self.browse()
        page.js("document.getElementById('pick').click();" + by_name("project-rows", "planner") + ".focus()")
        self.press(" ", "Space", 32, " ")
        page.wait(TABS + ".length === 2")
        self.assertEqual(page.js(FOCUS), "pick-" + self.at["planner"])  # still on the row
        page.js(by_name("project-tabs", "planner") + ".focus()")
        self.enter()
        self.arrived("planner")
        self.assertEqual(page.js(FOCUS), "tab-" + self.at["planner"])


class Switching(TabsTest):
    def talks(self):
        self.folders("planner", "recipes", picked=("project", "planner", "recipes"))
        long = [("chat", f"Line {i}\n\n" * 8) for i in range(20)]
        self.make_chat("a1", "First here", ago=60, says=long)
        self.make_chat("a2", "Second here", ago=HOUR, says=long)
        self.make_chat("b1", "First there", ago=60, says=long, project=self.at["planner"])
        self.make_chat("b2", "Second there", ago=HOUR, says=long, project=self.at["planner"])
        return self.browse("chat/a2")

    def test_the_chat_the_place_the_words_and_the_pictures_are_as_you_left_them(self):
        page = self.talks()
        page.js(TOP + " = 300")
        self.write("for the first")
        self.add_picture(3)
        self.go("planner")
        self.assertEqual(page.js(f"[location.hash, document.querySelector('#chat-head h1').textContent, {TEXT}, {THUMBS}]"), ["#chat/b1", "First there", "", []])  # its newest, at the end
        self.assertLess(page.js("(function (s) { return s.scrollHeight - s.scrollTop - s.clientHeight; })(document.getElementById('scroll'))"), 2)
        page.js("document.querySelector('[data-k=\"c-b2\"]').click()")
        page.wait(f"location.hash === '#chat/b2' && {STILL}")
        page.js(TOP + " = 450")
        self.write("for the second")
        self.add_picture(5)
        self.go("project")
        for _ in range(2):
            self.assertEqual(self.settled(f"[location.hash, document.querySelector('#chat-head h1').textContent, {TOP}, {TEXT}, {THUMBS}]"), ["#chat/a2", "Second here", 300, "for the first", [3]])
            self.go("planner")
            self.assertEqual(self.settled(f"[location.hash, document.querySelector('#chat-head h1').textContent, {TOP}, {TEXT}, {THUMBS}]"), ["#chat/b2", "Second there", 450, "for the second", [5]])
            self.go("project")

    def test_a_new_chat_is_kept_apart_in_every_project(self):
        page = self.talks()
        for n, name in enumerate(("project", "planner", "recipes")):
            if n:
                self.go(name)
            page.js("document.getElementById('new-chat').click()")
            page.wait(f"!location.hash && {STILL}")
            self.assertEqual(page.js(f"[{TEXT}, {THUMBS}]"), ["", []], name)
            self.write(f"new in {name}")
            self.add_picture(3 + n)
        for n, name in enumerate(("project", "planner", "recipes")):
            self.go(name)
            self.assertEqual(self.settled(f"[location.hash, {TEXT}, {THUMBS}]"), ["", f"new in {name}", [3 + n]])

    def test_clicking_through_them_quickly_ends_at_the_last_with_everything_in_place(self):
        page = self.talks()
        self.write("mine")
        page.js(f"{by_name('project-tabs', 'planner')}.click(); {by_name('project-tabs', 'recipes')}.click(); {by_name('project-tabs', 'planner')}.click()")
        self.arrived("planner")
        page.wait("location.hash === '#chat/b1'")
        self.assertEqual(self.settled(f"[{TABS}.map(t => t[1]), {TEXT}]"), [["false", "true", "false"], ""])
        page.js(f"{by_name('project-tabs', 'recipes')}.click(); setTimeout(function () {{ {by_name('project-tabs', 'project')}.click(); }}, 20)")
        page.wait(f"{TABS}[0][1] === 'true'")
        self.arrived("project")
        self.assertEqual(self.settled(f"[location.hash, {TEXT}]"), ["#chat/a2", "mine"])

    def test_a_message_on_its_way_arrives_in_the_project_it_was_written_in(self):
        self.scenario(chat=["Sure."])
        page = self.talks()
        page.js("document.getElementById('new-chat').click()")
        page.wait(f"!location.hash && {STILL}")
        self.write("only for the first")
        self.add_picture(3)
        page.js(f"document.getElementById('send').click(); {by_name('project-tabs', 'planner')}.click()")
        self.arrived("planner")
        self.assertEqual(page.js(f"[{TEXT}, {THUMBS}]"), ["", []])
        self.assertNotIn("only for the first", [c["title"] for c in self.get("state")["chats"]])
        self.go("project")
        self.assertIn("only for the first", [c["title"] for c in self.get("state")["chats"]])
        self.assertEqual(page.js(f"[{TEXT}, {THUMBS}, document.getElementById('trouble').classList.contains('on')]"), ["", [], False])

    def test_a_half_written_answer_to_a_decision_stays_too(self):
        self.folders("planner", picked=("project", "planner"))
        self.make_chat("a1", "Here", ago=60, says=[("decisions", {"items": [{"id": "d1", "question": "Which color?", "options": ["Blue", "Red"], "answer": None}]})])
        page = self.browse()
        page.wait("document.querySelectorAll('#messages fieldset input').length === 3")
        page.js("document.querySelectorAll('#messages fieldset input')[1].click(); (function (own) { own.value = 'Red, but dar'; own.dispatchEvent(new Event('input', { bubbles: true })); })(document.querySelectorAll('#messages fieldset input')[2])")
        self.go("planner")
        self.assertEqual(page.js("document.querySelectorAll('#messages fieldset').length"), 0)
        self.go("project")
        self.assertEqual(self.settled("[...document.querySelectorAll('#messages fieldset input')].map(i => i.type === 'text' ? i.value : i.checked)"), [False, True, "Red, but dar"])

    def test_unticking_keeps_what_was_not_sent_until_it_is_ticked_again(self):
        page = self.talks()
        self.write("not yet")
        self.tick("project")
        self.arrived("planner")
        page.wait(TABS + ".length === 2")
        self.assertEqual(page.js(TEXT), "")
        self.tick("project")
        page.wait(TABS + ".length === 3")
        self.go("project")
        self.assertEqual(page.js(f"[location.hash, {TEXT}]"), ["#chat/a2", "not yet"])

    def test_another_window_that_switches_takes_this_one_along_and_nothing_mixes(self):
        page = self.talks()
        self.write("mine")
        self.post("project", path=self.at["planner"])
        self.arrived("planner")
        page.wait("location.hash === '#chat/b1'")
        self.assertEqual(self.settled(f"[{TEXT}, document.getElementById('trouble').classList.contains('on')]"), ["", False])
        self.post("project", path=self.at["project"])
        self.arrived("project")
        self.assertEqual(self.settled(f"[location.hash, {TEXT}]"), ["#chat/a2", "mine"])

    def test_the_dashboard_stays_and_so_does_your_place_in_the_chat(self):
        page = self.talks()
        page.js(TOP + " = 300")
        page.js("document.querySelector('[data-tab=dashboard]').click()")
        page.wait("document.getElementById('dash').classList.contains('ready')")
        self.go("planner")
        self.assertEqual(page.js("[document.getElementById('dash-box').hidden, document.getElementById('body').hidden]"), [False, True])
        page.wait("document.getElementById('dash').classList.contains('ready')")
        self.go("project")
        page.js("document.querySelector('[data-tab=work]').click()")
        self.assertEqual(self.settled(f"[location.hash, {TOP}]"), ["#chat/a2", 300])


class Dots(TabsTest):
    def test_each_tab_shows_its_most_urgent_one_in_light_and_dark(self):
        self.folders("planner", "recipes", "garden", picked=("project", "planner", "recipes"))
        self.make_chat("here", "Here", ago=1)
        for project, name, status in (("project", "p1", "running"), ("project", "p2", "done"), ("planner", "q1", "not_finished"), ("planner", "q2", "running"), ("recipes", "r1", "done"), ("garden", "g1", "needs_decision")):
            self.make_run(name, f"feature: {name}", status, ago=0 if status == "running" else HOUR, project=self.at[project])
        self.make_chat("r", "Recipe", ago=60, jobs=["r1"], project=self.at["recipes"])
        page = self.browse()

        def tab(name):
            return f"{LOOK}({by_name('project-tabs', name)}.querySelector('.dot'))"
        other = f"{LOOK}(document.querySelector('#pick-other .dot'))"
        colors = {"light": ["rgb(79, 109, 138)", "rgb(251, 179, 21)", "rgb(31, 157, 58)"], "dark": ["rgb(110, 140, 168)", "rgb(251, 179, 21)", "rgb(83, 197, 86)"]}
        chosen = {"light": "rgb(230, 236, 241)", "dark": "rgb(38, 49, 59)"}
        for theme in ("light", "dark"):
            self.emulate(theme, "reduce")
            got = [page.js(tab(n)) for n in ("project", "planner", "recipes")]
            self.assertEqual([(d["is"], d["says"]) for d in got], [("live", "1 active"), ("asks", "1 needs you, 1 active"), ("new", "Finished, not opened yet")])
            self.assertEqual([d["color"] for d in got], colors[theme])
            self.assertEqual((page.js(other)["is"], page.js(other)["says"], page.js(other)["color"]), ("asks", "garden needs you", "rgb(251, 179, 21)"))
            self.assertEqual(page.js(f"[{by_name('project-tabs', 'project')}, document.querySelector('[data-tab=work]')].map(b => getComputedStyle(b).backgroundColor)"), [chosen[theme]] * 2)
        self.assertNotIn("other project", page.js("document.getElementById('top').textContent"))
        self.go("recipes")  # its newest chat opens, with the finished job in it
        page.wait(f"{tab('recipes')} === null")

    def test_with_one_picked_its_name_and_only_a_dot_for_what_needs_you_elsewhere(self):
        self.folders("planner", "recipes")
        self.make_run("q1", "feature: q", "running", ago=0, project=self.at["planner"])
        page = self.browse()
        self.assertEqual(self.settled(f"[{NAME}, document.querySelectorAll('#pick .dot').length]"), ["project", 0])  # something runs there, but that needs nothing from you
        self.make_run("r1", "feature: r", "error", project=self.at["recipes"])
        page.wait("document.querySelectorAll('#pick-other .dot.asks').length === 1")
        self.assertEqual(page.js("document.getElementById('pick').title"), "recipes needs you")


class Staying(TabsTest):
    def test_the_picks_their_order_and_the_open_one_are_there_after_a_restart(self):
        self.folders("planner", "recipes")
        page = self.browse()
        for n, name in enumerate(("recipes", "planner"), 2):
            self.tick(name)
            page.wait(f"{TABS}.length === {n}")
        self.go("recipes")
        page.close()
        self.page = None
        self.close_app()
        page = self.browse()
        self.assertEqual(self.settled(TABS), [["project", "false"], ["recipes", "true"], ["planner", "false"]])


class Fitting(TabsTest):
    def test_three_long_names_fit_beside_the_window_buttons_at_every_width(self):
        self.folders("a-project-with-quite-a-long-name", "another-project-with-a-long-name", picked=("project", "a-project-with-quite-a-long-name", "another-project-with-a-long-name"))
        for name in ("project", "a-project-with-quite-a-long-name", "another-project-with-a-long-name"):
            self.make_run("r-" + name, "feature: x", "needs_decision", project=self.at[name])
        page = self.browse()
        boxes = ("[...document.querySelectorAll('#top > *, #project-tabs button, #tabs button')].filter(e => e.offsetWidth && !e.classList.contains('gap')).map(e => { var r = e.getBoundingClientRect(); return [e.id || e.textContent || e.className, r.left, r.right, r.top, r.bottom]; })")
        for bar in (False, True):
            if bar:
                page.js(overlay())
            for width in (1200, 1000, 900, 800, 500):
                self.size(width)
                time.sleep(0.3)
                got = page.js(boxes)
                for name, left, right, _, _ in got:
                    self.assertGreaterEqual(left, 80 if bar else 0, (bar, width, name))
                    self.assertLessEqual(right, width - (116 if bar else 0) + 0.5, (bar, width, name))
                narrowest = page.js("Math.min(...[...document.querySelectorAll('#project-tabs .label')].map(e => e.offsetWidth))")
                self.assertGreaterEqual(narrowest, 40, (bar, width))  # some of the name is always there to read
                self.assertTrue(page.js("(function (b) { return b[0].getBoundingClientRect().top === b[1].getBoundingClientRect().top; })(document.querySelectorAll('#tabs button'))"), (bar, width))  # Chats and Dashboard side by side
                whole = page.js("[...document.querySelectorAll('#top > :not(.gap), #usage .plan')].filter(e => e.offsetWidth && !e.querySelector('.plan')).map(e => { var r = e.getBoundingClientRect(); return [e.id || e.textContent || e.className, r.left, r.right, r.top, r.bottom]; })")
                for n, a in enumerate(whole):  # beside or above each other, never over
                    for b in whole[n + 1:]:
                        self.assertTrue(a[2] <= b[1] + 0.5 or b[2] <= a[1] + 0.5 or a[4] <= b[3] + 0.5 or b[4] <= a[3] + 0.5, (bar, width, a, b))


class TopBar(TabsTest):
    LONG = ("a-project-with-quite-a-long-name", "another-project-with-a-long-name")
    # What's in it, as you read it: line by line, and from the left. [name, left, right, line]
    ITEMS = ("(function () { var all = [...document.querySelectorAll('#top > :not(.gap)')].filter(e => e.offsetWidth).map(e => { var r = e.getBoundingClientRect(); return [e.id || e.querySelector('button').id, r.left, r.right, r.top + r.height / 2]; }), y = -99, n = 0;"
             " all.sort((a, b) => a[3] - b[3]).forEach(i => { if (i[3] - y > 8) { n++; y = i[3]; } i[3] = n; }); return all.sort((a, b) => a[3] - b[3] || a[1] - b[1]); })()")
    NAMES = "[...document.querySelectorAll('#project-tabs .label')].map(e => e.offsetWidth)"
    BARS = "[...document.querySelectorAll('#usage .meter')].filter(e => e.offsetWidth).length"

    def look(self, bar, width):
        self.size(width)
        time.sleep(0.2)
        items = self.page.js(self.ITEMS)
        for name, left, right, _ in items:
            self.assertGreaterEqual(left, 80 if bar else 0, (bar, width, name))  # clear of the window's own buttons
            self.assertLessEqual(right, width - (116 if bar else 0) + 0.5, (bar, width, name))
        return items

    def ordered(self, tabs):
        logo = "(function (i) { return [i.offsetWidth > 0, i.currentSrc.split('/').pop(), i.naturalWidth > 0]; })(document.querySelector('#logo img'))"
        for bar in (False, True):
            if bar:
                self.page.js(overlay())
            for theme in ("light", "dark"):
                self.emulate(theme, "reduce")
                for width in (1600, 1200, 900, 700, 500):
                    items = self.look(bar, width)
                    wants = ["logo"] * bar + ["project-tabs"] * tabs + ["pick", "tabs"] + ["show-list"] * (width <= 760) + ["usage"]
                    self.assertEqual([i[0] for i in items], wants, (bar, theme, width))
                    edge = 80 + 12 if bar else 16 if width > 760 else 12
                    self.assertEqual((items[0][1], items[0][3]), (edge, 1), (bar, theme, width))  # the first is at the left edge
                    self.assertAlmostEqual(items[-1][2], width - (116 + 12 if bar else edge), delta=1)  # plan usage at the right one
                    if width == 1600:
                        self.assertEqual({i[3] for i in items}, {1})
                shown, file, loads = self.page.js(logo)
                self.assertEqual(shown, bar)
                if bar:
                    self.assertEqual((file, loads), (f"baton-logo-{theme}-slate.svg", True))
                self.assertNotIn("baton", self.page.js("[...document.querySelectorAll('#top > *')].map(e => e.innerText || '').join(' ').toLowerCase()"))

    def test_the_order_with_one_project(self):
        self.folders("planner")
        self.make_usage()
        self.browse()
        self.ordered(False)

    def test_the_order_with_three(self):
        self.folders(*self.LONG, picked=("project", *self.LONG))
        self.make_usage()
        self.browse()
        self.ordered(True)

    def test_the_names_get_shorter_before_anything_else_gives_way(self):
        self.folders(*self.LONG, picked=("project", *self.LONG))
        self.make_usage()
        page = self.browse()
        for bar, narrower in ((False, 1100), (True, 1270)):
            if bar:
                page.js(overlay())
            self.look(bar, 1600)
            short, *whole = page.js(self.NAMES)
            items = self.look(bar, narrower)
            got = page.js(self.NAMES)
            self.assertEqual(got[0], short, bar)  # the longest give way, a short one stays whole
            for now, before in zip(got[1:], whole):
                self.assertTrue(40 <= now < before - 30, (bar, got, whole))
            self.assertEqual(({i[3] for i in items}, page.js(self.BARS)), ({1}, 5), bar)  # still one line, with the bars of each plan: two each for Claude and Codex, one for Qwen

    def test_one_long_name_gets_shorter_too(self):
        self.folders(self.LONG[0])
        self.make_usage()
        page = self.browse()
        page.js("fetch('api/project', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: " + json.dumps(self.at[self.LONG[0]]) + " }) })")
        page.wait(TABS + ".length === 2")
        self.tick("project")
        page.wait(f"{NAME} === {json.dumps(self.LONG[0])} && document.getElementById('project-tabs').hidden")
        page.js(overlay())
        name = "document.getElementById('pick-name').offsetWidth"
        self.look(True, 1200)
        whole = page.js(name)
        items = self.look(True, 890)
        self.assertEqual({i[3] for i in items}, {1})
        self.assertTrue(40 <= page.js(name) < whole - 30, (page.js(name), whole))

    def test_the_project_list_opens_below_its_button_and_inside_the_window(self):
        self.folders(*self.LONG, picked=("project", *self.LONG))
        page = self.browse()
        page.js("document.getElementById('pick').click()")
        for bar in (False, True):
            if bar:
                page.js(overlay())
            for width in (1600, 1000, 800, 500, 340):
                self.size(width)  # also when it's open already
                time.sleep(0.3)
                left, right, top, button = page.js("(function (m, b) { return [m.left, m.right, m.top, b.bottom]; })(document.getElementById('projects').getBoundingClientRect(), document.getElementById('pick').getBoundingClientRect())")
                self.assertTrue(left >= 0 and right <= width and 0 < top - button < 12, (bar, width, left, right, top, button))


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class AnUpdate(TabsTest, UpdateTest):
    def test_what_was_not_sent_in_any_tab_is_there_after_the_page_reloads(self):
        self.folders("planner", picked=("project", "planner"))
        long = [("chat", f"Line {i}\n\n" * 8) for i in range(20)]
        self.make_chat("a1", "Here", ago=60, says=long)
        self.make_chat("b1", "There", ago=60, says=long, project=self.at["planner"])
        self.open_app()
        self.page = page = Browser(CHROME, self.tmp / "chrome", self.link())
        page.wait(STILL)
        page.js(TOP + " = 300")
        self.write("for the first")
        self.add_picture(3)
        self.go("planner")
        page.js("document.getElementById('new-chat').click()")
        page.wait(f"!location.hash && {STILL}")
        self.write("new in planner")
        self.add_picture(5)
        old = page.js("document.body.getAttribute('data-code')")
        self.change("app.html", "\n<!-- changed -->\n")
        page.wait("/Update ready/.test(document.getElementById('update-says').textContent)")
        page.js("document.getElementById('restart').click()")
        page.wait(f"document.readyState === 'complete' && document.body.getAttribute('data-code') !== '{old}' && {STILL}", 25)
        page.wait(f"JSON.stringify([location.hash, {TEXT}, {THUMBS}]) === '[\"\",\"new in planner\",[5]]'")
        self.go("project")
        page.wait(f"JSON.stringify({THUMBS}) === '[3]'")
        self.assertEqual(page.js(f"[location.hash, {TEXT}, {TOP}]"), ["#chat/a1", "for the first", 300])


del DotTest, UpdateTest

if __name__ == "__main__":
    unittest.main()
