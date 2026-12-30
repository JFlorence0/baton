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
from baton import dashboard, reviewed  # noqa: E402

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
    def test_gap_explanation_is_saved_but_only_a_backup_start_counts_as_shifted(self):
        self.scenario(claude=[{"do": "ok", "usage": {"five_hour": [84, 9000], "seven_day": [5, 600000]}}],
                      codex=[{"do": "ok", "usage": {"five_hour": [8, 9000], "seven_day": [5, 600000]}}])
        self.baton("run", "feature: add a timer")
        self.baton("run", "small: fix a typo")
        self.baton("run", "hard: fix login")
        self.baton("run", "small: change a label")
        moved, stayed = self.data(self.dashboard()[2])["runs"][-2:]
        self.assertEqual((moved["shifted"], stayed["shifted"]), (True, False))
        for run in (moved, stayed):
            self.assertIn("Claude is 84% used and Codex is 8% used, more than 20 points apart", run["balance_line"])
            self.assertIn(run["balance_line"], run["proof"])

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

    def test_a_dismissed_run_stays_in_the_data_and_is_marked(self):
        self.scenario(claude=["error"])
        self.baton("run", "feature: add a timer to each step")
        self.baton("dismiss", self.state()["id"])
        [run] = self.data(self.dashboard()[2])["runs"]
        self.assertEqual((run["status"], run["dismissed"]), ("error", True))
        self.assertIn("baton dismiss --undo", run["proof"])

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
        review = {"state": "done", "model": "gpt-6.2-sol", "counted": True, "tokens": {"input": 1, "cached": 2, "output": 3}}
        [figures] = reviewed.figures({"reviews": [review]})
        self.assertEqual(set(next(r["reviews"][0] for r in sample["runs"] if r["reviews"])), set(figures))


class BarColors(DashboardTest):
    def test_the_cutoffs_at_their_edges(self):
        cfg = json.loads((ROOT / "baton.example.json").read_text())
        self.assertEqual((cfg["dashboard_orange_from"], cfg["dashboard_red_from"]), (60, 85))
        got = {used: dashboard.level(used, cfg) for used in (0, 59, 60, 84, 85, 100)}
        self.assertEqual(got, {0: "green", 59: "green", 60: "orange", 84: "orange", 85: "red", 100: "red"})
        # Judged on the whole number the page shows, so a bar that says 60% is never green.
        self.assertEqual((dashboard.level(59.6, cfg), dashboard.level(84.4, cfg), dashboard.level(84.6, cfg)),
                         ("orange", "orange", "red"))

    def test_the_cutoffs_come_from_the_config(self):
        self.set_config(dashboard_orange_from=50, dashboard_red_from=70)
        now = __import__("time").time()
        self.home.mkdir(parents=True, exist_ok=True)
        windows = {"five_hour": {"utilization": 0.55, "resetsAt": now + 3600}, "seven_day": {"utilization": 0.70, "resetsAt": now + 86400}}
        (self.home / "checks.jsonl").write_text(json.dumps({"at": now, "tool": "claude", "model": "haiku", "effort": "low",
            "project": "/elsewhere", "tokens": {}, "outcome": "ok", "plan_usage": {"at": now, "info": {"unifiedWindows": windows}}}) + "\n")
        plans = {p["tool"]: p for p in self.data(self.dashboard()[2])["plans"]}
        self.assertEqual({k: w[2] for k, w in plans["claude"]["report"]["windows"].items()}, {"five_hour": "orange", "seven_day": "red"})
        self.assertIsNone(plans["codex"]["report"])  # unknown: no number, so no color

    def test_bad_cutoffs_are_one_clear_line(self):
        for orange, red, says in ((90, 85, "'dashboard_orange_from' should be no more than 'dashboard_red_from'"),
                                  (60, 101, "'dashboard_red_from' should be a percent from 0 to 100"),
                                  ("60", 85, "'dashboard_orange_from' should be a percent from 0 to 100")):
            self.set_config(dashboard_orange_from=orange, dashboard_red_from=red)
            code, out = self.baton("dashboard", env={"BROWSER": self.browser})
            self.assertEqual((code, out.strip()), (2, f"baton: {says}"))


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

    def test_bars_fill_with_percent_used_in_three_colors_and_unknown_stays_gray(self):
        import dashboard_sample
        import time
        now = time.time()
        cfg = json.loads((ROOT / "baton.example.json").read_text())
        data = dashboard_sample.sample(now)
        data["plans"] = []
        for name, five, weekly in (("A", 0, 59), ("B", 60, 84), ("C", 85, 100)):
            data["plans"].append({"tool": "claude", "name": name, "why": "", "report": {"at": now, "where": "a test", "windows": {
                "five_hour": [five, now + 3600, dashboard.level(five, cfg)],
                "seven_day": [weekly, now + 2 * 86400, dashboard.level(weekly, cfg)]}}})  # 5 of 7 days gone: pace 71%
        data["plans"].append({"tool": "codex", "name": "D", "why": "no report yet", "report": None})
        data["plans"].append({"tool": "grok", "name": "E", "why": "Grok said: no", "report": {"at": now, "where": "a test", "windows": {
            "seven_day": [19, now + 2 * 86400, "green"]}}})
        data["plans"].append({"tool": "grok", "name": "F", "why": "Grok said: no", "report": None})
        page = self.tmp / "bars.html"
        page.write_text(dashboard.render(data))
        dom = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={self.tmp / 'chrome'}",
                              "--dump-dom", page.as_uri()], capture_output=True, text=True, timeout=60).stdout
        bars = re.findall(r'<div class="meter ([a-z]+)" role="img" aria-label="([^"]+)">(?:<div class="fill" style="width: ([\d.]+)%;"></div>)?'
                          r'(?:<div class="pace" title="even pace" style="left: calc\(([\d.]+)% - 1px\);"></div>)?', dom)
        got = [(color, label, width) for color, label, width, _ in bars]
        self.assertEqual(got, [
            ("green", "5-hour: 0% used, 100% left", "0"), ("green", "weekly: 59% used, 41% left", "59"),
            ("orange", "5-hour: 60% used, 40% left", "60"), ("orange", "weekly: 84% used, 16% left", "84"),
            ("red", "5-hour: 85% used, 15% left, running high", "85"), ("red", "weekly: 100% used, 0% left, limit hit", "100"),
            ("unknown", "5-hour: unknown", ""), ("unknown", "weekly: unknown", ""),
            ("green", "weekly: 19% used, 81% left", "19"), ("unknown", "plan usage: unknown", "")])  # Grok has only a weekly bar
        self.assertIn("No newer number: Grok said: no.", dom)
        self.assertIn("No number yet: Grok said: no. Run /usage inside grok to see it.", dom)
        for _, label, _, pace in bars:
            if label.startswith("weekly") and "unknown" not in label:
                self.assertAlmostEqual(float(pace), 100 * 5 / 7, delta=0.5)  # the mark sits at the pace on the used scale
        for shown in ("0% used", "100% left", "59% used", "41% left", "85% used", "15% left"):
            self.assertIn(shown, dom)  # the number is always written, so color is never the only signal

    def test_a_plan_that_ran_out_says_so_and_a_reset_window_is_not_unknown(self):
        import time
        now = time.time()
        folder = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "26"
        folder.mkdir(parents=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 120))
        five = {"used_percent": 100.0, "window_minutes": 300, "resets_at": int(now + 7200)}
        week = {"used_percent": 18.0, "window_minutes": 10080, "resets_at": int(now + 5 * 86400)}

        def report(*limits):
            (folder / "rollout-x.jsonl").write_text("".join(json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"primary": a, "secondary": b}}}) + "\n" for a, b in limits))

        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "limits.jsonl").write_text(json.dumps({"tool": "codex", "resets": "at 11:26 AM",
            "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 119))}) + "\n")
        report((five, week), (None, None))  # what Codex writes as its plan runs out
        dom, p = self.rendered()
        codex = p.text["plans"].split("Codex", 1)[1]
        self.assertIn('aria-label="5-hour: 100% used, 0% left, limit hit"', dom)
        self.assertIn("✕ limit hit", codex)
        self.assertIn("Nothing left until it resets", codex)
        self.assertIn("18% used", codex)
        self.assertIn("(resets at 11:26 AM).", codex)
        self.assertNotIn("unknown", codex)
        report((dict(five, resets_at=int(now - 60)), week), (None, None))  # later: the window has reset
        dom, p = self.rendered()
        codex = p.text["plans"].split("Codex", 1)[1]
        self.assertIn('aria-label="5-hour: reset"', dom)
        self.assertIn("so it has room again. It was 100% used before that; no new number yet.", codex)
        self.assertNotIn("unknown", codex)

    def test_a_dismissed_run_leaves_needs_you_and_stays_in_recent_runs(self):
        self.scenario(claude=["error", "needs_decision"])
        self.baton("run", "feature: add a timer to each step")
        failed = self.state()["id"]
        self.baton("run", "feature: let people rate recipes")
        self.baton("dismiss", failed)
        _, p = self.rendered()
        self.assertIn("Needs you: 1 run waiting for you", p.text["attention"])
        self.assertNotIn("failed", p.text["attention"])
        self.assertNotIn("add a timer", p.text["attention"])
        self.assertIn("baton dismiss <run-id>", p.text["attention"])
        self.assertIn("✕ error · dismissed", p.text["runs"])
        self.assertRegex(re.sub(r"\s+", " ", p.text["routing"]), r"✕ 1failures")

    def test_reviews_are_the_same_as_in_baton_usage(self):
        self.baton("run", "feature: add a share button to recipes")
        _, p = self.rendered()
        self.assertFalse([c for _, c in p.rows if len(c) == 12])  # no table when there were none
        path = self.runs()[-1] / "state.json"
        s = json.loads(path.read_text())
        one = {"state": "done", "tool": "codex", "model": "gpt-6.2-sol", "counted": True, "tokens": {"input": 2500, "cached": 30000, "output": 400}}
        found = [{"file": "secret-name.py", "line": 1, "kind": "bug", "problem": "p", "fails": "f", "is": how} for how in ("fixed", "open")]
        s["reviews"] = [dict(one, state="cut off"), dict(one, findings=found, unseen=[{"path": "a.bin", "why": "a binary file"}]),
                        dict(one, tool="claude", model="sonnet"), dict(one, state="skipped", skip="time", tokens={"input": 9, "cached": 0, "output": 0})]
        s["attempts"].append(dict(s["attempts"][0], n=2, fixes=True))
        path.write_text(json.dumps(s))
        dom, p = self.rendered()
        usage = self.baton("usage")[1]
        want = [line.split() for line in usage.split("review by", 1)[1].splitlines()[1:3]]
        self.assertEqual([c for _, c in p.rows if len(c) == 12], want)
        self.assertEqual(want[0], ["gpt-6.2-sol", "1", "0", "2", "1", "0", "1", "1", "1", "5k", "60k", "800"])
        tokens = next(line.split("+ reviews")[1].split() for line in usage.splitlines() if "+ reviews" in line)
        self.assertEqual(next(c[1:] for _, c in p.rows if c[0] == "+ reviews"), tokens)
        self.assertIn("didn't see every changed file, 1 file in all. Cut off before the end: 1 review. Fix turns after a review: 1 ·", dom)

    def test_no_box_when_nothing_needs_you(self):
        self.baton("run", "feature: add a share button to recipes")
        _, p = self.rendered()
        self.assertIn("attention", p.hidden)


if __name__ == "__main__":
    unittest.main()
