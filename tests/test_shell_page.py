"""Git card shell controls, with late replies from a pretend server and no network."""
import tempfile
import unittest
from pathlib import Path

from browser import Browser
from test_dashboard import CHROME
from baton import app

FAKE = r"""
const state = {project: '/one', picked: ['/one', '/two'], picks: 3, chats: [], plans: [], other: [], news: [],
  sounds: {names: []}, projects: [{path: '/one', name: 'one'}, {path: '/two', name: 'two'}]};
window.byId = id => document.getElementById(id);
window.opened = [];
window.hangups = [];
window.errors = [];
addEventListener('error', e => errors.push(e.message));
addEventListener('unhandledrejection', e => errors.push(String(e.reason)));
window.sent = [];
window.fetch = async function(path, options) {
  const body = options?.body && JSON.parse(options.body);
  let data = {};
  if (path === 'api/state') data = {...state};
  if (path === 'api/project') state.project = body.path;
  if (path === 'api/terminals') data = {terminals: []};
  if (path.startsWith('api/git?')) data = {project: state.project, repo: true, branch: {name: 'main'},
    uncommitted: {files: []}, unpushed: {}, others: {branches: []}, pushed: {}};
  if (path === 'api/shell/open') {
    data = {id: String(opened.push(body))};
    if (window.waitToOpen) await new Promise(done => {window.finishOpen = done});
  }
  if (path === 'api/shell/close') hangups.push(body);
  if (path === 'api/shell/exchange') {
    sent.push(body);
    if (body.input === 'hold') await new Promise(done => {window.release = done});
    data = {output: body.input === 'hold' ? 'late text' : sent.length === 1 ?
      '\x1b[31m<i>hello</i>\x1b[0m\r\nold text\rnew\x1b[K\x1b]0;ignored\x07\x1b[?2004h' : ''};
  }
  return {ok: true, json: async () => data};
};
"""


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class ShellPage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "app.html"
        path.write_text(app.page(), encoding="utf-8")
        self.page = page = Browser(CHROME, path.parent / "chrome", path.as_uri(), FAKE)
        self.addCleanup(page.close)
        page.do("Emulation.setDeviceMetricsOverride", width=1500, height=900, deviceScaleFactor=1, mobile=False)
        page.wait("errors.length || !byId('git-details').hidden")
        self.assertEqual(page.js("errors"), [])

    def test_only_opened_on_click_keeps_details_and_discards_old_input_and_output(self):
        page = self.page
        self.assertEqual(page.js("opened.length"), 0)
        page.js("byId('git-details').open = true; byId('shell-show').click()")
        page.wait("byId('shell-screen').textContent.includes('<i>hello</i>')")
        self.assertEqual(page.js("byId('shell-screen').textContent.trim()"), "<i>hello</i>\nnew")
        self.assertFalse(page.js("!!byId('shell-screen').querySelector('i')"))
        self.assertEqual(page.js("document.activeElement.id"), "shell-input")
        page.do("Input.insertText", text="pwd")
        page.press("Enter", "Enter", 13)
        page.press("c", "KeyC", 67, modifiers=2)
        page.wait(r"sent.map(b => b.input).join('') === 'pwd\r\x03'")
        page.js("""let clip = new DataTransfer(); clip.setData('text/plain', 'paste');
          byId('shell-input').dispatchEvent(new ClipboardEvent('paste', {clipboardData: clip, bubbles: true}))""")
        page.wait(r"sent.some(b => b.input === '\x1b[200~paste\x1b[201~')")
        self.assertEqual(page.js("byId('text').value"), "")
        page.js("byId('shell-screen').style.height = '170px'")
        page.wait("sent.some(b => b.rows === 10 && b.cols > 10)")
        page.js("byId('git-show').click()")
        self.assertTrue(page.js("!byId('git-view').hidden && byId('git-details').open"))
        page.js("byId('shell-show').click()")
        self.assertEqual(page.js("opened.length"), 1)
        page.do("Input.insertText", text="hold")
        page.wait("!!window.release")
        page.do("Input.insertText", text="never send")
        page.js("byId('project-tabs').lastElementChild.click()")
        page.wait("hangups.length === 1 && byId('shell-view').hidden && !byId('shell-show').disabled")
        page.js("byId('shell-show').click(); release()")
        page.wait("sent.some(b => b.project === '/two' && b.id === '2')")
        self.assertFalse(page.js("sent.some(b => b.input.includes('never'))"))
        self.assertFalse(page.js("/hello|late/.test(byId('shell-screen').textContent)"))
        page.js("byId('shell-close').click()")
        self.assertEqual(page.js("hangups.map(b => [b.id, b.project])"), [["1", "/one"], ["2", "/two"]])
        self.assertEqual(page.js("errors"), [])

    def test_page_leaves_while_open_is_pending(self):
        page = self.page
        page.js("window.waitToOpen = true; byId('shell-show').click()")
        page.wait("!!window.finishOpen")
        page.do("Input.insertText", text="do not send")
        page.js("window.dispatchEvent(new Event('pagehide')); finishOpen()")
        page.wait("hangups.some(b => b.id === '1' && b.project === '/one')")
        self.assertEqual(page.js("sent"), [])
        self.assertTrue(page.js("byId('shell-view').hidden"))
