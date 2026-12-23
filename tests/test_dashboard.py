"""`baton dashboard`: the page, its permissions, its escaping, and its numbers next to `baton usage`."""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fakes"))
from baton import dashboard  # noqa: E402

NASTY = 'feature: show <script>alert("task")</script> and <img src=x onerror=alert(1)> on recipes & </script><!--'
NASTY_ANSWER = 'Done.</script><script>alert("answer")</script><b onclick="alert(2)">bold</b> \u2028 end'
CHROME = os.environ.get("BATON_TEST_CHROME") or next(
    (p for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", shutil.which("google-chrome") or "",
                 shutil.which("chromium") or "") if p and os.path.exists(p)), None)


class DashboardTest(BatonTest):
    def setUp(self):
        super().setUp()
        self.opened = self.tmp / "opened.txt"
        browser = self.tmp / "browser"
        browser.write_text(f"#!/bin/sh\necho \"$1\" >> '{self.opened}'\n")
        browser.chmod(0o755)
        self.browser = str(browser)

    def dashboard(self):
        code, out = self.baton("dashboard", env={"BROWSER": self.browser})
        self.assertEqual(code, 0, out)
        page = self.home / "dashboard.html"
        return out, page, page.read_text()

    def data(self, page_text):
        raw = re.search(r'<script type="application/json" id="data">(.*?)</script>', page_text, re.S).group(1)
        return json.loads(raw)

    def answer_with(self, text):
        """As if the last worker had ended with this answer."""
        path = self.runs()[-1] / "state.json"
        s = json.loads(path.read_text())
        s["attempts"][-1]["messages"].append(text)
        path.write_text(json.dumps(s))


class Page(DashboardTest):
    def test_saves_a_private_page_and_opens_it_without_starting_anything(self):
        self.baton("run", "feature: add a share button to recipes")
        before = len(self.calls())
        out, page, _ = self.dashboard()
        self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o600)
        self.assertIn(f"dashboard: {page}", out)
        self.assertEqual(self.opened.read_text().strip(), page.resolve().as_uri())
        self.assertEqual(len(self.calls()), before)  # no worker, no usage check, no sorter

    def test_an_old_copy_with_wider_permissions_is_made_private(self):
        self.home.mkdir(parents=True)
        old = self.home / "dashboard.html"
        old.write_text("old")
        os.chmod(old, 0o644)
        self.dashboard()
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o600)

    def test_html_and_script_tags_in_a_task_or_answer_stay_text(self):
        self.baton("run", NASTY)
        self.answer_with(NASTY_ANSWER)
        _, _, html = self.dashboard()
        self.assertEqual(html.count("<script"), 2)  # the data block and the page's own script, nothing else
        self.assertEqual(html.count("</script>"), 2)
        for raw in ("<img", "onerror=alert(1)>", "<b onclick", "<!--", "alert(\"task\")</script>"):
            self.assertNotIn(raw, html)
        data = self.data(html)
        [run] = data["runs"]
        self.assertEqual(run["task"], NASTY.split(": ", 1)[1])
        self.assertEqual(run["answer"], NASTY_ANSWER.strip())
        self.assertIn(NASTY.split(": ", 1)[1], run["proof"])

    def test_only_the_pages_own_script_may_run_and_nothing_is_loaded(self):
        _, _, html = self.dashboard()
        policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
        script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn("default-src 'none'", policy)
        self.assertIn(f"script-src 'sha256-{digest}'", policy)
        self.assertNotIn("unsafe-inline';", policy.split("script-src")[1].split(";")[0] + ";")
        page = html.replace('"http://www.w3.org/2000/svg"', "")  # the SVG namespace names a format; nothing is fetched
        for loads in ("http://", "https://", "src=", "<link", "@import", "url("):
            self.assertNotIn(loads, page)
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("):
            self.assertNotIn(unsafe, dashboard.TEMPLATE.read_text())


class Data(DashboardTest):
    def test_runs_carry_what_baton_usage_and_baton_show_report(self):
        self.scenario(claude=["limit_midway", "error", "needs_decision"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")   # a handoff
        self.baton("run", "feature: add a timer to each step")        # an error
        self.baton("run", "feature: let people rate recipes")         # waiting for you
        _, _, html = self.dashboard()
        data = self.data(html)
        handoff, failed, waiting = data["runs"]
        self.assertEqual([a["model"] for a in handoff["attempts"]], ["claude-sonnet-5-6", "gpt-6.2-sol"])
        self.assertEqual((handoff["handoffs"], handoff["moves_up"], handoff["status"]), (1, 0, "done"))
        state = json.loads((self.runs()[0] / "state.json").read_text())
        self.assertEqual([a["tokens"] for a in handoff["attempts"]], [a["tokens"] for a in state["attempts"]])
        self.assertEqual((failed["status"], waiting["status"]), ("error", "needs_decision"))
        _, show = self.baton("show", handoff["id"])
        self.assertEqual(handoff["proof"], show.rstrip("\n"))
        self.assertEqual(data["project"], str(self.project.resolve()))

    def test_no_report_is_unknown_not_a_number(self):
        _, _, html = self.dashboard()
        plans = {p["tool"]: p for p in self.data(html)["plans"]}
        self.assertIsNone(plans["claude"]["report"])
        self.assertIsNone(plans["codex"]["report"])
        self.assertEqual(plans["claude"]["why"], "no report yet (Claude reports it only while baton runs it)")

    def test_the_sample_has_the_same_shape_as_real_data(self):
        import dashboard_sample
        self.baton("run", "feature: add a share button to recipes")
        real, sample = self.data(self.dashboard()[2]), dashboard_sample.sample()
        self.assertEqual(set(sample), set(real))
        self.assertEqual(set(sample["runs"][0]), set(real["runs"][0]))
        self.assertEqual(set(sample["runs"][0]["attempts"][0]), set(real["runs"][0]["attempts"][0]))


class Text(HTMLParser):
    """The rendered page's text by section, and each table row's cells."""
    def __init__(self):
        super().__init__()
        self.where, self.text, self.rows, self.row, self.cell, self.hidden = [], {}, [], None, None, set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.where.append((tag, a.get("id")))
        if tag == "section" and "hidden" in a:
            self.hidden.add(a.get("id"))
        if tag == "tr":
            self.row = []
        if tag == "td":
            self.cell = ""

    def handle_endtag(self, tag):
        if tag == "td" and self.row is not None:
            self.row.append(self.cell.strip())
            self.cell = None
        if tag == "tr" and self.row:
            self.rows.append((self.section(), self.row))
            self.row = None
        while self.where and self.where.pop()[0] != tag:
            pass

    def section(self):
        return next((i for _, i in reversed(self.where) if i in ("attention", "plans", "work", "routing", "runs")), "")

    def handle_data(self, d):
        if self.cell is not None:
            self.cell += d
        self.text[self.section()] = self.text.get(self.section(), "") + d


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class InABrowser(DashboardTest):
    def rendered(self):
        _, page, _ = self.dashboard()
        dom = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={self.tmp / 'chrome'}",
                              "--dump-dom", page.as_uri()], capture_output=True, text=True, timeout=60).stdout
        self.assertIn("baton dashboard", dom)
        p = Text()
        p.feed(dom)
        return dom, p

    def test_what_you_see_matches_baton_usage_and_needs_you_comes_first(self):
        self.scenario(claude=["limit_midway", "error", "needs_decision"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        self.baton("run", NASTY)
        self.answer_with(NASTY_ANSWER)
        self.baton("run", "feature: let people rate recipes")
        dom, p = self.rendered()
        self.assertNotIn("attention", p.hidden)
        self.assertIn("Needs you: 1 run waiting for you · 1 failed", p.text["attention"])
        self.assertIn("let people rate recipes", p.text["attention"])
        self.assertLess(dom.index('id="attention"'), dom.index('id="plans"'))
        # Tags in the task show as text and never become elements.
        self.assertIn('<script>alert("task")</script>', p.text["runs"])
        self.assertNotIn("<img", dom.split('id="data"')[0])
        self.assertEqual(dom.count("<script"), 2)
        # The model table is the same as baton usage's, row for row.
        _, usage = self.baton("usage")
        table = usage.split("model that ran", 1)[1].split("\n", 1)[1].split("handoffs")[0].strip().splitlines()
        want = sorted(line.split() for line in table)
        got = sorted([c[1], c[0].strip()] + c[2:] for s, c in p.rows if s == "work")
        self.assertEqual(got, want)
        self.assertIn("handoffs 1 · moves up 0 · failures 1 (error 1) · waiting for you 1", usage)
        stats = re.sub(r"\s+", " ", p.text["routing"])
        for label, n in (("runs", 3), ("handoffs", 1), ("moves up", 0), ("failures", 1), ("waiting for you", 1)):
            self.assertRegex(stats, rf"(✕ |● )?{n}{label}")
        self.assertIn("unknown", p.text["plans"])

    def test_no_box_when_nothing_needs_you(self):
        self.baton("run", "feature: add a share button to recipes")
        _, p = self.rendered()
        self.assertIn("attention", p.hidden)


if __name__ == "__main__":
    unittest.main()
