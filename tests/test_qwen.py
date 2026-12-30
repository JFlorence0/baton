"""The app's local completion meter, from saved jobs without starting a server or a worker."""
import json
import os
import shutil
import sys
import time
import unittest
from unittest import mock

from browser import Browser
from helpers import ROOT, BatonTest
from sidebar_helpers import Made
from test_dashboard import CHROME

sys.path.insert(0, str(ROOT))
from baton import app, dashboard, watch

QWEN = ("ollama", "qwen3.8:27b")
OTHER = ("ollama", "qwen3.8:8b")
CLOUD = ("codex", "gpt-6-luna")


class QwenJobs(Made, BatonTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        env = mock.patch.dict(os.environ, self.env())
        env.start()
        self.addCleanup(env.stop)
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)

    def job(self, name, *workers, status="done", **fields):
        attempts = [dict(tool=tool, model=model, effort="default" if tool == "ollama" else "medium",
                         started="2026-01-01T12:00:00", plan="first", files=[], tests=[]) for tool, model in workers]
        self.make_run(name, "Private task", status, attempts=attempts, **fields)

    def counts(self, finished, assigned):
        plans = self.page.state({})["plans"]
        self.assertEqual([p["tool"] for p in plans], ["claude", "codex", "qwen"])
        self.assertEqual(plans[-1], dict(tool="qwen", name="Qwen", finished=finished, assigned=assigned))

    def test_no_assignments_and_grok_stays_on_the_dashboard(self):
        self.job("waiting", status="needs_decision")
        self.job("cloud-first", CLOUD, QWEN)
        self.job("another-tag", OTHER)
        self.job("another-tool", ("codex", QWEN[1]))
        self.job("grok", ("grok", "grok-4.7"))
        self.counts(0, 0)
        cards = dashboard.plan_cards(self.page.watch.runs(), self.page.watch.config(str(self.project)), time.time())
        self.assertEqual([p["tool"] for p in cards], ["claude", "codex", "grok"])

    def test_local_retries_and_independent_reviews_count_once_per_job(self):
        self.counts(0, 0)
        self.job("one", QWEN, reviews=[dict(tool="claude", model="sonnet", state="done")])
        self.job("retry", QWEN, QWEN, QWEN)
        self.counts(2, 2)  # new jobs show up even while the plan reports are cached
        visible = self.page.chats.runs()
        self.assertEqual(watch.qwen_jobs(str(self.project), visible * 2)["assigned"], 2)

    def test_unfinished_or_handed_off_jobs_only_count_as_assignments(self):
        for status in ("running", "error", "not_finished", "needs_decision", "stopped"):
            self.job(status, QWEN, status=status)
        self.job("handoff", QWEN, CLOUD)
        self.job("back", QWEN, CLOUD, QWEN)
        self.job("different-local", QWEN, OTHER)
        self.counts(0, 8)

    def test_only_visible_work_in_the_selected_project(self):
        other = self.tmp / "other"
        other.mkdir()
        self.job("there", QWEN, project=str(other))
        self.job("plan", QWEN, plan_only=True)
        self.job("deleted", QWEN, binned=True)
        self.job("cleared", QWEN, cleared=True)
        self.job("dismissed", QWEN, status="error", dismissed=True)
        self.counts(0, 1)
        self.page.select_project(str(other))
        self.counts(1, 1)

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page")
    def test_top_bar_and_open_details_refresh_together(self):
        self.make_usage()
        self.job("grok", ("grok", "grok-4.7"))
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = ("window.state = " + json.dumps(self.page.state({})) + ";"
                  "window.fetch = async () => ({ok: true, json: async () => structuredClone(window.state)});")
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        self.assertEqual(page.js("[...document.querySelectorAll('#usage .plan > b')].map(b => b.textContent)"),
                         ["Claude", "Codex", "Qwen"])
        self.assertEqual(page.js("document.querySelectorAll('#usage .mini .meter').length"), 4)
        self.assertIn("No jobs yet", page.js("document.querySelector('#usage .qwen').textContent"))
        page.js("document.getElementById('usage').click()")
        detail = "document.querySelector('#usage-more.open').textContent"
        self.assertIn("No jobs assigned yet", page.js(detail))
        self.assertNotIn("Grok", page.js(detail))

        for i in range(8):
            self.job(str(i), QWEN)
        self.job("failure", QWEN, status="error")
        self.job("handoff", QWEN, CLOUD)
        page.js("window.state = " + json.dumps(self.page.state({})))
        page.wait("!!document.querySelector('#usage .qwen .meter')")
        header = page.js("document.querySelector('#usage .qwen').innerText")
        self.assertIn("8 of 10", header)
        self.assertIn("80% local", header)
        self.assertIn("8 of 10 finished locally", page.js(detail))
        self.assertIn("80%", page.js(detail))
        self.assertNotIn("Private task", page.js(detail))
        for box in ("#usage", "#usage-more"):
            self.assertEqual(page.js(f"document.querySelector('{box} .meter.local .fill').style.width"), "80%")
