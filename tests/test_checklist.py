"""The checklist on top of a chat: the chat model writes its parts, baton says how each one stands, and only you can tick or remove one."""
import json
import time
import unittest

from app_helpers import wait_for
from test_card_page import PageTest
from test_cards import DONE, ENDS, FAIL, LIST, PASS, CardTest
from test_dashboard import CHROME


def block(title, *parts):
    return "```baton-parts\n" + json.dumps({"title": title, "parts": [{"name": p} if isinstance(p, str) else p for p in parts]}) + "\n```\n"


def job(task, touches, part=None):
    return "```baton-job\n" + json.dumps(dict({"task": "job " + task, "touches": touches}, **({"part": part} if part else {}))) + "\n```\n"


OK = {"do": "ok", "script": [["tasks", DONE], ["edit", "old.txt", "one\n"], PASS], "answer": ENDS}
BAD = {"do": "ok", "script": [["edit", "b.txt", "1\n2\n"], FAIL], "answer": ENDS}


class ListTest(CardTest):
    chat = None

    def scenario(self, **steps):
        super().scenario(**dict({"codex": ["sort:feature"]}, **steps))

    def says(self, text):
        """You send something, and the pretend chat model answers with the next of its replies."""
        if not self.app:
            self.open_app()
        self.chat = self.post("chat/send", chat=self.chat, text=text)["chat"]
        wait_for(lambda: not self.shown()["busy"], what="the answer")
        return self.parts()

    def shown(self):
        return self.get("chat?id=" + self.chat)

    def parts(self):
        got = self.shown()["parts"]
        return got and [(p["id"], p["name"], p["state"], p["note"]) for p in got["parts"]]

    def until(self, *states):
        wait_for(lambda: [p[2] for p in self.parts()] == list(states), what=f"{states}, not {self.parts()}")

    def press(self, n, what, want=200):
        return self.post("chat/part", want=want, chat=self.chat, part=self.shown()["parts"]["parts"][n]["key"], do=what)

    def notes(self):
        return [m["text"] for m in self.shown()["messages"] if m["kind"] == "note"]


class Parts(ListTest):
    def test_each_part_is_what_its_job_became(self):
        self.scenario(chat=["Two jobs.\n" + block("Refactor", "guest code", "Part 2: invite code", "reminders") + job("one", ["old.txt"], "guest code") + job("two", ["b.txt"], "p2"), "All of it is done! p3 is finished."],
                      claude=[{"by": {"job one": OK, "job two": BAD}}])
        self.says("refactor it")
        self.until("done", "failed", "open")
        self.assertEqual([p[1] for p in self.parts()], ["guest code", "invite code", "reminders"])
        self.assertEqual(self.parts()[1][3], "2 tests failed")
        [a, b, _] = self.shown()["parts"]["parts"]
        self.assertEqual((a["files"], a["added"], a["removed"], b["files"], b["added"]), (1, 0, 2, 1, 2))
        self.assertNotIn("baton-parts", json.dumps(self.shown()["messages"]))
        self.says("and now?")  # what the chat says about a part changes nothing, and it's told how they stand
        self.until("done", "failed", "open")
        self.assertIn("p2: invite code [failed: 2 tests failed]\np3: reminders [not started]", self.calls("chat")[-1]["prompt"])

    def test_a_part_whose_job_left_a_test_to_check_is_done(self):
        self.scenario(chat=[block("Work", "a", "b") + job("two", ["b.txt"], "p1")], claude=[dict(BAD, answer=ENDS + "\nALREADY_FAILING: tests/test_git.py")])
        self.says("go")
        self.until("done", "open")
        self.assertEqual(self.parts()[0][3], "check a test")

    def test_a_small_request_gets_none(self):
        self.scenario(chat=["On it.\n" + block("Fix", "the typo") + job("one", ["old.txt"])], claude=[OK])
        self.assertIsNone(self.says("fix the typo"))
        self.assertEqual(self.notes(), [])

    def test_the_chat_can_add_and_rename_but_not_remove(self):
        self.scenario(chat=[block("Work", "a", "b") + job("two", ["b.txt"], "p2"), block("Work", {"id": "p1", "name": "a, renamed"}, "c"), block("Work", {"id": "p1", "name": "x", "done": True}), block("Work", {"id": "p9", "name": "ghost"}, {"id": "p1", "name": "a"})],
                      claude=[BAD])
        self.says("go")
        self.until("open", "failed")
        self.assertEqual([p[:2] for p in self.says("more")], [("p1", "a, renamed"), ("p2", "b"), ("p3", "c")])
        self.assertEqual(self.parts()[1][2], "failed")
        self.assertEqual(len(self.says("mark it")), 3)
        self.assertIn("doesn't accept", self.notes()[-1])
        self.assertEqual([p[1] for p in self.says("ghost")], ["a", "b", "c"])

    def test_you_can_tick_untick_and_remove(self):
        self.scenario(chat=[block("Work", "a", "b", "c") + job("two", ["b.txt"], "p2"), job("two again", ["b.txt"], "p2"), "Fine."], claude=[BAD, OK])
        self.says("go")
        self.until("open", "failed", "open")
        self.press(1, "tick")
        self.press(0, "tick")
        self.press(0, "untick")
        self.press(2, "remove")
        self.assertEqual(self.parts(), [("p1", "a", "open", "unticked by you"), ("p2", "b", "done", "ticked by you")])
        self.press(0, "erase", want=400)
        self.says("again")  # a new job for a part you ticked: it counts again
        self.until("open", "done")
        self.assertEqual(self.parts()[1][3], "")
        self.says("ok")
        self.assertIn("Removed by the person, so don't add them again: c", self.calls("chat")[-1]["prompt"])

    def test_it_survives_a_restart_and_another_chat_model(self):
        self.scenario(chat=[block("Work", "a", "b") + job("one", ["old.txt"], "p1"), "limit", "Carrying on."], claude=[OK])
        self.says("go")
        self.until("done", "open")
        self.close_app()
        self.open_app()
        self.assertEqual([p[2] for p in self.parts()], ["done", "open"])
        self.says("next")
        self.assertIn("p1: a [done]\np2: b [not started]", self.calls("chat")[-1]["prompt"])
        self.assertIn("carries on from here", " ".join(self.notes()))
        self.assertEqual([p[2] for p in self.parts()], ["done", "open"])

    def test_trying_the_same_job_again(self):
        self.scenario(chat=[block("Work", "a", "b") + job("two", ["b.txt"], "p1")], claude=[BAD, dict(OK, script=[["until", "go"], PASS])])
        self.says("go")
        self.until("failed", "open")
        self.post("job/retry", job=self.shown()["parts"]["parts"][0]["job"])
        self.until("working", "open")
        (self.fake / "go").write_text("")
        self.until("done", "open")

    def test_jobs_side_by_side_all_count(self):
        self.scenario(chat=[block("Work", "a", "b") + job("x", ["b.txt"], "p1") + job("y", ["old.txt"], "p1")], claude=[{"by": {"job x": dict(BAD, seconds=1), "job y": dict(OK, seconds=1)}}])
        self.says("go")
        self.until("failed", "open")

    def test_a_job_that_never_started_and_a_part_that_isnt_there(self):
        self.scenario(chat=[block("Work", "a", "b") + job("publish the recipe photos", ["old.txt"], "p1"), job("two", ["b.txt"], "p7")], codex=["judge:asks", "sort:feature"], claude=[OK])
        self.says("go")
        self.until("failed", "open")
        self.assertEqual(self.parts()[0][3], "refused")
        self.says("and two")
        self.until("failed", "open")
        self.assertIn("“p7”, which isn't on the checklist", " ".join(self.notes()))

    def test_new_work_gets_a_new_list_once_the_old_one_is_done(self):
        self.scenario(chat=[block("Work", "a", "b"), block("Other", "c", "d"), block("Third", "e", "f")])
        self.says("go")
        self.assertEqual([p[1] for p in self.says("and")], ["a", "b", "c", "d"])
        for n in range(4):
            self.press(n, "tick")
        self.assertEqual(self.says("next"), [("p1", "e", "open", ""), ("p2", "f", "open", "")])


@unittest.skipUnless(CHROME, "needs Google Chrome")
class OnThePage(PageTest, ListTest):
    def test_mark_part_done_from_the_checklist_and_dismissed_job(self):
        self.scenario(chat=[block("Work", "a", "b") + job("two", ["b.txt"], "p2")], claude=[BAD])
        self.says("go")
        self.until("open", "failed")
        failed = self.shown()["parts"]["parts"][1]["job"]
        self.look("chat/" + self.chat)
        self.click("Mark part done", "#parts .part:nth-child(2)")
        self.page.wait("document.querySelector('#parts').innerText.includes('ticked by you')")
        self.page.js("document.querySelector('[data-k=\"tick-1/p2\"]').click()")
        self.page.wait("document.querySelector('#parts').innerText.includes('unticked by you')")
        self.page.js(f"document.querySelector('[data-k=\"need-{failed}\"]').click()")
        self.page.wait(f"document.querySelector('#job [data-k=\"b-retry-{failed}\"]')?.nextElementSibling?.textContent === 'Mark part done'")
        self.click("Dismiss", "#job")
        self.page.wait(f"!document.querySelector('[data-k=\"need-{failed}\"]')")
        self.page.js(f"document.querySelector('[data-k=\"c-{self.chat}\"]').click()")
        self.page.wait("document.querySelector('#parts .part') !== null")
        self.page.js(f"if (!document.querySelector('[data-k=\"j-{failed}\"]')) document.querySelector('[data-k=\"jobs-{self.chat}\"]').click()")
        self.page.js(f"document.querySelector('[data-k=\"j-{failed}\"]').click()")
        self.click("Mark part done", "#job")
        self.page.wait("document.querySelector('#job .jc-links').innerText.includes('You marked this part done')")
        self.assertIn("Failed tests", self.text("#job"))
        self.assertEqual(self.parts()[1][2:], ("done", "ticked by you"))

    def test_the_list_on_top_of_its_chat(self):
        evil = "<img src=x onerror=alert(1)>"
        self.scenario(chat=[block("Refactor", "a", evil, "c") + job("one", ["old.txt"], "p1") + job("two", ["b.txt"], "p2")], claude=[{"by": {"job one": OK, "job two": BAD}}])
        self.says("go")
        wait_for(lambda: sorted(p[2] for p in self.parts()) == ["done", "failed", "open"])
        self.look("chat/" + self.chat)
        said = self.text("#parts")
        for words in ("Refactor", "1 of 3 done", evil, "2 tests failed", "Not started", "Open job"):
            self.assertIn(words, said)
        self.page.js("document.querySelector('#scroll').scrollTop = 1e6; 1")
        self.assertTrue(self.page.js("Math.abs(document.querySelector('#parts').getBoundingClientRect().top - document.querySelector('#scroll').getBoundingClientRect().top) < 2"))
        self.page.js("document.querySelector('.parts-fold').click(); 1")
        self.page.wait("!document.querySelector('#parts .part')")
        self.look("chat/" + self.chat)  # still folded after a reload
        self.assertFalse(self.page.js("!!document.querySelector('#parts .part')"))
        self.page.js("document.querySelector('.parts-fold').click(); 1")
        self.page.wait("document.querySelectorAll('#parts .tick').length === 3")
        self.page.js("document.querySelectorAll('#parts .tick')[2].click(); 1")
        self.page.wait("document.querySelector('#parts').innerText.includes('ticked by you')")
        self.page.js("document.querySelectorAll('#parts .drop')[2].click(); 1")
        self.page.wait("document.querySelectorAll('#parts .part').length === 2")
        self.page.do("Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=1, mobile=False)
        self.page.wait("document.querySelector('#scroll').scrollWidth <= innerWidth && document.querySelector('#parts .jc').scrollWidth <= document.querySelector('#parts .jc').clientWidth")

    PULSES = "[...document.querySelectorAll('#scroll .jc .dot, #scroll .jc-bar .now')]"
    WATCH = """window.seen = []; (function frame() {
      var at = document.timeline.currentTime % 2000 / 2000;
      """ + PULSES + """.forEach(function (e) {
        var a = e.getAnimations().find(function (a) { return a.animationName === 'live'; }), off = a ? Math.abs(a.effect.getComputedTiming().progress - at) : 1, clear = 1;
        for (var up = e; up; up = up.parentElement) clear *= getComputedStyle(up).opacity;
        seen.push([Math.min(off, 1 - off), clear]);
      });
      window.going = requestAnimationFrame(frame);
    })(); 1"""

    def test_only_the_active_step_pulses_and_a_refresh_leaves_it_in_time(self):
        steps = [["tasks", LIST.format("x", " ", " ")], ["edit", "b.txt", "1\n"], ["until", "edit"], ["edit", "old.txt", "one\n"], ["until", "tick"], ["tasks", LIST.format("x", "x", " ")], ["edit", "b.txt", "1\n2\n"], ["until", "never"]]
        self.scenario(chat=[block("Refactor", "a", "b") + job("one", ["old.txt", "b.txt"], "p1")], claude=[dict(OK, script=steps)])
        self.says("go")
        self.look("chat/" + self.chat)
        active = "[...document.querySelectorAll('.jc-task')].filter(t => t.querySelector('.dot.live')).map(t => t.querySelector('b').textContent).join()"
        self.page.wait(active + " === 'Hide secret files'")
        self.assertEqual(self.page.js(self.PULSES + ".length"), 5)  # a dot and a piece of the bar, in the checklist and in the card, and the card's heading
        self.assertEqual(self.page.js("[document.querySelector('.jc-task [role=img]').ariaLabel, document.querySelector('.tick.live').ariaLabel, document.querySelectorAll('.jc-task')[1].textContent.includes('▶')]"), ["In progress", "Part 1: a, in progress", False])
        middles = self.page.js("""[...document.querySelectorAll('.tick, .mark')].map(function (e) { var r = document.createRange(); r.selectNodeContents(e); r = (e.querySelector('.dot') || r).getBoundingClientRect(); return r.left + r.width / 2; })""")
        self.assertLess(max(middles) - min(middles), 1)
        time.sleep(0.5)  # past the fade of what just appeared
        self.page.js("document.querySelectorAll('#scroll .jc').forEach(function (c) { c.old = true; }); 1")
        self.page.js(self.WATCH)
        (self.fake / "edit").write_text("")  # both are drawn anew, on the same step
        self.page.wait("[...document.querySelectorAll('#scroll .jc')].every(c => !c.old)")
        time.sleep(0.5)
        seen = self.page.js("cancelAnimationFrame(going); seen")
        self.assertGreater(len(seen), 40)
        self.assertLess(max(off for off, _ in seen), 0.05)
        self.assertEqual({clear for _, clear in seen}, {1})
        (self.fake / "tick").write_text("")
        self.page.wait(active + " === 'Update the README'")
        time.sleep(0.5)  # the same
        colors = "[...new Set(" + self.PULSES + ".map(e => getComputedStyle(e).backgroundColor))]"
        for theme, accent in (("light", "rgb(79, 109, 138)"), ("dark", "rgb(110, 140, 168)")):
            self.page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}, {"name": "prefers-reduced-motion", "value": "reduce"}])
            self.assertEqual(self.page.js(colors), [accent])
            self.assertEqual(self.page.js(self.PULSES + ".flatMap(e => e.getAnimations()).length"), 0)

    def test_it_stops_pulsing_however_the_job_ends(self):
        def then(name, **more):
            return dict({"do": "ok", "script": [["tasks", LIST.format("x", " ", " ")], ["edit", f"{name}.txt", "1\n"], ["until", name]], "answer": ENDS}, **more)
        ends = {"job one": then("one", answer="NEEDS_DECISION: Which colour?\n- A: blue"), "job two": then("two", answer="No.\nRESULT: not finished: it broke"), "job three": then("three"), "job four": then("four")}
        self.scenario(chat=[block("Work", "a", "b", "c", "d") + "".join(job(k[4:], [f"{k[4:]}.txt"], f"p{n}") for n, k in enumerate(ends, 1))], claude=[{"by": ends}])
        self.says("go")
        self.until(*["working"] * 4)
        ids = wait_for(lambda: (lambda got: all(got) and got)([p["job"] for p in self.shown()["parts"]["parts"]]), what="the jobs to start")
        for n, (how, state) in enumerate((("one", "waiting"), ("two", "failed"), ("three", "done"), ("stop", "failed"))):
            self.look("job/" + ids[n])
            card = "[...document.querySelectorAll('#job .jc .dot.live, #job .jc-bar .now')].length"
            self.page.wait(card + " === 3")
            if how == "stop":
                self.post("job/stop", job=ids[n])
            else:
                (self.fake / how).write_text("")
            self.page.wait(card + " === 0", 20)
            wait_for(lambda: self.parts()[n][2] == state, what=f"{state}, not {self.parts()}")
            self.look("chat/" + self.chat)
            self.page.wait(f"document.querySelectorAll('#parts .tick .dot.live').length === {3 - n} && document.querySelectorAll('#parts .jc-bar .now').length === {3 - n}")


del PageTest, CardTest
if __name__ == "__main__":
    unittest.main()
