"""Real cards and checklist rows through a file page. No server, network or worker."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from browser import Browser
from test_dashboard import CHROME
from test_posttests import EXACT, FILES, OK, PATTERN, fixture
from test_shell_page import FAKE
from baton import app, checklist, posttests, runs, watch


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class LaterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        job = fixture(root)
        self.job = job.id
        seen = watch.Watch()
        part = dict(id="p1", name="Shortcuts", jobs=[dict(id=job.id, at=1)], set=None)
        chat = dict(project=job.state["project"], parts=dict(n=1, title="Todo", parts=[part]), messages=[])
        states = []

        def save():
            with mock.patch.object(runs, "home", return_value=job.dir.parent.parent):
                states.append(dict(cards={job.id: seen.card(job)}, parts=checklist.shown(chat, seen)))

        def run(command, code):
            test = posttests.Observation(job, command, PATTERN)
            test.feed(OK if code == 0 else "FAILED (errors=1)")
            test.finish(code)
            save()

        save()
        run(EXACT, 0)
        run(EXACT, 1)
        posttests.Observation(job, EXACT, PATTERN).finish(reported="passed")
        save()
        for other in FILES[1:]:
            run(EXACT.replace(FILES[0], other).replace('"', ""), 0)
        (Path(chat["project"]) / "changes").touch()
        save()
        script = FAKE + r"""
const example = {id: 'example', title: 'Example', updated: 1, jobs: []};
state.chats = [example];
const snapshots = SNAPSHOTS;
window.index = 0;
window.launches = [];
window.reports = [];
window.ready = false;
const normal = window.fetch;
window.fetch = async (path, opts) => {
  const body = opts?.body && JSON.parse(opts.body);
  let data;
  if (path.startsWith('api/chat?id=')) data = {...example, ...snapshots[index], model: "Test",
    messages: [{id: "r", kind: "report", at: 2, job: Object.keys(snapshots[0].cards)[0], text: "Original"}]};
  else if (path === "api/shell/test") {
    launches.push(body);
    data = {id: "linked"};
  } else if (path === "api/shell/exchange" && ready) {
    data = {ended: true, outcome: (++index === 2 ? "failed" : "passed")};
    ready = false;
  } else if (path === "api/job/test-result") {
    reports.push(body);
    index++;
    data = {};
  } else return normal(path, opts);
  return {ok: true, json: async () => data};
};
window.clickTest = (n, label) => {
  const block = document.querySelectorAll('.test-command')[n];
  block.closest("details")?.setAttribute("open", "");
  [...block.querySelectorAll("button, summary")].find(b => b.textContent === label).click();
};
window.cardText = () => document.querySelector(".jc[aria-label='Shortcuts']")?.textContent || document.querySelector(".test-command").closest(".jc").textContent;
""".replace("SNAPSHOTS", json.dumps(states))
        path = root / "page.html"
        path.write_text(app.page())
        self.page = Browser(CHROME, root / "profile", path.as_uri() + "#chat/example", script)
        self.addCleanup(self.page.close)
        self.page.wait("document.querySelectorAll('.test-command').length === 3 || errors.length")
        self.assertEqual(self.page.js("errors"), [])

    def launch(self, n):
        p = self.page
        p.js(f"clickTest({n}, 'Open in terminal')")
        self.assertEqual(p.js("document.activeElement.id"), "shell-command")
        p.js("window.ready = true")
        p.press("Enter", "Enter", 13)
        p.wait("!ready && byId('shell-note').textContent.includes('exited')")
        p.js("if (byId('body').classList.contains('terminals-open')) byId('show-terminals').click()")

    def test_confirm_partial_fail_report_pass_and_stale_refresh(self):
        p = self.page
        p.js("clickTest(2, 'Open in terminal')")
        self.assertEqual(p.js("[byId('shell-command').value, launches, reports]"), [EXACT, [], []])
        self.launch(2)
        p.wait("cardText().includes('Baton-observed · passed')")
        self.assertEqual(p.js("launches.map(b => [b.job, b.command])"), [[self.job, EXACT]])
        self.assertIn("test_areas.py, test_app_page.py", p.js("cardText()"))
        self.assertIn("check a test", p.js("byId('parts').textContent"))
        self.launch(0)
        p.wait("byId('parts').textContent.includes('tests failed')")
        self.assertIn("Baton-observed · failed", p.js("cardText()"))
        p.js("clickTest(2, 'Record result'); clickTest(2, 'Passed')")
        p.wait("cardText().includes('User-reported · passed')")
        self.assertEqual(p.js("reports"), [dict(job=self.job, project="/one", command=EXACT, outcome="passed")])
        self.launch(1)
        self.launch(2)
        p.wait("!byId('parts').textContent.includes('check a test') && cardText().includes('tests passed')")
        p.js("window.index++")
        p.wait("byId('parts').textContent.includes('check a test') && cardText().includes('Checkout changed')")
        self.assertEqual(p.js("errors"), [])

    def test_edited_command_loses_link_and_switch_discards_draft(self):
        p = self.page
        p.js("clickTest(2, 'Open in terminal')")
        p.do("Input.insertText", text=" -v")
        p.press("Enter", "Enter", 13)
        p.wait("launches.length")
        self.assertFalse(p.js("'job' in launches[0]"))
        p.js("clickTest(1, 'Open in terminal'); byId('project-tabs').lastElementChild.click()")
        p.wait("byId('shell-test-show').hidden && !byId('shell-command').value")
        self.assertEqual(p.js("[launches.length, reports, errors]"), [1, [], []])
