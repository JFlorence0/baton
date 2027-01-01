"""Test suggestions with a saved-run fixture and a browser with fake APIs and clipboard."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from browser import Browser
from test_dashboard import CHROME
from test_shell_page import FAKE
from baton import app, card, copied, runs


EXAMPLE = "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p live_ollama.py"
QUOTED = "  pytest  -k 'name or other' && printf '%s' \"$HOME\" | grep 'a ; b'  "
UNSAFE = "pytest first\npytest second\x1b"
NOTE = "Restart the preview if needed"


def job_card(folder, commands):
    run = runs.Run.__new__(runs.Run)
    run.dir = Path(folder)
    run.state = {"id": "job", "task": "Check the project", "status": "done", "attempts": [
        {"files": [], "tests": [], "blocked": [], "messages": [], "not_run": commands, "run_yourself": [NOTE]}
    ]}
    shown = card.of(run, "done", {"test_command_pattern": "pytest|unittest"})
    return run, dict(shown, status="done", model="fake", since=1, ended=2, worked=1, can=[])


class CardSuggestions(unittest.TestCase):
    def test_structured_commands_and_the_existing_copy_text(self):
        with TemporaryDirectory() as folder:
            _, notes = job_card(folder, [])
            self.assertEqual(notes["for_you_tests"], [])
            self.assertEqual(notes["for_you"], [NOTE])

            run, single = job_card(folder, [EXAMPLE])
            self.assertEqual(single["for_you_tests"], [EXAMPLE])
            self.assertEqual(single["tests"]["not_run"], 1)
            self.assertEqual(single["for_you"], [NOTE, "Run this test yourself: " + EXAMPLE])

            run, multiple = job_card(folder, [EXAMPLE, QUOTED])
            self.assertEqual(json.loads(json.dumps(multiple))["for_you_tests"], [EXAMPLE, QUOTED])
            self.assertEqual(multiple["tests"]["not_run"], 2)
            self.assertEqual(multiple["for_you"], [NOTE, "Run these tests yourself: " + EXAMPLE + " ; " + QUOTED])
            report = copied.job(run, multiple)
            self.assertIn("- " + NOTE, report)
            self.assertIn("- Run these tests yourself: " + EXAMPLE + " ; " + QUOTED.rstrip(), report)


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class SuggestionPage(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "app.html"
        path.write_text(app.page(), encoding="utf-8")
        _, shown = job_card(folder.name, [EXAMPLE, QUOTED])
        reply = f"Run this test yourself: `{EXAMPLE}`\n\n```sh\n{EXAMPLE}\n```\n\n```baton-test\n{QUOTED}\n```\n\n```baton-test\n{UNSAFE}\n```"
        fixture = FAKE + r"""
const summary = {id: 'example', title: 'Example', updated: 1, jobs: []};
state.chats = [summary];
const reply = {...summary, model: 'Test model', cards: {job: JOB_CARD}, messages: [
  {id: 'ready', kind: 'note', test_command: 'pytest tests/test_card.py', text: 'pytest tests/test_card.py'},
  {id: 'report', kind: 'report', at: 2, job: 'job', text: 'Done'},
  {id: 'reply', kind: 'chat', model: 'Test model', text: REPLY_TEXT}
]};
window.clipboardWrites = [];
Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => clipboardWrites.push(text)}});
window.workerRequests = [];
window.approvals = [];
window.testOpens = [];
const normalFetch = window.fetch;
window.fetch = async (path, options) => {
  const body = options?.body && JSON.parse(options.body);
  let data;
  if (path.startsWith('api/chat?id=')) data = reply;
  else if (path === 'api/job?id=job') data = {id: 'job', status: 'done', dot: {kind: 'seen'}, card: reply.cards.job,
    chat: null, can: [], events: [], files: []};
  else if (path === 'api/shell/test') {
    testOpens.push(body);
    data = {id: 'test'};
  } else if (path === 'api/shell/exchange' && body.id === 'test' && window.testEnded) {
    sent.push(body);
    data = {ended: true};
  } else if (path === 'api/chat/override' || path === 'api/chat/start') {
    approvals.push(body);
    data = {};
  } else if (path === 'api/chat/send') {
    workerRequests.push(body);
    reply.messages.push({id: 'refusal', kind: 'refused', task: body.text, text: 'Needs approval.'});
    data = {chat: reply.id};
  } else return normalFetch(path, options);
  return {ok: true, json: async () => data};
};
window.action = (selector, label) => [...document.querySelectorAll(selector + ' button')].find(b => b.textContent === label);
""".replace("JOB_CARD", json.dumps(shown)).replace("REPLY_TEXT", json.dumps(reply))
        self.page = Browser(CHROME, path.parent / "chrome", path.as_uri() + "#chat/example", fixture)
        self.addCleanup(self.page.close)
        self.page.do("Emulation.setDeviceMetricsOverride", width=820, height=810, deviceScaleFactor=1, mobile=False)
        self.page.wait("errors.length || document.querySelectorAll('.test-command').length === 4")
        self.assertEqual(self.page.js("errors"), [])

    def click(self, selector, label):
        self.page.js(f"action({json.dumps(selector)}, {json.dumps(label)}).click()")

    def test_exact_command_waits_for_a_real_click(self):
        page = self.page
        page.js("action('section.card', 'Run in test terminal').click()")
        self.assertEqual(page.js("[testOpens, workerRequests]"), [[], []])
        x, y = page.js("""(() => {
          const b = action('section.card', 'Run in test terminal');
          b.scrollIntoView({block:'center'});
          const r = b.getBoundingClientRect();
          return [r.left+r.width/2, r.top+r.height/2];
        })()""")
        for kind in ("mousePressed", "mouseReleased"):
            page.do("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
        self.assertEqual(page.js("errors"), [])
        page.wait("testOpens.length === 1")
        self.assertEqual(page.js("testOpens.map(b => [b.chat, b.message, b.command])"),
                         [["example", "ready", "pytest tests/test_card.py"]])
        self.assertEqual(page.js("[workerRequests, errors]"), [[], []])

    def test_narrow_drawer_shows_whole_example_and_next_test_waits_for_another_enter(self):
        page = self.page
        page.do("Emulation.setDeviceMetricsOverride", width=360, height=690, deviceScaleFactor=1, mobile=False)
        self.click(".jc-you .test-command", "Copy")
        self.assertEqual(page.js("[clipboardWrites, opened, testOpens, workerRequests]"), [[EXAMPLE], [], [], []])
        self.click(".jc-you .test-command", "Open in terminal")
        self.assertTrue(page.js("byId('body').classList.contains('terminals-open') && document.activeElement === byId('shell-command')"))
        self.assertTrue(page.js("byId('shell-command').scrollHeight <= byId('shell-command').clientHeight"))
        self.assertEqual(page.js("[testOpens, sent, workerRequests]"), [[], [], []])
        page.press("Enter", "Enter", 13)
        page.wait("sent.some(b => b.id === 'test')")
        page.js("byId('show-terminals').click()")
        self.click(".jc-you .test-command:last-child", "Open in terminal")
        page.press("Enter", "Enter", 13)
        self.assertEqual(page.js("testOpens.map(b => b.command)"), [EXAMPLE])
        self.assertEqual(page.js("byId('shell-command').value"), QUOTED)
        self.assertFalse(page.js("sent.some(b => b.input)"))
        page.js("window.testEnded = true")
        page.wait("byId('shell-note').textContent.includes('exited')")
        self.assertIn("Enter", page.js("byId('shell-stage-note').textContent"))
        self.assertEqual(page.js("[testOpens.length, workerRequests, hangups]"), [1, [], []])
        page.press("Enter", "Enter", 13)
        self.assertEqual(page.js("testOpens.map(b => b.command)"), [EXAMPLE, QUOTED])

    def test_card_stages_exactly_and_waits_for_enter_with_other_terminal_busy(self):
        page = self.page
        self.assertIn(NOTE, page.js("document.querySelector('.jc-you').textContent"))
        self.assertEqual(page.js("[...document.querySelectorAll('.jc-you .test-command code')].map(c => c.textContent)"), [EXAMPLE, QUOTED])
        page.js("byId('show-terminals').click(); byId('shell-show').click()")
        page.wait("sent.some(b => b.id === '1')")
        page.do("Input.insertText", text="hold")
        page.wait("!!window.release")
        page.do("Input.insertText", text="pending input")
        self.click(".jc-you .test-command:last-child", "Copy")
        self.click(".jc-you .test-command", "Open in terminal")
        self.assertEqual(page.js("clipboardWrites"), [QUOTED])
        self.assertTrue(page.js("byId('body').classList.contains('terminals-open') && !byId('shell-view').hidden"))
        self.assertEqual(page.js("[document.activeElement.id, byId('shell-command').value]"), ["shell-command", EXAMPLE])
        page.js("byId('shell-command').dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}))")
        self.assertEqual(page.js("[testOpens, workerRequests, hangups]"), [[], [], []])
        page.do("Input.insertText", text="  -v")
        self.assertEqual(page.js("byId('shell-command').value"), EXAMPLE + "  -v")
        self.assertEqual(page.js("testOpens"), [])
        page.press("Enter", "Enter", 13)
        page.wait("sent.some(b => b.id === 'test')")
        self.assertEqual(page.js("testOpens.map(({project, command}) => [project, command])"), [["/one", EXAMPLE + "  -v"]])
        self.assertEqual(page.js("sent.filter(b => b.input).map(b => [b.id, b.input])"), [["1", "hold"]])
        self.assertEqual(page.js("[workerRequests, hangups]"), [[], []])
        page.js("byId('shell-show').click(); release()")
        page.wait("sent.some(b => b.id === '1' && b.input === 'pending input')")

    def test_only_marked_chat_code_is_actionable_and_worker_requires_its_button(self):
        page = self.page
        self.assertEqual(page.js("[...document.querySelectorAll('.reply .code-block')].map(block => [...block.querySelectorAll('button')].map(b => b.textContent))"),
                         [["Copy"], ["Open in terminal", "Copy", "Ask Baton to run"], ["Copy"]])
        self.click(".reply .test-command:last-child", "Copy")
        self.click(".reply .test-command", "Open in terminal")
        self.assertEqual(page.js("[clipboardWrites, byId('shell-command').value, testOpens, workerRequests]"), [[UNSAFE], QUOTED, [], []])
        page.js("byId('show-terminals').click()")
        self.click(".reply .test-command", "Ask Baton to run")
        page.wait("!!action('.attention', \"I've checked it, run it anyway\")")
        requests = page.js("workerRequests")
        self.assertEqual(len(requests), 1)
        self.assertEqual({key: requests[0][key] for key in ("project", "chat", "direct")}, {"project": "/one", "chat": "example", "direct": True})
        self.assertIn("\n```\n" + QUOTED + "\n```", requests[0]["text"])
        self.assertEqual(page.js("[opened, testOpens, approvals]"), [[], [], []])

    def test_standalone_job_delegates_only_selected_command_and_leaves_refusal_for_user(self):
        page = self.page
        page.do("Emulation.setDeviceMetricsOverride", width=1500, height=900, deviceScaleFactor=1, mobile=False)
        self.click(".jc", "Open job")
        page.wait("!!action('#job .test-command', 'Open in terminal')")
        self.click("#job .test-command", "Open in terminal")
        self.assertEqual(page.js("[document.activeElement.value, testOpens, workerRequests]"), [EXAMPLE, [], []])
        self.click("#job .test-command:last-child", "Ask Baton to run")
        page.wait("!!action('.attention', \"I've checked it, run it anyway\")")
        requests = page.js("workerRequests")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(requests[0]["chat"])
        self.assertTrue(requests[0]["direct"])
        self.assertIn(QUOTED, requests[0]["text"])
        self.assertNotIn(EXAMPLE, requests[0]["text"])
        self.assertEqual(page.js("[byId('shell-command').value, opened, testOpens, approvals, errors]"), [EXAMPLE, [], [], [], []])

    def test_control_characters_cannot_be_run_from_an_edited_draft_or_follow_a_project_change(self):
        page = self.page
        self.click(".jc-you .test-command", "Open in terminal")
        page.js("byId('shell-command').value = " + json.dumps(UNSAFE))
        page.press("Enter", "Enter", 13)
        self.assertIn("one line", page.js("byId('shell-stage-note').textContent"))
        self.assertEqual(page.js("[testOpens, sent]"), [[], []])
        page.js("byId('project-tabs').lastElementChild.click()")
        page.wait("byId('shell-test-show').hidden && byId('shell-view').hidden && !byId('shell-show').disabled")
        self.assertEqual(page.js("[byId('shell-command').value, testOpens, sent]"), ["", [], []])
