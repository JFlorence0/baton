"""The job cards in a real, headless browser: what is shown, where the buttons lead, and that nothing a worker wrote becomes part of the page."""
import json
import os
import time
import unittest

from app_helpers import wait_for
from browser import Browser
from test_cards import CHECK, DONE, ENDS, FAIL, FIXED, FOUND, LIST, PASS, CardTest
from test_dashboard import CHROME

EVIL = "<img src=x onerror=\"document.title='owned'\"><b>bold</b>"


@unittest.skipUnless(CHROME, "needs Google Chrome")
class PageTest(CardTest):
    page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def look(self, where="", theme="dark"):
        if not self.page:
            self.page = Browser(CHROME, self.tmp / "profile", self.link())
        self.page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}])
        if where:
            self.page.js(f"location.hash = {json.dumps(where)}; location.reload(); 1")
            time.sleep(0.3)
            self.page.wait("document.readyState === 'complete' && !document.querySelector('#scroll.away') && !!document.querySelector('.jc')")
        return self.page

    def direct(self, text="feature: let the chat read git", ended=True):
        """A job started from a chat of its own. Returns (chat, job)."""
        if not self.app:
            self.open_app()
        chat = self.post("chat/send", text=text, direct=True)["chat"]
        job = wait_for(lambda: [m["job"] for m in self.get("chat?id=" + chat)["messages"] if m["kind"] == "job"])[0]
        wait_for(lambda: (self.home / "runs" / job / "events.jsonl").exists())
        if ended:
            self.ended(job)
            wait_for(lambda: any(m["kind"] == "report" for m in self.get("chat?id=" + chat)["messages"]), what="the report")
        return chat, job

    def text(self, selector=".jc"):
        return self.page.js(f"(document.querySelector({json.dumps(selector)}) || {{}}).innerText")

    def click(self, words, within=".jc"):
        self.page.wait(f"[...document.querySelectorAll({json.dumps(within + ' button')})].some(b => b.textContent === {json.dumps(words)})")
        self.page.js(f"[...document.querySelectorAll({json.dumps(within + ' button')})].find(b => b.textContent === {json.dumps(words)}).click()")


class Shown(PageTest):
    def test_a_finished_job(self):
        files = [["edit", f"src/f{i:02}.txt", "x\n"] for i in range(11)]
        self.worker(["tasks", DONE], *files, PASS)
        chat, job = self.direct()
        self.look("chat/" + chat)
        said = self.text()
        for words in ("✓ Done", "Let the chat read git", "The chat can now look at git itself.", "3 of 3 tasks", "11 files", "+11 −0 lines", "✓ tests passed", "Show all 11"):
            self.assertIn(words, said)
        self.assertNotIn("For you", said)
        self.assertNotIn("CHECKS", said)
        self.assertEqual(self.page.js("document.querySelectorAll('.jc-file').length"), 8)
        self.click("Show all 11")
        self.page.wait("document.querySelectorAll('.jc-file').length === 11")
        time.sleep(2)  # it stays open through a refresh
        self.assertEqual(self.page.js("document.querySelectorAll('.jc-file').length"), 11)
        self.click("See the changes")
        self.page.wait("!!document.querySelector('#job .diff pre .add') && !document.querySelector('#scroll.away')")
        self.assertEqual(self.page.js("[...document.querySelectorAll('#job > details')].map(d => d.open)"), [True, False])
        self.click("Full report", "#job .jc")
        self.page.wait("document.querySelectorAll('#job > details')[1].open")
        for words in ("I did it, at length.", job, "Proof (baton show)", str(self.home / "runs" / job)):
            self.assertIn(words, self.text("#job > details:last-of-type"))

    def test_how_the_job_ran_opens_by_keyboard_and_stays_open(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS)
        chat, job = self.direct()
        self.look("chat/" + chat)
        self.assertIn("How this job ran", self.text())
        self.assertNotIn("The job finished", self.text())
        self.page.js("document.querySelector('.jc-how summary').focus()")
        for kind in ("keyDown", "keyUp"):
            self.page.do("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r" if kind == "keyDown" else "")
        self.page.wait("document.querySelector('.jc-how').open")
        for words in ("Route “feature” selected", "Worker: Claude (sonnet)", "Checks: 1 passed.", "The job finished"):
            self.assertIn(words, self.text())
        self.assertNotIn("Sorted by", self.text())
        time.sleep(2)  # through a refresh
        self.assertTrue(self.page.js("document.querySelector('.jc-how').open"))
        self.click("Full report")  # and drawn anew on the job's page
        self.page.wait("(document.querySelector('#job .jc-how') || {}).open === true")
        self.page.do("Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=1, mobile=True)
        self.page.wait("document.querySelector('#job .jc-how').scrollWidth <= document.querySelector('#job .jc').clientWidth")

    def test_the_review_and_what_to_check_as_plain_text(self):
        self.set_config(review={"on": True})
        self.scenario(claude=[{"do": "ok", "script": [["edit", "old.txt", "one\n"], PASS], "answer": ENDS}, FIXED], review=[FOUND])
        chat, _ = self.direct()
        self.look("chat/" + chat)
        for words in ("2 found, 1 rejected, 1 open", "Check this", "old.txt:2", "<b>problem</b> 2", "How it fails: failure 2"):
            self.assertIn(words, self.text())
        self.assertNotIn("it can't happen", self.text())
        self.click("Full report")
        self.page.wait("document.querySelectorAll('#job > details .full-part').length > 0")
        for words in ("Rejected findings", "it can't happen", "The fixes weren't reviewed again: old.txt"):
            self.assertIn(words, self.text("#job > details:last-of-type"))
        self.assertEqual(self.page.js("document.querySelectorAll('.jc-finding b').length"), 0)

    def test_done_with_a_test_to_check(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], FAIL, answer=ENDS + "\nALREADY_FAILING: tests/test_git.py")
        chat, _ = self.direct()
        self.look("chat/" + chat)
        said = self.text()
        for words in ("Done, check a test", "2 tests to check", "test_git.test_renamed, test_git.test_diff", "The worker reports they were failing before this job.", "Open job"):
            self.assertIn(words, said)
        for words in ("Not finished", "Try again", "tests failed"):
            self.assertNotIn(words, said)
        self.assertEqual(self.page.js("getComputedStyle(document.querySelector('.jc h1 .wait')).color"), "rgb(251, 179, 21)")
        self.page.js("document.querySelectorAll('#list .jobs-of').forEach(b => b.click())")
        self.page.wait("(document.querySelector('#list .item.job .dot.seen') || {}).title === 'Finished, check a test'")  # its chat is open, so it's been seen
        self.assertNotIn("Needs you", self.text("#list"))

    def test_nothing_a_worker_wrote_becomes_part_of_the_page(self):
        self.worker(["tasks", f"TITLE: {EVIL}\n- [x] {EVIL}\n- [!] {EVIL} -- {EVIL}\n"], ["edit", "<i>x.txt", EVIL + "\n"], ["run", f"{FAIL[1]} # {EVIL}", *FAIL[2:]], answer=f"{EVIL}\nSUMMARY: {EVIL}\nRUN_YOURSELF: {EVIL}\nRESULT: not finished: {EVIL}")
        chat, job = self.direct()
        self.look("chat/" + chat)
        self.assertIn(EVIL, self.text())
        self.click("See the changes")
        self.page.wait("!!document.querySelector('#job .diff pre')")
        self.click("Full report", "#job .jc")
        self.page.wait("document.querySelectorAll('#job > details')[1].open")
        self.assertIn("onerror", self.text("#job .diff pre"))
        self.assertEqual(self.page.js("[document.querySelectorAll('#main img[src=x], #job i, #job .jc h1 b, #job .jc p:not(.jc-worker) b, #job .jc-worker b *, #job .jc-how img, #job .jc-how i, #job .jc-how b *').length, document.title.includes('owned')]"), [0, False])
        self.assertIn(EVIL, self.page.js("document.querySelector('#job .jc-how ol').textContent"))  # there, as plain text

    def test_light_dark_and_narrow(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS)
        chat, _ = self.direct()
        seen = {}
        for theme in ("dark", "light"):
            self.look("chat/" + chat, theme)
            seen[theme] = self.page.js("(s => [s.backgroundColor, s.color])(getComputedStyle(document.querySelector('.jc')))")
        self.assertEqual(seen, {"dark": ["rgb(25, 25, 25)", "rgb(239, 239, 239)"], "light": ["rgb(255, 255, 255)", "rgb(25, 25, 25)"]})
        columns = "getComputedStyle(document.querySelector('.jc-cols')).gridTemplateColumns.split(' ').length"
        self.assertEqual(self.page.js(columns), 2)
        self.page.do("Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=1, mobile=False)
        self.page.wait(columns + " === 1")
        self.assertTrue(self.page.js("document.querySelector('.jc').scrollWidth <= document.querySelector('.jc').clientWidth && document.querySelector('#scroll').scrollWidth <= innerWidth"))


class Pressed(PageTest):
    def test_answering_in_the_chat(self):
        asks = {"do": "ok", "script": [["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"]], "answer": "NEEDS_DECISION: Which colour?\n- A: blue"}
        self.scenario(claude=[asks, {"do": "ok", "script": [["tasks", DONE], PASS], "answer": ENDS}])
        chat, job = self.direct()
        self.look("chat/" + chat)
        self.assertIn("Which colour?", self.text())
        self.page.js("(a => { a.focus(); a.value = 'Blue, plea'; })(document.querySelector('.jc textarea')); 1")
        time.sleep(3.5)  # refreshed twice meanwhile
        self.assertEqual(self.page.js("[document.activeElement.value, document.querySelector('#text').value]"), ["Blue, plea", ""])
        self.click("Open job")
        self.page.wait("!!document.querySelector('#job textarea')")
        self.assertEqual(self.page.js("document.querySelector('#job textarea').value"), "Blue, plea")
        self.page.js("document.querySelector('#job textarea').value = 'Blue, please'; 1")
        self.click("Send answer", "#job .jc")
        self.page.wait("(document.querySelector('#job .jc') || {innerText: ''}).innerText.includes('✓ Done')", 20)
        self.assertEqual(self.saved(job)["answers"][-1]["answer"], "Blue, please")

    def test_an_unfinished_job_and_what_came_before(self):
        self.scenario(claude=[{"do": "ok", "script": [["tasks", DONE], ["edit", "old.txt", "one\n"], FAIL], "answer": "The first try.\nSUMMARY: x\nCHECKS: pass"}, {"do": "ok", "script": [PASS], "answer": ENDS}])
        chat, job = self.direct()
        self.look("chat/" + chat)
        said = self.text()
        for words in ("✕ Not finished", "✕ 2 tests failed", "test_git.test_renamed, test_git.test_diff", "Try again", "Hand to a stronger model"):
            self.assertIn(words, said)
        self.click("Try again")
        self.page.wait("[...document.querySelectorAll('.jc')].some(c => c.innerText.includes('✓ Done'))", 20)
        self.page.wait("document.querySelectorAll('.jc').length === 1 && document.querySelectorAll('details.before').length === 1")
        self.assertIn("2 tests still failed", self.page.js("document.querySelector('details.before').textContent"))
        self.click("Full report")
        self.page.wait("(document.querySelector('#job > details:last-of-type') || {innerText: ''}).innerText.includes('The first try.')")
        self.assertIn("I did it, at length.", self.text("#job > details:last-of-type"))

    def test_a_route_without_a_stronger_model_names_the_one_it_goes_to(self):
        self.scenario(codex=[{"do": "ok", "script": [["edit", "old.txt", "one\n"], FAIL], "answer": ENDS}])
        chat, _ = self.direct("small: fix it")
        self.look("chat/" + chat)
        self.assertIn("Hand to Sonnet low", self.text())
        self.assertNotIn("stronger", self.text())

    def test_working_and_stopped(self):
        self.worker(["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"], ["until", "never"])
        chat, job = self.direct(ended=False)
        self.look("chat/" + chat)
        self.page.wait("document.querySelector('.jc').innerText.includes('Tasks · 1 of 3') && document.querySelector('.jc').innerText.includes('−2')")
        self.assertRegex(self.text(), r"^Working[\s\S]*\n\d+ s so far · active \d+ s ago\n[\s\S]*Worker · Claude \(sonnet\) · medium effort[\s\S]*Files changed so far")
        self.assertNotIn("Full report", self.text())
        self.click("Stop")
        self.page.wait("document.querySelector('.jc').innerText.includes('■ Stopped')", 20)
        self.assertIn("Try again", self.text())


if __name__ == "__main__":
    unittest.main()
