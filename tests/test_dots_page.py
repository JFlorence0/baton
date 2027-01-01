"""The status dots and the job count in the sidebar, in a real browser."""
import json
import time
import unittest

from browser import Browser
from sidebar_helpers import HOUR
from test_dashboard import CHROME
from test_sidebar_page import FOCUS, SidebarTest, key

LOOK = ("(function (d) { if (!d) return null; var s = getComputedStyle(d), a = d.getAnimations()[0]; return { is: d.className.replace('dot ', ''), says: d.getAttribute('aria-label'), title: d.title, role: d.getAttribute('role'),"
        " color: s.backgroundColor, size: s.width, mark: getComputedStyle(d, '::after').content, pulse: a ? a.animationName : null }; })")


def dot(name):
    return f"{LOOK}(({key(name)} || document).querySelector('.state .dot'))"


class DotTest(SidebarTest):
    def begun(self):
        """As if baton has kept what you open for a day. Call it before the app opens."""
        folder = self.home / "app"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "settings.json").write_text(json.dumps({"project": str(self.project.resolve()), "added": [str(self.project.resolve())], "seen": {"since": time.time() - 24 * HOUR, "jobs": {}}}))

    def emulate(self, theme="light", motion="no-preference"):
        self.page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}, {"name": "prefers-reduced-motion", "value": motion}])

    def everything(self):
        """A chat for each dot. "Here" is the newest, so the page opens that one."""
        self.begun()
        self.make_chat("here", "Here", ago=1)
        for n, (name, status, ago, more) in enumerate((("asks", "needs_decision", HOUR, {}), ("fails", "not_finished", HOUR, {}), ("runs", "running", 0, {}), ("fresh", "done", 60, {}), ("solid", "done", HOUR, {}),
                                                       ("old", "done", 48 * HOUR, {}), ("stops", "stopped", HOUR, {}), ("let-go", "error", HOUR, {"dismissed": True}))):
            self.make_run(name, f"feature: {name}", status, ago=ago, **more)
            self.make_chat("c-" + name, name, ago=60 + n, jobs=[name])
        page = self.browse()
        page.js(key("more") + ".click()")
        page.js("document.querySelectorAll('#list .jobs-of[aria-expanded=\"false\"]').forEach(b => b.click())")
        page.wait("!!" + key("j-let-go"))
        return page


class Looks(DotTest):
    def test_every_dot_in_light_and_dark(self):
        page = self.everything()
        wants = {  # name: (its job's dot, its words, pulse, its chat's dot)
            "asks": ("asks", "Needs you: waiting for your answer", "asks", "asks"), "fails": ("asks", "Needs you: not finished", "asks", "asks"), "runs": ("live", "Running", "live", "live"),
            "fresh": ("new fresh", "Finished, not opened yet", "fresh", "new fresh"), "solid": ("new", "Finished, not opened yet", None, "new"),
            "old": ("seen", "Finished", None, None), "stops": ("off", "Stopped", None, None), "let-go": ("off", "Dismissed: error", None, None)}
        color = {"light": {"asks": "rgb(251, 179, 21)", "live": "rgb(79, 109, 138)", "new": "rgb(31, 157, 58)"}, "dark": {"asks": "rgb(251, 179, 21)", "live": "rgb(110, 140, 168)", "new": "rgb(83, 197, 86)"}}
        for theme in ("light", "dark"):
            self.emulate(theme, "reduce")  # so that the colors stand still
            for name, (kind, words, _, chat) in wants.items():
                got = page.js(dot("j-" + name))
                self.assertEqual((got["is"], got["says"], got["title"], got["role"], got["pulse"]), (kind, words, words, "img", None), name)  # with Reduce Motion on, all are solid
                self.assertEqual("!" in got["mark"], kind == "asks", name)
                self.assertEqual(got["size"], {"asks": "12px", "seen": "6px", "off": "6px"}.get(kind, "8px"))
                if kind.split()[0] in color[theme]:
                    self.assertEqual(got["color"], color[theme][kind.split()[0]], (theme, name))
                self.assertEqual((page.js(dot("c-c-" + name)) or {"is": None})["is"], chat, name)
        self.emulate("light")
        for name, (_, _, pulse, _) in wants.items():
            self.assertEqual(page.js(dot("j-" + name))["pulse"], pulse, name)

    def test_they_pulse_in_time_with_each_other_also_when_drawn_later(self):
        page = self.everything()
        phases = "[...document.querySelectorAll('#list .dot')].flatMap(d => d.getAnimations()).filter(a => a.animationName).map(a => ((a.currentTime - a.effect.getTiming().delay) % 2000 + 2000) % 2000)"
        for again in range(2):
            page.wait("[...document.querySelectorAll('#list .dot')].flatMap(d => d.getAnimations()).every(a => !a.pending)")  # one just drawn begins with the next frame
            got = page.js(phases)
            self.assertGreaterEqual(len(got), 8)
            for phase in got:
                apart = abs(phase - got[0]) % 2000
                self.assertLess(min(apart, 2000 - apart), 40, got)
            time.sleep(0.7)
            page.js(f"{key('jobs-c-runs')}.click(); {key('jobs-c-runs')}.click()")

    def test_the_pulse_ends_ten_minutes_after_it_finished(self):
        self.begun()
        self.make_chat("here", "Here", ago=1)
        self.make_run("a", "feature: a", ago=594)
        self.make_chat("c1", "One", ago=60, jobs=["a"])
        page = self.browse()
        self.assertEqual(page.js(dot("c-c1"))["is"], "new fresh")
        page.wait(f"({dot('c-c1')}).is === 'new'")


class Order(DotTest):
    def test_a_chat_shows_the_most_urgent_and_says_them_all(self):
        self.begun()
        self.make_chat("here", "Here", ago=1)
        for name, status in (("asks", "error"), ("runs", "running"), ("fresh", "done")):
            self.make_run(name, f"feature: {name}", status, ago=0 if status == "running" else 60)
        for n, jobs in enumerate((["fresh", "runs", "asks"], ["asks", "fresh"], ["fresh", "runs"], ["fresh"])):
            self.make_chat(f"c{n}", f"Chat {n}", ago=60 + n, jobs=jobs)
        self.make_chat("c4", "Nothing", ago=70)
        page = self.browse()
        got = [page.js(dot(f"c-c{n}")) for n in range(4)]
        self.assertEqual([(d["is"], d["says"]) for d in got], [("asks", "1 needs you, 1 active, 1 job finished, not opened yet"), ("asks", "1 needs you, 1 job finished, not opened yet"),
                                                                ("live", "1 active, 1 job finished, not opened yet"), ("new fresh", "1 job finished, not opened yet")])
        page.js(key("all-chats") + ".click()")
        page.wait("!document.getElementById('all').hidden && !document.querySelector('#all.away')")
        self.assertEqual([page.js(dot(f"a-c{n}"))["is"] for n in range(4)], ["asks", "asks", "live", "new fresh"])  # the same there
        self.assertIsNone(page.js(dot("a-c4")))


class Opened(DotTest):
    def seen(self):
        return sorted(json.loads((self.home / "app" / "settings.json").read_text())["seen"]["jobs"])

    def test_opening_the_chat_marks_its_jobs_and_a_restart_keeps_that(self):
        self.begun()
        self.make_chat("here", "Here", ago=1)
        for name in ("a", "b", "other"):
            self.make_run(name, f"feature: {name}", ago=60)
        self.make_chat("c1", "One", ago=60, jobs=["a", "b"])
        self.make_chat("c2", "Two", ago=61, jobs=["other"])
        page = self.browse()
        page.js(key("jobs-c1") + ".click()")
        self.assertEqual(self.settled(f"[{dot('c-c1')}.is, {dot('j-a')}.is, {dot('c-c2')}.is]"), ["new fresh"] * 3)  # looking at the list isn't opening
        self.assertEqual(self.seen(), [])
        page.js(key("c-c1") + ".click()")
        page.wait(f"{dot('c-c1')} === null")
        self.assertEqual(page.js(f"[{dot('j-a')}.is, {dot('j-b')}.is, {dot('c-c2')}.is]"), ["seen", "seen", "new fresh"])
        self.assertEqual(self.seen(), ["a", "b"])
        page.close()
        self.page = None
        self.close_app()
        page = self.browse("chat/here")
        page.js(key("jobs-c1") + ".click()")
        self.assertEqual(page.js(f"[{dot('c-c1')}, {dot('j-a')}.is, {dot('c-c2')}.is]"), [None, "seen", "new fresh"])

    def test_a_job_from_elsewhere_is_opened_on_its_own_page(self):
        self.begun()
        self.make_chat("here", "Here", ago=1)
        self.make_run("a", "feature: a", ago=60)
        page = self.browse()
        row = f"{LOOK}({key('done')}.parentNode.querySelector('.dot'))"
        self.assertEqual((page.js(row)["is"], page.js(row)["says"]), ("new fresh", "Finished, not opened yet"))
        page.js(key("done") + ".click()")
        page.wait("!!" + key("d-a"))
        self.assertEqual(page.js(dot("d-a"))["is"], "new fresh")
        page.js(key("d-a") + ".click()")
        page.wait(f"{dot('d-a')}.is === 'seen' && {row} === null")
        self.assertEqual(self.seen(), ["a"])

    def test_not_while_the_page_is_hidden_or_shows_the_dashboard(self):
        self.begun()
        self.make_run("a", "feature: a", ago=60)
        self.make_chat("c1", "One", ago=60, jobs=["a"])
        self.open_app()
        hide = "window.gone = true; Object.defineProperty(document, 'hidden', { get: function () { return window.gone; } });"
        self.page = Browser(CHROME, self.tmp / "chrome", self.link("chat/c1"), hide)
        self.page.wait("!!" + key("c-c1"))
        self.assertEqual(self.settled(f"{dot('c-c1')}.is"), "new fresh")
        self.page.js("document.querySelector('[data-tab=dashboard]').click(); window.gone = false")
        time.sleep(3)
        self.assertEqual(self.seen(), [])
        self.page.js("document.querySelector('[data-tab=work]').click()")
        self.page.wait(f"{dot('c-c1')} === null")


class Rows(DotTest):
    def test_a_job_is_its_title_and_one_line(self):
        self.begun()
        self.make_run("done", "feature: done", ago=48 * HOUR)
        self.make_run("runs", "feature: runs", "running", ago=0)
        self.make_chat("c1", "One", jobs=["done", "runs"])
        page = self.browse()
        lines = page.js("['runs', 'done'].map(j => [...document.querySelector('[data-k=\"j-' + j + '\"]').children].map(e => e.textContent))")
        self.assertRegex(json.dumps(lines), r'^\[\["feature: runs", "Sending the job to Claude \(sonnet\) \\u00b7 \d+m \d+s"\], \["feature: done", "sonnet medium \\u00b7 \w{3} \d\d \w{3}"\]\]$')
        self.assertEqual(page.js("[document.querySelectorAll('.caret').length, /[▸✓]/.test(document.getElementById('list').textContent)]"), [0, False])

    def test_the_count_opens_and_closes_by_keyboard_and_says_so(self):
        self.make_run("a", "feature: a")
        self.make_run("b", "feature: b")
        self.make_chat("here", "Here", ago=1)
        self.make_chat("c1", "One", jobs=["a", "b"])
        page = self.browse()
        count = key("jobs-c1")
        state = f"[{count}.textContent, {count}.getAttribute('aria-label'), {count}.getAttribute('aria-expanded'), {count}.title, !!{key('j-a')} && !!{key('j-b')}]"
        self.assertEqual(page.js(state), ["2 jobs", "2 jobs in One", "false", "Show the jobs", False])
        self.assertFalse(page.js(f"!!{key('jobs-here')}"))  # no jobs, no button
        page.js(key("c-c1") + ".focus()")
        self.tab()
        self.assertEqual(page.js(FOCUS), "jobs-c1")
        self.enter()
        self.assertEqual(self.settled(state), ["2 jobs", "2 jobs in One", "true", "Hide the jobs", True])
        self.assertEqual(page.js(f"[{FOCUS}, location.hash]"), ["jobs-c1", "#chat/here"])  # the chat isn't opened by it
        self.press(" ", "Space", 32, " ")
        page.wait(f"!{key('j-a')} && {count}.getAttribute('aria-expanded') === 'false'")
        inside = f"(function () {{ var b = {count}.getBoundingClientRect(), r = {key('c-c1')}.getBoundingClientRect(), t = {key('c-c1')}.querySelector('.title').getBoundingClientRect(); return b.right <= r.right && b.bottom <= r.bottom && b.top >= t.bottom - 1; }})()"
        self.assertTrue(page.js(inside))


if __name__ == "__main__":
    unittest.main()
