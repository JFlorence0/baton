"""Copying fenced code in the page with a fake clipboard and chat API."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from browser import Browser
from test_dashboard import CHROME
from baton import app, dashboard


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
const state = { project: '/example', projects: [], plans: [], other: [], news: [],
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


if __name__ == "__main__":
    unittest.main()
