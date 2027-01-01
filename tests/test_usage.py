"""`baton usage` and `baton show`: read-only, no worker, no model call, and only what the tools reported."""
import builtins
import json
import os
import re
import sys
import time

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))

HOUR, DAY = 3600, 86400


class UsageTest(BatonTest):
    def usage(self, *args):
        before = len(self.calls())
        code, out = self.baton("usage", *args)
        self.assertEqual(len(self.calls()), before, "usage must not start a worker or ask a model")
        self.assertEqual(code, 0, out)
        return out

    def plan_line(self, out, tool):
        return next(line for line in out.splitlines() if line.strip().startswith(tool))


class PlanUsage(UsageTest):
    def test_unknown_when_no_tool_has_reported(self):
        out = self.usage()
        self.assertIn("claude unknown: no report yet", " ".join(self.plan_line(out, "claude").split()))
        self.assertIn("codex unknown: no report yet", " ".join(self.plan_line(out, "codex").split()))
        self.assertIn("No runs yet (this project).", out)

    def test_fresh_numbers_show_what_is_left_when_it_resets_and_how_old(self):
        self.scenario(claude=[{"do": "ok", "usage": {"five_hour": [12, HOUR], "seven_day": [40, 3 * DAY]}}],
                      codex=[{"do": "ok", "usage": {"five_hour": [6, HOUR], "seven_day": [1, 5 * DAY]},
                              "usage_age": 2 * HOUR + 60}])
        self.baton("run", "feature: add a share button to recipes")
        run_id = self.state()["id"]
        self.baton("run", "small: add a servings label")
        out = self.usage()
        claude, codex = self.plan_line(out, "claude"), self.plan_line(out, "codex")
        self.assertIn("5-hour: 88% left (12% used), resets", claude)
        self.assertIn("weekly: 60% left (40% used), resets", claude)
        self.assertIn(f"reported just now in run {run_id}", claude)
        self.assertIn("5-hour: unknown (it was 6% used, but that window reset at", codex)  # reset an hour after a 2h-old report
        self.assertIn("weekly: 99% left (1% used), resets", codex)
        self.assertIn("reported 2h ago in Codex's session files", codex)

    def test_old_numbers_are_never_carried_past_their_reset(self):
        self.scenario(claude=[{"do": "ok", "usage": {"five_hour": [30, -60], "seven_day": [50, DAY]}}])
        self.baton("run", "feature: add a share button to recipes")
        path = self.runs()[-1] / "state.json"
        state = json.loads(path.read_text())
        state["attempts"][0]["plan_usage"]["at"] -= 3 * DAY  # as if this was the last report, three days ago
        path.write_text(json.dumps(state))
        claude = self.plan_line(self.usage(), "claude")
        self.assertIn("5-hour: unknown (it was 30% used, but that window reset at", claude)
        self.assertIn("weekly: 50% left", claude)
        self.assertIn("reported 3d ago", claude)

    def test_a_report_without_windows_is_unknown(self):
        self.scenario(claude=[{"do": "ok", "usage": {}}])
        self.baton("run", "feature: add a share button to recipes")
        claude = self.plan_line(self.usage(), "claude")
        self.assertIn("5-hour: unknown · weekly: unknown · reported just now", claude)

    def test_the_newest_report_wins(self):
        self.scenario(claude=[{"do": "ok", "usage": {"five_hour": [10, HOUR], "seven_day": [10, DAY]}},
                              {"do": "ok", "usage": {"five_hour": [20, HOUR], "seven_day": [25, DAY]}}])
        self.baton("run", "feature: add a share button to recipes")
        self.baton("run", "feature: add a shopping list export")
        claude = self.plan_line(self.usage(), "claude")
        self.assertIn("5-hour: 80% left", claude)
        self.assertIn("weekly: 75% left", claude)

    def test_damaged_codex_session_lines_are_skipped(self):
        folder = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "22"
        folder.mkdir(parents=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 5 * 60))
        good = {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 42.0, "window_minutes": 300, "resets_at": int(time.time() + HOUR)},
            "secondary": {"used_percent": 9.0, "window_minutes": 10080, "resets_at": int(time.time() + DAY)}}}}
        (folder / "rollout-x.jsonl").write_text(json.dumps(good) + "\n" + '{"rate_limits": broken\n'
                                                + json.dumps({"timestamp": "not a time", "payload": {"rate_limits": {}}}) + "\n")
        codex = self.plan_line(self.usage(), "codex")
        self.assertIn("5-hour: 58% left (42% used)", codex)
        self.assertIn("weekly: 91% left (9% used)", codex)
        self.assertIn("reported 5m ago", codex)

    def codex_file(self, name, *reports):
        """A Codex session file; each report is (seconds ago, 5-hour % used or None for a line without numbers)."""
        folder = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "26"
        folder.mkdir(parents=True, exist_ok=True)
        rows = []
        for age, used in reports:
            windows = {"primary": None, "secondary": None} if used is None else {
                "primary": {"used_percent": used, "window_minutes": 300, "resets_at": int(time.time() + HOUR)},
                "secondary": {"used_percent": 18.0, "window_minutes": 10080, "resets_at": int(time.time() + DAY)}}
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - age))
            rows.append(json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": windows}}))
        (folder / f"rollout-{name}.jsonl").write_text("\n".join(rows) + "\n")

    def hit_limit(self, tool, age):
        self.home.mkdir(parents=True, exist_ok=True)
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - age))
        with open(self.home / "limits.jsonl", "a") as f:
            f.write(json.dumps({"tool": tool, "resets": "at 11:26 AM", "time": when}) + "\n")

    def test_the_empty_line_codex_ends_with_at_a_limit_doesnt_hide_the_numbers(self):
        self.codex_file("a", (130, 99.0), (121, 100.0), (120, None))
        self.codex_file("b", (60, None))  # a newer session that was refused straight away: no numbers at all
        codex = self.plan_line(self.usage(), "codex")
        self.assertIn("5-hour: 0% left (100% used), LIMIT HIT, resets", codex)
        self.assertIn("weekly: 82% left (18% used), resets", codex)
        self.assertIn("reported 2m ago", codex)

    def test_only_empty_lines_are_still_unknown(self):
        self.codex_file("a", (60, None))
        self.assertIn("5-hour: unknown · weekly: unknown · reported 1m ago", self.plan_line(self.usage(), "codex"))

    def test_a_limit_a_run_hit_is_shown_until_a_newer_report(self):
        self.codex_file("a", (121, 99.0), (120, None))
        self.hit_limit("codex", 119)
        out = self.usage()
        self.assertRegex(self.plan_line(out, "codex"), r"1% left \(99% used\), resets .* · hit its usage limit .* \(resets at 11:26 AM\)$")
        self.assertNotIn("hit its usage limit", self.plan_line(out, "claude"))
        self.codex_file("b", (30, 2.0))
        self.assertNotIn("hit its usage limit", self.plan_line(self.usage(), "codex"))

    def test_only_session_files_are_read_and_nothing_goes_online(self):
        from baton import usage
        codex_home = self.tmp / "user" / ".codex"
        (codex_home / "sessions").mkdir(parents=True)
        (codex_home / "auth.json").write_text('{"tokens": "secret"}')
        opened, real_open = [], builtins.open
        builtins.open = lambda path, *a, **k: opened.append(str(path)) or real_open(path, *a, **k)
        try:
            os.environ["CODEX_HOME"] = str(codex_home)
            usage.codex_report()
        finally:
            builtins.open = real_open
            del os.environ["CODEX_HOME"]
        self.assertFalse([p for p in opened if "/sessions/" not in p], opened)
        serves = ("from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n", "from urllib.parse import parse_qs, urlsplit\n")
        for source in (ROOT / "baton").glob("*.py"):
            text = source.read_text()
            if source.name == "app.py":  # it answers this computer's browser; nothing in it can call out
                for line in serves:
                    text = text.replace(line, "")
            if source.name == "config.py":  # it only takes an address apart; anything else from urllib still fails
                text = text.replace("from urllib.parse import urlsplit\n", "")
            if source.name == "update.py":  # it asks its own trial page on this computer, and nothing else
                self.assertEqual(set(re.findall(r"http\.client\.\w+(?:\([^,)]*)?", text)), {'http.client.HTTPConnection("127.0.0.1"', "http.client.HTTPException"})
                text = text.replace("import http.client\n", "")
            if source.name == "ollama.py":  # it asks the Ollama on this computer, and nothing else
                self.assertEqual(set(re.findall(r"http\.client\.\w+(?:\([^,)]*)?", text)), {"http.client.HTTPConnection(HOST", "http.client.HTTPException"})
                self.assertEqual(re.findall(r"^.*\bHOST\b.*=.*$", text, re.M)[0], 'HOST, PORT = "127.0.0.1", 11434')
                self.assertEqual(set(re.findall(r"\bsocket\.\w+", text)), {"socket.timeout"})
                text = text.replace("import http.client\n", "").replace("import socket\n", "")
            if source.name == "compose.py":  # a private pair between its own helper and the shell it started, without an address
                self.assertEqual(set(re.findall(r"\bsocket\.\w+(?:\(\w*)?", text)),
                                 {"socket.socket(fileno", "socket.socketpair(", "socket.SHUT_WR", "socket.SHUT_RDWR"})
                text = text.replace("import socket\n", "")
            self.assertNotRegex(text, r"\b(import (socket|urllib|http|requests|ssl)|from (urllib|http))\b", source.name)


class RunsInThePeriod(UsageTest):
    def test_counts_by_tool_and_model_with_handoffs_moves_up_and_failures(self):
        self.scenario(claude=["limit_midway", "checks_fail", "checks_fail", "ok"], codex=["ok", "error"])
        self.baton("run", "feature: add a share button to recipes")   # claude limit, codex takes over
        self.baton("run", "feature: add a shopping list export")       # sonnet fails twice, opus moves up
        self.baton("run", "small: add a servings label to every recipe card")  # codex: an ordinary error
        out = self.usage()
        self.assertIn("Runs in the last 7 days (this project): 3", out)
        rows = {tuple(line.split()[:2]): line.split()[2:] for line in out.splitlines() if line.startswith("  c")}
        self.assertEqual(rows[("claude", "claude-sonnet-5-6")][:2], ["2", "3"])   # runs, tries
        self.assertEqual(rows[("claude", "claude-opus-5-6")][:2], ["1", "1"])
        self.assertEqual(rows[("codex", "gpt-6.2-sol")][:2], ["2", "2"])
        self.assertIn("handoffs 1 · moves up 1 · failures 1 (error 1) · waiting for you 0", out)
        last = out.split("Last 3 runs (this project; `baton show <id>` for the evidence):\n")[1].splitlines()
        self.assertEqual(len(last), 3)
        self.assertRegex(last[0], r"^  \d\d-\d\d \d\d:\d\d  add a servings label to every…  small\s+gpt-6.2-sol\s+none run\s+error\s+\d{8}-\d{6}-\w{4}$")
        self.assertRegex(last[1], r"add a shopping list export\s+feature\s+claude-opus-5-6\s+passed\s+done\s+\d{8}-\d{6}-\w{4}$")
        self.assertRegex(last[2], r"add a share button to recipes\s+feature\s+gpt-6.2-sol\s+passed\s+done\s+\d{8}-\d{6}-\w{4}$")

    def test_the_period_and_the_last_ten(self):
        for i in range(12):
            self.baton("run", f"small: recipe fix {i}")
        path = self.runs()[0] / "state.json"
        state = json.loads(path.read_text())
        state["created"] -= 10 * DAY
        path.write_text(json.dumps(state))
        out = self.usage()
        self.assertIn("Runs in the last 7 days (this project): 11", out)
        self.assertIn("Runs in the last 30 days (this project): 12", self.usage("--days", "30"))
        last = out.split("Last 10 runs (this project; `baton show <id>` for the evidence):\n")[1].splitlines()
        self.assertEqual(len(last), 10)
        self.assertIn("recipe fix 11", last[0])

    def test_other_projects_only_with_all(self):
        other = self.tmp / "other"
        (other / ".git").mkdir(parents=True)
        self.baton("run", "small: fix the pantry list", cwd=other)
        self.assertIn("(this project): 0", self.usage())
        self.assertIn("(all projects): 1", self.usage("--all"))

    def test_no_claims_about_money_or_savings(self):
        self.baton("run", "small: add a servings label")
        out = self.usage().lower()
        for word in ("saved", "saving", "$", "cost", "cheaper", "money"):
            self.assertNotIn(word, out)

    def test_bad_days_is_one_line(self):
        code, out = self.baton("usage", "--days", "0")
        self.assertEqual((code, out.strip()), (2, "baton: --days should be 1 or more"))


class Show(BatonTest):
    def show(self, run_id=None):
        before = len(self.calls())
        state_file = self.runs()[-1] / "state.json"
        mtime = state_file.stat().st_mtime
        code, out = self.baton("show", run_id or self.state()["id"])
        self.assertEqual(len(self.calls()), before, "show must not start a worker or ask a model")
        self.assertEqual(state_file.stat().st_mtime, mtime, "show must not change the run")
        return code, out

    def test_the_proof_for_a_normal_run(self):
        self.baton("run", "feature: add a share button to recipes")
        s = self.state()
        code, out = self.show()
        self.assertEqual(code, 0, out)
        self.assertIn(f"run {s['id']} · feature · done", out)
        self.assertIn("mismatches: none", out)
        self.assertIn("route: feature, because named at the start of the task", out)
        self.assertIn("1. first    asked for sonnet medium (claude); Claude Code reported claude-sonnet-5-6", out)
        self.assertIn(f"session {s['sessions']['first']} · done", out)
        self.assertIn("  " + s["attempts"][0]["files"][0], out)
        self.assertIn("  passed  npm test -- fake.test.ts", out)
        self.assertIn(f"raw log: {self.runs()[-1] / 'events.jsonl'}", out)

    def test_a_claude_model_mismatch_is_marked(self):
        self.scenario(claude=[{"do": "ok", "ran_as": "claude-sonnet-5-5"}])
        self.baton("run", "feature: add a share button to recipes")
        code, out = self.show()
        self.assertIn("MISMATCHES: 1, marked below", out)
        self.assertIn("MISMATCH: asked for sonnet, which should be claude-sonnet-5-6, but Claude Code reported claude-sonnet-5-5", out)

    def test_a_codex_model_and_effort_mismatch_is_marked(self):
        self.scenario(codex=[{"do": "ok", "ran_as": "gpt-6-luna", "ran_effort": "low"}])
        self.baton("run", "small: add a servings label")
        code, out = self.show()
        self.assertIn("MISMATCHES: 2, marked below", out)
        self.assertIn("MISMATCH: asked for gpt-6.2-sol, but Codex reported gpt-6-luna", out)
        self.assertIn("MISMATCH: asked for effort medium, but Codex reported low", out)

    def test_a_model_the_tool_never_reported_is_unconfirmed_not_matched(self):
        self.scenario(codex=[{"do": "ok", "no_session_file": True}])
        self.baton("run", "small: add a servings label")
        code, out = self.show()
        self.assertIn("Codex's session file didn't name a model (unconfirmed)", out)
        self.assertNotIn("reported gpt-6.2-sol", out)

    def test_handoff_and_move_up_are_shown_with_both_sessions(self):
        self.scenario(claude=["limit_midway", "checks_fail", "checks_fail", "ok"], codex=["ok"])
        self.baton("run", "feature: add a share button to recipes")
        s = self.state()
        code, out = self.show()
        self.assertIn("handoff: took over from sonnet medium (claude) when its usage limit ran out", out)
        self.assertIn(s["sessions"]["first"], out)
        self.assertIn(s["sessions"]["backup"], out)
        self.baton("run", "feature: add a shopping list export")
        code, out = self.show()
        self.assertIn("moved up from sonnet medium (claude) after failed checks", out)

    def test_tests_the_sandbox_stopped_are_listed_as_not_run(self):
        self.scenario(codex=[{"do": "ok", "db": "blocked", "says_not_run": True}])
        self.baton("run", "small: recipe search returns deleted recipes")
        code, out = self.show()
        self.assertIn("  NOT RUN cd api && pytest tests/test_recipe_search.py", out)
        self.assertIn("not run here, for you to run:\n  cd api && pytest tests/test_recipe_search.py", out)

    def test_finding_the_run(self):
        self.baton("run", "feature: add a share button to recipes", env={"BATON_RUN_ID": "20261222-120000-ab12"})
        code, out = self.show("20261222-12")
        self.assertEqual(code, 0, out)
        code, out = self.show("ab12")
        self.assertEqual(code, 2)
        self.assertEqual(out.strip().splitlines()[0][:23], "baton: no run 'ab12'. G")
        other = self.tmp / "other"
        other.mkdir()
        code, out = self.baton("show", "20261222-120000-ab12", cwd=other)
        self.assertEqual(code, 0, out)  # show is read-only, so a run from any project is fine
