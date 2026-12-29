"""Copying in the page, always with a fake clipboard: fenced code with a fake chat API, and whole replies, jobs, plans and old reports with
the real app."""
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app_helpers import wait_for
from browser import Browser
from test_card_page import PageTest
from test_cards import DONE, ENDS, FAIL, LIST, PASS
from test_checklist import ListTest
from test_dashboard import CHROME
from test_plan_parts import ASK, PLAN, PLANS
from baton import app, copied, dashboard

# The computer's own clipboard is never touched. ClipboardItem is the browser's own, so what it takes is real.
CLIPBOARD = """
window.copied = [];
window.refuse = false;
Object.defineProperty(navigator, 'clipboard', { value: {
  writeText: async function (text) { if (window.refuse) throw new DOMException('Denied', 'NotAllowedError'); window.copied.push(text); },
  write: async function (items) {
    var text = await (await items[0].getType('text/plain')).text();
    if (window.refuse) throw new DOMException('Denied', 'NotAllowedError');
    window.copied.push(text);
  }
} });
"""
REPLY = """Here is **what** to do, with [a link](https://example.com/a_b):

1. First
   - nested `code`
2. Second

| a | b |
|---|--:|
| 1 | 2 |

```sh
  echo "<tag>"

\techo done
```

~~~
other fence
~~~
Last line, with /Users/me kept."""


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class CopyInThePage(unittest.TestCase):
    def browse(self, text):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "app.html"
        fixture = """
window.clipboardWrites = [];
window.rejectCopy = false;
Object.defineProperty(navigator, 'clipboard', { value: {
  writeText: async function (text) {
    if (window.rejectCopy) throw new DOMException('Denied', 'NotAllowedError');
    window.clipboardWrites.push(text);
  }
} });
const summary = { id: 'example', title: 'Example', updated: 1, jobs: [] };
const state = { project: '/example', projects: [], picked: [], picks: 3, plans: [], other: [], news: [],
                chats: [summary], sounds: { names: [] } };
window.reply = { ...summary, model: 'Test model', messages: [
  { id: 'reply', kind: 'chat', model: 'Test model', text: REPLY_TEXT }
] };
window.fetch = async function (path) {
  return { ok: true, json: async () => path === 'api/state' ? state : window.reply };
};
""".replace("REPLY_TEXT", json.dumps(text))
        html = app.page().replace("script-src ", f"script-src '{dashboard.script_hash(fixture)}' ", 1)
        path.write_text(html.replace("<script>", f"<script>{fixture}</script>\n<script>", 1), encoding="utf-8")
        page = Browser(CHROME, Path(folder.name) / "chrome", path.as_uri() + "#chat/example")
        self.addCleanup(page.close)
        return page

    def test_fenced_code_copies_exactly_and_reports_the_result_after_updates(self):
        first = '  echo "<tag>"  \n\n\t' + "x" * 200 + "\n"
        second = "git status"
        page = self.browse(f"Keep `inline` here.\n\n```sh\n{first}\n```\n\n```\n{second}\n```")
        page.wait("document.querySelectorAll('#messages .said pre').length === 2")
        self.assertEqual(page.js("Array.from(document.querySelectorAll('#messages .said button'), b => b.textContent)"),
                         ["Copy", "Copy"])
        page.js("var copy = document.querySelector('#messages .said button'), pre = document.querySelector('#messages pre');"
                "pre.scrollLeft = 300; copy.focus();")
        self.assertTrue(page.js("pre.scrollLeft > 0 && copy.getBoundingClientRect().bottom <= pre.getBoundingClientRect().top"))
        page.js("var selection = window.getSelection();"
                "selection.setBaseAndExtent(pre.firstChild.firstChild, 2, pre.firstChild.firstChild, 6);")
        self.assertEqual(page.js("selection.toString()"), "echo")
        page.js("selection.removeAllRanges(); copy.focus();")
        for kind, typed in (("keyDown", {"text": "\r"}), ("keyUp", {})):  # without its text, Enter doesn't press a button
            page.do("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13, **typed)
        status = "document.querySelector('#messages [role=status]').textContent"
        page.wait(status + " === 'Copied'")
        self.assertEqual(page.js("window.clipboardWrites"), [first])
        page.wait(status + " === ''")

        replacement = "new line\n  second line"
        page.js("window.reply.messages[0].text = " + json.dumps(f"```\n{replacement}\n```"))
        page.wait("document.querySelector('#messages pre code').textContent === " + json.dumps(replacement))
        button = "document.querySelector('#messages .said button')"
        self.assertTrue(page.js(f"{button} !== copy"))
        page.js(f"window.rejectCopy = true; {button}.click()")
        page.wait(status + " === 'Copy failed'")
        self.assertEqual(page.js("window.clipboardWrites"), [first])
        page.js(f"window.rejectCopy = false; {button}.click()")
        page.wait(status + " === 'Copied'")
        self.assertEqual(page.js("window.clipboardWrites"), [first, replacement])


class CopyTest(PageTest):
    """The real app and page, with buttons that write to the pretend clipboard."""
    def look(self, where="", theme="dark"):
        if not self.page:
            self.page = Browser(CHROME, self.tmp / "profile", self.link(), CLIPBOARD)
        return super().look(where, theme)

    def copy(self, within=".jc"):
        """Press the icon in there, and give what was copied."""
        button = f"document.querySelector({json.dumps(within + ' .copier button')})"
        self.page.wait(f"!!{button}")
        n = self.page.js("window.copied.length")
        self.page.js(f"{button}.click()")
        self.page.wait(f"window.copied.length === {n + 1}")
        return self.page.js("window.copied.at(-1)")

    def clean(self, text, job):
        """What no copied job has: its id, its log path, a button or the home folder."""
        for words in (job, "log:", ".baton/runs", str(self.home), str(self.tmp / "user"), "Try again", "Open job", "Show all", "See the changes"):
            self.assertNotIn(words, text)


@unittest.skipUnless(CHROME, "needs Google Chrome")
class CopyAJob(CopyTest):
    def test_a_finished_job_with_everything_that_is_folded_away(self):
        files = [["edit", f"src/f{i:02}.txt", "x\n"] for i in range(11)]
        answer = f"I did it, at length, in {self.tmp / 'user'}/notes.\n\n```sh\nmake it\n```\nSUMMARY: The chat can now look at git itself.\nRUN_YOURSELF: restart baton app\nCHECKS: pass"
        self.worker(["tasks", DONE], *files, ["edit", "old.txt", "one\n2\n"], ["remove", "gone.txt"], PASS, answer=answer)
        chat, job = self.direct()
        self.look("chat/" + chat)
        self.assertEqual(self.page.js("document.querySelectorAll('.jc-file').length"), 8)
        text = self.copy()
        self.clean(text, job)
        self.assertRegex(text, r"\A# ✓ Done: Let the chat read git\n\nThe chat can now look at git itself\.\n\n- Model: Sonnet medium\n- Time: \d+ s, ended \w{3} \d\d \w{3} \d\d:\d\d\n\n## Tasks \(3 of 3 done\)\n\n- ✓ Show the branch\n")
        for i in range(11):
            self.assertIn(f"- `src/f{i:02}.txt` +1 −0 (new)\n", text)
        for words in ("## Files changed (13 files, +12 −4 lines)", "- `old.txt` +1 −2\n", "- `gone.txt` +0 −2 (deleted)", "✓ Tests passed", "## For you\n\n- restart baton app",
                      "## The worker's full answer\n\nI did it, at length, in ~/notes.\n\n```sh\nmake it\n```\n"):
            self.assertIn(words, text)
        self.look("job/" + job)  # the same on its own page
        self.assertEqual(self.copy("#job .jc"), text)

    def test_a_failed_job(self):
        tasks = "TITLE: Let the chat read git\n- [x] Show the branch\n- [!] Hide secret files -- Renamed files still show\n- [ ] Update the README\n"
        self.worker(["tasks", tasks], ["edit", "old.txt", "one\n"], FAIL, answer="Not there yet.\nSUMMARY: It reads git, but secrets still show.\nRESULT: not finished: renamed secrets show\nCHECKS: fail")
        chat, job = self.direct()
        self.look("chat/" + chat)
        text = self.copy()
        self.clean(text, job)
        for words in ("# ✕ Not finished: Let the chat read git\n\nIt reads git, but secrets still show.", "- ✕ Hide secret files: Renamed files still show\n- ○ Update the README: Not started\n- ✓ Show the branch",
                      "✕ 2 tests failed", "## Failed tests\n\n- test_git.test_renamed\n- test_git.test_diff", "Not there yet."):
            self.assertIn(words, text)
        self.assertEqual(self.page.js("(r => [r.firstChild.className, r.getBoundingClientRect().left === document.querySelector('.jc-cols').getBoundingClientRect().left])(document.querySelector('.jc-links'))"), ["copier copied", True])

    def test_a_running_job_is_copied_as_it_stands_and_then_its_question(self):
        asks = {"do": "ok", "script": [["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"], ["say", "Halfway there."], ["until", "go"]], "answer": "I looked at both.\nNEEDS_DECISION: Which colour?\n- A: blue"}
        self.scenario(claude=[asks, {"do": "ok", "script": [["tasks", DONE], PASS], "answer": ENDS}])
        chat, job = self.direct(ended=False)
        self.look("chat/" + chat)
        self.page.wait("document.querySelector('.jc').innerText.includes('Tasks · 1 of 3') && document.querySelector('.jc').innerText.includes('−2')")
        text = self.copy()
        self.clean(text, job)
        for words in ("# Still working: Let the chat read git", "s so far", "- ✓ Show the branch\n- ○ Hide secret files (in progress)\n- ○ Update the README", "## Files changed so far (1 file, +0 −2 lines)", "- `old.txt` +0 −2",
                      "## Its latest message\n\nHalfway there."):
            self.assertIn(words, text)
        (self.fake / "go").write_text("")
        self.page.wait("document.querySelector('.jc').innerText.includes('Which colour?')", 20)
        text = self.copy()
        self.assertIn("# Waiting for you: Let the chat read git", text)
        self.assertIn("## It asked\n\nI looked at both.\n\nWhich colour?\n- A: blue", text)
        self.assertEqual(text.count("Which colour?"), 1)
        self.post("job/answer", job=job, text="Blue, please")
        self.page.wait("document.querySelector('.jc:last-of-type').innerText.includes('✓ Done')", 20)
        text = self.copy()
        self.assertIn("Which colour?\n- A: blue\n\n**Your answer:** Blue, please\n\n## The worker's full answer\n\nI did it, at length.", text)

    def test_old_jobs(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS)
        chat, job = self.direct()
        self.close_app()
        folder = self.home / "runs" / job
        state = json.loads((folder / "state.json").read_text())
        state.pop("tasks")
        for a in state["attempts"]:
            a.pop("summary", None)
        (folder / "state.json").write_text(json.dumps(state))
        for name in ("changes.json", "changes.diff.json", "start/base.json"):
            (folder / name).unlink()
        self.open_app()
        text = self.get("copy?job=" + job)["text"]  # from before baton kept tasks and counts: what isn't known is left out
        self.clean(text, job)
        self.assertRegex(text, r"\A# ✓ Done: let the chat read git\n\n- Model: ")
        self.assertIn("## Files changed (1 file)\n\n- `old.txt`\n\n## Tests", text)
        self.assertNotIn("## Tasks", text)

        shutil.rmtree(folder)  # and one whose folder is gone, so only the chat's own report is left
        self.page = Browser(CHROME, self.tmp / "profile", self.link("chat/" + chat), CLIPBOARD)
        self.page.wait("!!document.querySelector('details.before')")
        self.assertEqual(self.page.js("document.querySelectorAll('.copier').length"), 1)
        text = self.copy("#messages")
        self.clean(text, job)
        self.assertRegex(text, r"\A# ✓ Done: feature: let the chat read git\n\n- Ended: .*\n\nRoute and status: feature · done\nmodels: ")
        self.assertIn("I did it, at length.", text)


@unittest.skipUnless(CHROME, "needs Google Chrome")
class CopyInAChat(CopyTest, ListTest):
    """With a chat model that answers."""
    def open_chat(self):
        self.page = Browser(CHROME, self.tmp / "profile", self.link("chat/" + self.chat), CLIPBOARD)
        self.page.wait("!!document.querySelector('.reply .copier')")

    def test_a_reply_exactly_as_written_and_only_once_it_is_finished(self):
        self.scenario(chat=[REPLY, "hangs"])
        self.says("how?")
        self.open_chat()
        self.assertEqual(self.page.js("(b => [b.title, b.getAttribute('aria-label'), b.textContent, getComputedStyle(b).visibility])(document.querySelector('.reply .copier button'))"), ["Copy", "Copy", "", "visible"])
        self.assertEqual(self.page.js("Array.from(document.querySelectorAll('.said button'), b => b.textContent)"), ["Copy"])  # the code block's own
        self.assertEqual(self.copy(".reply"), REPLY)
        state = "(c => [c.classList.contains('copied'), c.querySelector('[role=status]').textContent])(document.querySelector('.reply .copier'))"
        self.assertEqual(self.page.js(state), [True, "Copied"])
        self.page.wait(f"JSON.stringify({state}) === '[false,\"\"]'")
        self.post("chat/send", chat=self.chat, text="and then?")
        self.page.wait("document.querySelector('#messages').innerText.includes('is thinking')")
        self.assertEqual(self.page.js("document.querySelectorAll('.copier').length"), 1)

    def test_a_refused_clipboard_says_so(self):
        self.scenario(chat=["Starting.\n```baton-job\n" + json.dumps({"task": "one", "touches": ["old.txt"]}) + "\n```"], claude=[{"do": "ok", "script": [["tasks", DONE], PASS], "answer": ENDS}])
        self.says("do it")
        self.open_chat()
        self.page.wait("(document.querySelector('.jc') || {innerText: ''}).innerText.includes('✓ Done')", 20)
        self.page.js("window.refuse = true")
        for within in (".reply", ".jc"):
            status = f"document.querySelector('{within} .copier [role=status]')"
            self.page.js(f"document.querySelector('{within} .copier button').click()")
            self.page.wait(f"{status}.textContent === 'Copy failed' && {status}.getBoundingClientRect().width > 40")
            self.assertFalse(self.page.js(f"document.querySelector('{within} .copier').classList.contains('copied')"))
            self.page.wait(f"{status}.textContent === ''")
        self.assertEqual(self.page.js("window.copied"), [])
        self.page.js("window.refuse = false")
        self.assertEqual(self.copy(".reply"), "Starting.")

    def test_a_plan_in_full(self):
        self.scenario(chat=["A plan first.\n" + ASK], claude=[PLANS])
        self.says("split all the helpers")
        wait_for(lambda: any(m["kind"] == "plan" for m in self.shown()["messages"]), what="the plan")
        self.open_chat()
        self.assertEqual(self.copy(".plan-shown"), PLAN + "\n")
        text = self.copy(".jc")  # the job that wrote it has it too
        self.assertTrue(text.startswith("# ✓ Done: Plan: plan the split of the helpers"))
        self.assertIn("## The plan\n\n" + PLAN, text)


class Words(unittest.TestCase):
    def test_only_your_own_home_folder_is_shortened(self):
        me = str(Path.home())
        self.assertEqual(copied.home(f"{me}/a `{me}` {me}. {me}2/b {me}.old/c /x{me}/d"), f"~/a `~` ~. {me}2/b {me}.old/c /x{me}/d")

    def test_a_long_plan_or_report_loses_only_batons_own_lines(self):
        m = {"task": "look", "status": "done", "at": 0, "text": "baton 20260101-010101-abcd · small · done\nmodels: a\nanswer:\nlog in first\n… 9 more lines in /x/answer.md\nlog: /x"}
        self.assertTrue(copied.report(m).endswith("Route and status: small · done\nmodels: a\nanswer:\nlog in first\n"))
        self.assertFalse(re.search(r"/x|abcd", copied.report(m)))


del CopyTest, PageTest, ListTest


if __name__ == "__main__":
    unittest.main()
