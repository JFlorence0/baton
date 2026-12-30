"""Usage gaps take precedence over the route's usual balancing rules, once per run."""
import json
import time
import unittest

from helpers import BatonTest

MIN, HOUR, DAY = 60, 3600, 86400
ROUTES = {
    "hard":    {"use_for": "sync, auth, payments", "first": "opus high", "backup": "gpt-6.3-astra high", "cost": 5, "balance": "no"},
    "art":     {"use_for": "illustration batches", "first": "opus medium", "backup": "stop", "cost": 4, "balance": "ask"},
    "feature": {"use_for": "features", "first": "sonnet medium", "backup": "gpt-6.2-sol medium", "cost": 3, "balance": "yes", "escalate": "opus medium"},
    "small":   {"use_for": "scoped fixes, tests", "first": "gpt-6.2-sol medium", "backup": "sonnet low", "cost": 2, "balance": "yes"},
    "bulk":    {"use_for": "renames", "first": "gpt-6-luna medium", "backup": "haiku medium", "cost": 1},
}
CALM = ((10, 3 * HOUR), (10, 5 * DAY))  # 10% used of each window, 2 days into the week: not running high


class BalanceTest(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(routes=ROUTES)

    def claude_numbers(self, five, weekly, age=0):
        """As if Claude Code reported these `age` seconds ago: (percent used, seconds until reset) per window."""
        at = time.time() - age
        windows = {name: {"utilization": used / 100, "resetsAt": at + resets}
                   for name, (used, resets) in (("five_hour", five), ("seven_day", weekly)) if used is not None}
        self.home.mkdir(parents=True, exist_ok=True)
        with open(self.home / "checks.jsonl", "a") as f:  # another project's check, so this one counts none
            f.write(json.dumps({"at": at, "tool": "claude", "model": "haiku", "effort": "low", "project": "/elsewhere",
                                "tokens": {"input": 9, "cached": 0, "output": 2}, "outcome": "ok",
                                "plan_usage": {"at": at, "info": {"unifiedWindows": windows}}}) + "\n")

    def codex_numbers(self, five, weekly, age=0):
        at = time.time() - age
        folder = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "22"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))
        limits = {"primary": {"used_percent": five[0], "window_minutes": 300, "resets_at": int(at + five[1])},
                  "secondary": {"used_percent": weekly[0], "window_minutes": 10080, "resets_at": int(at + weekly[1])}}
        line = {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}
        (folder / f"rollout-{int(at)}-{len(list(folder.iterdir()))}.jsonl").write_text(json.dumps(line) + "\n")

    def dry(self, task, *flags):
        code, out = self.baton("run", task, "--dry-run", *flags)
        self.assertEqual(code, 0, out)
        return out, self.balance_line(out)

    def balance_line(self, out):
        return next((line for line in out.splitlines() if line.startswith("balance:")), "")

    def plan_line(self, out, tool):
        return next(line for line in out.splitlines() if line.strip().startswith(tool))

    def checks_made(self):
        return len(self.calls("check"))


class UsageGap(BalanceTest):
    def test_hard_uses_codex_then_returns_to_claude_at_the_threshold(self):
        self.claude_numbers((12, 2 * HOUR), (84, DAY))
        self.codex_numbers((8, HOUR), (5, DAY))
        code, out = self.baton("run", "hard: fix login")
        self.assertEqual(code, 0, out)
        self.assertIn("balance: Claude is 84% used and Codex is 8% used, more than 20 points apart, "
                      "so starting on gpt-6.3-astra high (codex)", out)
        self.assertEqual(self.state()["attempts"][0]["tool"], "codex")
        self.assertEqual(self.checks_made(), 0)
        self.claude_numbers((28, 2 * HOUR), (12, DAY))
        self.assertIn("within 20 points, so starting on opus high (claude)", self.dry("hard: fix login")[1])

    def test_codex_first_without_route_setting_and_neither_running_high(self):
        self.claude_numbers((5, 2 * HOUR), (15, DAY))
        self.codex_numbers((36, HOUR), (10, DAY))
        self.assertIn("more than 20 points apart, so starting on haiku medium (claude)", self.dry("bulk: rename a")[1])
        self.assertIn("so starting on sonnet low (claude)", self.dry("small: rename a")[1])
        self.set_config(balance={"max_gap": 21})
        self.assertIn("so starting on gpt-6-luna medium (codex)", self.dry("bulk: rename a")[1])

    def test_fuller_backup_cannot_win_on_one_window_and_is_not_counted_as_a_shift(self):
        # Weekly is ahead of pace on Claude. Codex has more weekly room, but is nearly out for five hours.
        self.claude_numbers((5, HOUR), (65, 3.5 * DAY + MIN))
        self.codex_numbers((95, 10 * MIN), (10, DAY))
        code, out = self.baton("run", "feature: add a timer")
        self.assertEqual(code, 0, out)
        self.assertIn("more than 20 points apart, so starting on sonnet medium (claude)", out)
        s = self.state()
        self.assertFalse(s["balance"]["shifted"])
        self.assertIn("balance (usage gap): stayed on the first choice", self.baton("show", s["id"])[1])
        self.assertIn("started on the backup by balancing 0", self.baton("usage")[1])

    def test_both_high_still_uses_the_less_used_plan(self):
        self.claude_numbers((90, HOUR), (10, DAY))
        self.codex_numbers((10, HOUR), (65, 3.5 * DAY + MIN))
        self.assertIn("more than 20 points apart, so starting on gpt-6.2-sol", self.dry("feature: add a timer")[1])

    def test_missing_windows_skip_gap_and_keep_the_route_rule(self):
        self.claude_numbers((90, HOUR), (None, DAY))
        self.codex_numbers(*CALM)
        self.assertIn("gap is unknown, so starting on opus high", self.dry("hard: fix login")[1])
        self.assertIn("Claude 5-hour is 90% used, Codex 10%, so starting on gpt-6.2-sol", self.dry("feature: add a timer")[1])
        self.claude_numbers((None, HOUR), (10, DAY))
        self.assertIn("weekly 10% used", self.dry("small: rename a")[1])
        self.assertEqual(self.checks_made(), 0)

    def test_ask_only_bypasses_hold_for_a_move_to_the_less_used_backup(self):
        self.set_config(routes=dict(ROUTES, feature=dict(ROUTES["feature"], balance="ask")))
        self.claude_numbers((81, HOUR), (10, DAY))
        self.codex_numbers(*CALM)
        self.assertIn("so starting on gpt-6.2-sol", self.dry("feature: add a timer")[1])
        self.claude_numbers((10, HOUR), (65, 3.5 * DAY + MIN))
        self.codex_numbers((95, HOUR), (10, DAY))
        self.assertEqual(self.baton("run", "feature: add a timer")[0], 5)
        self.assertFalse(self.runs())

    def test_ask_still_holds_when_the_less_used_backup_cannot_see_the_job(self):
        from picture_helpers import png
        self.set_config(routes=dict(ROUTES, feature=dict(ROUTES["feature"], balance="ask")))
        self.claude_numbers((81, HOUR), (10, DAY))
        self.codex_numbers(*CALM)
        picture = self.project / "sample.png"
        picture.write_bytes(png())
        models = self.tmp / "user" / ".codex" / "models_cache.json"
        models.write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol", "input_modalities": ["text"]}]}))
        code, out = self.baton("run", "feature: match this", "--picture", str(picture))
        self.assertEqual(code, 5, out)
        self.assertFalse(self.runs())

    def test_failed_refresh_is_not_repeated_for_the_normal_rule(self):
        self.codex_numbers((90, HOUR), (15, DAY))
        self.scenario(check=["error"])
        self.assertIn("Claude's usage is unknown", self.dry("small: rename a")[1])
        self.assertEqual(self.checks_made(), 1)

    def test_no_refresh_with_incomplete_codex_windows_or_balancing_disabled(self):
        self.codex_numbers((90, HOUR), (None, DAY))
        self.assertIn("gap is unknown, so starting on opus high", self.dry("hard: fix login")[1])
        self.codex_numbers(*CALM)
        self.dry("hard: fix login", "--no-balance")
        self.set_config(balance={"on": False})
        self.dry("feature: add a timer")
        self.assertEqual(self.checks_made(), 0)


class WhenToShift(BalanceTest):
    def setUp(self):
        super().setUp()
        self.set_config(balance={"max_gap": 0})  # isolate the running-high rules

    def test_claude_five_hour_running_high_starts_on_codex(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((22, 3 * HOUR), (10, 5 * DAY))
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        self.assertIn("balance: Claude 5-hour is 81% used, Codex 22%, so starting on gpt-6.2-sol medium (codex)", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex")), self.checks_made()), (0, 1, 0))
        s = self.state()
        self.assertTrue(s["balance"]["shifted"])
        self.assertEqual((s["attempts"][0]["plan"], s["attempts"][0]["tool"]), ("backup", "codex"))

    def test_codex_weekly_ahead_of_pace_starts_on_claude(self):
        self.codex_numbers((10, 3 * HOUR), (70, 3.5 * DAY))   # half the week gone, 70% used: 20 points ahead
        self.claude_numbers((10, 3 * HOUR), (30, 3.5 * DAY))
        code, out = self.baton("run", "small: fix the servings rounding")
        self.assertEqual(code, 0, out)
        self.assertIn("balance: Codex weekly is 70% used with 50% of the week gone, Claude 30%, "
                      "so starting on sonnet low (claude)", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))
        self.assertEqual(self.state()["attempts"][0]["model"], "sonnet")

    def test_five_hour_shifts_from_75_percent_used(self):
        self.codex_numbers((20, 3 * HOUR), (10, 5 * DAY))
        self.claude_numbers((74, 2 * HOUR), (10, 5 * DAY))
        self.assertIn("not running high, so starting on sonnet medium (claude)", self.dry("feature: add a timer")[1])
        self.claude_numbers((75, 2 * HOUR), (10, 5 * DAY))
        self.assertIn("so starting on gpt-6.2-sol medium (codex)", self.dry("feature: add a timer")[1])

    def test_weekly_shifts_from_15_points_ahead_of_pace(self):
        half = 3.5 * DAY + MIN  # just under half the week gone, so the test's own seconds don't tip it
        self.codex_numbers((10, 3 * HOUR), (10, half))
        self.claude_numbers((10, 3 * HOUR), (64, half))
        self.assertIn("not running high", self.dry("feature: add a timer")[1])
        self.claude_numbers((10, 3 * HOUR), (65, half))
        self.assertIn("Claude weekly is 65% used with 50% of the week gone, Codex 10%, so starting on gpt-6.2-sol",
                      self.dry("feature: add a timer")[1])

    def test_weekly_pace_is_ignored_in_a_windows_first_day(self):
        self.codex_numbers(*CALM)
        self.claude_numbers((10, 3 * HOUR), (40, 6.5 * DAY))  # 12 hours in, 40% used
        line = self.dry("feature: add a timer")[1]
        self.assertIn("weekly 40% used (pace ignored in a window's first day): not running high", line)
        self.assertIn("so starting on sonnet medium (claude)", line)

    def test_the_backup_needs_20_points_more_room(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((62, 3 * HOUR), (10, 5 * DAY))
        self.assertIn("but Codex 5-hour is 62% used, not 20 points less, so starting on sonnet medium (claude)",
                      self.dry("feature: add a timer")[1])
        self.codex_numbers((61, 3 * HOUR), (10, 5 * DAY))
        self.assertIn("Codex 61%, so starting on gpt-6.2-sol medium (codex)", self.dry("feature: add a timer")[1])

    def test_both_running_high_stays_on_the_first_choice_and_says_so(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((10, 3 * HOUR), (80, 3.5 * DAY))
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertIn("balance: Claude 5-hour is 81% used, and Codex weekly is 80% used with 50% of the week gone: "
                      "both are running high, so starting on sonnet medium (claude)", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))
        self.assertFalse(self.state()["balance"]["shifted"])

    def test_a_five_hour_window_about_to_reset_is_no_reason_to_shift(self):
        self.codex_numbers(*CALM)
        self.claude_numbers((90, 14 * MIN), (10, 5 * DAY))
        line = self.dry("feature: add a timer")[1]
        self.assertIn("Claude 5-hour 90% used but it resets in 13m", line)
        self.assertIn("not running high, so starting on sonnet medium (claude)", line)
        self.claude_numbers((90, 16 * MIN), (10, 5 * DAY))
        self.assertIn("so starting on gpt-6.2-sol medium (codex)", self.dry("feature: add a timer")[1])


class WhenTheFirstChoiceIsOut(BalanceTest):
    """A plan that has hit its limit can't do the work, so any room on the backup is enough."""
    def hit_limit(self, tool, age):
        self.home.mkdir(parents=True, exist_ok=True)
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - age))
        with open(self.home / "limits.jsonl", "a") as f:
            f.write(json.dumps({"tool": tool, "resets": None, "time": when}) + "\n")

    def test_codex_out_starts_on_claude_even_when_claude_is_running_high(self):
        self.codex_numbers((100, 2 * HOUR), (18, 5 * DAY))
        self.claude_numbers((80, 1 * HOUR), (10, 5 * DAY))
        code, out = self.baton("run", "small: fix the servings rounding")
        self.assertEqual(code, 0, out)
        self.assertIn("balance: Codex has hit its 5-hour limit and Claude still has room (5-hour 80% used but it resets in 59m, "
                      "weekly 10% used", out)
        self.assertIn("so starting on sonnet low (claude)", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))  # no wasted start
        self.assertTrue(self.state()["balance"]["shifted"])

    def test_claude_out_starts_on_codex(self):
        self.claude_numbers((10, 3 * HOUR), (100, 12 * HOUR))  # weekly, and only 7 points ahead of pace
        self.codex_numbers((80, 2 * HOUR), (10, 5 * DAY))
        self.assertIn("balance: Claude has hit its weekly limit and Codex still has room (5-hour 80% used",
                      self.dry("feature: add a timer")[1])

    def test_out_counts_even_when_the_window_resets_soon(self):
        self.codex_numbers((100, 10 * MIN), (10, 5 * DAY))
        self.claude_numbers(*CALM)
        self.assertIn("so starting on sonnet low (claude)", self.dry("small: fix the servings rounding")[1])

    def test_both_out_stays_on_the_first_choice(self):
        self.codex_numbers((100, 2 * HOUR), (10, 5 * DAY))
        self.claude_numbers((100, 1 * HOUR), (10, 5 * DAY))
        self.assertIn("balance: Codex has hit its 5-hour limit, and Claude has hit its 5-hour limit too, "
                      "so starting on gpt-6.2-sol medium (codex)", self.dry("small: fix the servings rounding")[1])

    def test_a_limit_a_run_hit_counts_when_the_last_number_was_just_short(self):
        self.codex_numbers((99, 2 * HOUR), (10, 5 * DAY), age=5 * MIN)
        self.claude_numbers((85, 1 * HOUR), (10, 5 * DAY))
        self.assertIn("both are running high, so starting on gpt-6.2-sol", self.dry("small: fix the servings rounding")[1])
        self.hit_limit("codex", 4 * MIN)
        self.assertIn("balance: Codex has hit its 5-hour limit and Claude still has room", self.dry("small: fix the servings rounding")[1])

    def test_limit_inferred_from_a_report_cannot_override_a_clear_gap(self):
        self.codex_numbers((76, HOUR), (10, DAY), age=5 * MIN)
        self.hit_limit("codex", 4 * MIN)
        self.claude_numbers((99, HOUR), (10, DAY))
        self.assertIn("more than 20 points apart, so starting on gpt-6.2-sol", self.dry("small: rename a")[1])
        self.assertIn("Codex has hit its limit, so starting on opus high", self.dry("hard: fix login")[1])

    def test_a_limit_whose_window_has_reset_is_over(self):
        self.codex_numbers((99, 1 * HOUR), (76, 1 * DAY), age=2 * HOUR)  # reset an hour ago; weekly is high but not out
        self.hit_limit("codex", 2 * HOUR - MIN)
        self.claude_numbers((60, HOUR), (10, DAY))
        self.assertIn("not running high, so starting on gpt-6.2-sol medium (codex)", self.dry("small: fix the servings rounding")[1])

    def test_a_usage_check_claude_refuses_means_claude_is_out(self):
        self.codex_numbers((20, 3 * HOUR), (10, 5 * DAY))
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY), age=45 * MIN)
        self.scenario(check=["limit"])
        self.assertIn("balance: Claude has hit its limit and Codex still has room (5-hour 20% used",
                      self.dry("feature: add a timer")[1])


class UnknownNumbers(BalanceTest):
    def test_no_backup_number_stays_on_the_first_choice(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.assertIn("but Codex's usage is unknown (no report yet), so starting on sonnet medium (claude)",
                      self.dry("feature: add a timer")[1])

    def test_claude_running_high_shifts_to_codex_idle_past_its_reset(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((60, 1 * HOUR), (10, 5 * DAY), age=2 * HOUR)  # its 5-hour window reset an hour ago
        code, out = self.baton("run", "feature: add a share button to recipes")
        self.assertEqual(code, 0, out)
        self.assertIn("balance: Claude is 81% used and Codex is 10% used, more than 20 points apart, "
                      "so starting on gpt-6.2-sol medium (codex)", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (0, 1))
        code, shown = self.baton("show", self.state()["id"])
        self.assertIn("codex: 5-hour 60% used but reset at", shown)
        self.assertIn("so treated as empty", shown)

    def test_codex_idle_past_its_reset_but_high_for_the_week_gets_no_shift(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((60, 1 * HOUR), (80, 3.5 * DAY + 2 * HOUR), age=2 * HOUR)  # weekly: 80% used, half the week gone
        line = self.dry("feature: add a timer")[1]
        self.assertIn("and Codex weekly is 80% used with 50% of the week gone: both are running high, "
                      "so starting on sonnet medium (claude)", line)

    def test_a_weekly_window_that_reset_also_counts_as_empty(self):
        self.claude_numbers((10, 3 * HOUR), (70, 3.5 * DAY))  # 20 points ahead of pace
        self.codex_numbers((5, 1 * HOUR), (95, 1 * HOUR), age=2 * HOUR)  # both windows reset an hour ago
        line = self.dry("feature: add a timer")[1]
        self.assertIn("Claude is 70% used and Codex is 0% used, more than 20 points apart, "
                      "so starting on gpt-6.2-sol medium (codex)", line)
        code, out = self.baton("usage")
        self.assertIn("5-hour: unknown (it was 5% used, but that window reset at", self.plan_line(out, "codex"))

    def test_the_first_choice_idle_past_its_reset_is_not_running_high(self):
        self.codex_numbers((90, 1 * HOUR), (10, 5 * DAY), age=2 * HOUR)
        self.claude_numbers(*CALM)
        self.assertIn("balance: Codex 5-hour: reset since last report, treated as empty, weekly 10% used",
                      self.dry("small: fix the servings rounding")[1])
        self.assertIn("not running high, so starting on gpt-6.2-sol medium (codex)", self.dry("small: fix the servings rounding")[1])

    def test_claude_never_reported_and_the_check_gets_nothing(self):
        self.codex_numbers(*CALM)
        self.scenario(check=["ok"])  # answers, but with no plan-usage report
        out, line = self.dry("feature: add a timer")
        self.assertIn("balance: Claude's usage is unknown (it has never reported, and the usage check got no report), "
                      "so starting on sonnet medium (claude)", line)
        self.assertEqual(self.checks_made(), 1)
        self.assertIn("dry run: only 1 usage check was asked; no worker started", out)

    def test_an_old_claude_number_is_refreshed_with_one_tiny_call(self):
        self.codex_numbers((20, 3 * HOUR), (10, 5 * DAY))
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY), age=45 * MIN)
        self.scenario(check=[{"do": "ok", "usage": {"five_hour": [30, 2 * HOUR], "seven_day": [10, 5 * DAY]}}])
        line = self.dry("feature: add a timer")[1]
        self.assertIn("balance: Claude 5-hour 30% used", line)  # the fresh number, not the old 81%
        self.assertIn("not running high", line)
        self.assertEqual(self.checks_made(), 1)
        check = self.calls("check")[0]
        self.assertEqual((check["argv"][check["argv"].index("--model") + 1], check["api_keys_seen"]), ("haiku", []))
        self.assertIn("--no-session-persistence", check["argv"])
        code, out = self.baton("usage")
        self.assertIn("usage checks (tiny Claude calls to refresh its numbers before balancing): 1 (haiku low), "
                      "1 got a report · input 1k · cached 5k · output 300", out)

    def test_a_fresh_claude_number_needs_no_check(self):
        self.codex_numbers((20, 3 * HOUR), (10, 5 * DAY))
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY), age=10 * MIN)
        self.assertIn("so starting on gpt-6.2-sol", self.dry("feature: add a timer")[1])
        self.assertEqual(self.checks_made(), 0)

    def test_an_old_number_whose_check_fails_counts_as_unknown(self):
        self.codex_numbers((20, 3 * HOUR), (10, 5 * DAY))
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY), age=45 * MIN)
        self.scenario(check=["error"])
        self.assertIn("balance: Claude's usage is unknown (its last report is 45m old, and the usage check got "
                      "error: Error: check crashed), so starting on sonnet medium (claude)", self.dry("feature: add a timer")[1])

    def test_the_backups_old_claude_number_is_refreshed_even_when_codex_is_calm(self):
        self.claude_numbers(*CALM, age=2 * HOUR)
        self.codex_numbers(*CALM)
        self.scenario(check=[{"do": "ok", "usage": {"five_hour": [40, 2 * HOUR], "seven_day": [10, 5 * DAY]}}])
        for _ in range(2):
            self.assertIn("Claude is 40% used and Codex is 10% used", self.dry("small: fix the servings rounding")[1])
        self.assertEqual(self.checks_made(), 1)


class RouteSettings(BalanceTest):
    def high_claude_calm_codex(self):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers(*CALM)

    def test_zero_gap_restores_no_and_makes_no_check(self):
        self.set_config(balance={"max_gap": 0})
        self.codex_numbers(*CALM)  # and no Claude number at all
        out, line = self.dry("hard: fix the login token refresh")
        self.assertIn("because the hard route doesn't balance", line)
        self.assertEqual(self.checks_made(), 0)
        self.high_claude_calm_codex()
        self.baton("run", "hard: fix the login token refresh")
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))

    def test_no_check_just_for_a_gap_when_codex_is_unknown(self):
        self.assertIn("gap is unknown", self.dry("hard: fix login")[1])
        self.assertEqual(self.checks_made(), 0)

    def test_ask_stops_before_starting_when_the_plan_is_running_high(self):
        self.high_claude_calm_codex()
        code, out = self.baton("run", "art: draw the 12 holiday recipe headers")
        self.assertEqual(code, 5, out)
        self.assertIn("balance: Claude 5-hour is 81% used. The art route can't switch models partway, so baton "
                      "didn't start it. Start it anyway with --no-balance, or wait for Claude's reset (5-hour at", out)
        self.assertEqual((self.runs(), self.calls("claude"), self.calls("codex")), ([], [], []))
        code, out = self.baton("run", "art: draw the 12 holiday recipe headers", "--no-balance")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.calls("claude")), 1)

    def test_ask_starts_when_the_plan_has_room(self):
        self.claude_numbers(*CALM)
        code, out = self.baton("run", "art: draw the 12 holiday recipe headers")
        self.assertEqual(code, 0, out)
        self.assertIn("not running high, so starting on opus medium (claude)", out)

    def test_no_balance_flag_turns_it_off_for_one_run(self):
        self.high_claude_calm_codex()
        line = self.dry("feature: add a timer", "--no-balance")[1]
        self.assertEqual(line, "balance: off, because --no-balance was given for this run.")
        code, out = self.baton("run", "--background", "--no-balance", "feature: add a timer")
        code, out = self.baton("wait")
        self.assertEqual(code, 0, out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex"))), (1, 0))
        self.assertEqual(self.state()["balance"]["setting"], "off")

    def test_one_config_setting_turns_it_off_everywhere(self):
        self.high_claude_calm_codex()
        self.set_config(balance={"on": False})
        self.assertEqual(self.dry("feature: add a timer")[1], "balance: off, because balance is turned off in the config.")
        self.assertEqual(self.dry("small: fix the servings rounding")[1],
                         "balance: off, because balance is turned off in the config.")

    def test_thresholds_live_in_the_config(self):
        self.high_claude_calm_codex()
        self.set_config(balance={"five_hour_high": 90, "max_gap": 80})
        self.assertIn("Claude 5-hour 81% used", self.dry("feature: add a timer")[1])
        self.assertIn("not running high", self.dry("feature: add a timer")[1])

    def test_bad_balance_settings_are_one_clear_line(self):
        for change, expected in (({"routes": dict(ROUTES, small=dict(ROUTES["small"], balance="maybe"))},
                                  "route 'small': 'balance' should be \"yes\", \"no\" or \"ask\""),
                                 ({"balance": {"more_room": -1}}, "balance 'more_room' should be a number, 0 or more"),
                                 ({"balance": {"max_gap": -1}}, "balance 'max_gap' should be a number, 0 or more"),
                                 ({"balance": {"max_gap": False}}, "balance 'max_gap' should be a number, 0 or more"),
                                 ({"balance": {"claude_check": "gpt-6-luna low"}}, "balance 'claude_check' should be a Claude model"),
                                 ({"balance": True}, "'balance' should be an object")):
            self.set_config(**change)
            code, out = self.baton("run", "feature: add a timer", "--dry-run")
            self.assertEqual(code, 2, out)
            self.assertIn(expected, out)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
            self.set_config(routes=ROUTES, balance={})


class OnlyWhenARunStarts(BalanceTest):
    def test_stronger_uses_the_same_plan_as_an_automatic_upgrade(self):
        self.shifted_run("error")
        code, out = self.baton("continue", "--stronger")
        self.assertEqual(code, 0, out)
        self.assertEqual([a["model"] for a in self.state()["attempts"]], ["gpt-6.2-sol", "gpt-6.3-astra"])

    def test_checks_move_up_on_the_chosen_plan_until_it_runs_out(self):
        self.claude_numbers((60, HOUR), (10, DAY))
        self.codex_numbers(*CALM)
        self.assertIn("after 2 failed checks: gpt-6.3-astra high (codex)", self.dry("feature: add a timer")[0])
        self.scenario(codex=["checks_fail", "checks_fail", "limit"], claude=["ok"])
        code, out = self.baton("run", "feature: add a timer")
        self.assertEqual(code, 0, out)
        self.assertEqual([(a["plan"], a["model"]) for a in self.state()["attempts"]],
                         [("backup", "gpt-6.2-sol"), ("backup", "gpt-6.2-sol"),
                          ("escalate", "gpt-6.3-astra"), ("first", "sonnet")])

    def test_giving_up_and_resuming_stay_on_the_less_used_plan(self):
        self.claude_numbers(*CALM)
        self.codex_numbers((60, HOUR), (10, DAY))
        self.scenario(claude=["gives_up", "needs_decision", "ok"])
        self.baton("run", "bulk: rename a")
        self.claude_numbers((95, HOUR), (10, DAY))
        code, out = self.baton("continue", self.state()["id"], "blue")
        self.assertEqual(code, 0, out)
        self.assertEqual([a["model"] for a in self.state()["attempts"]], ["haiku", "sonnet", "sonnet"])

    def test_no_upgrade_on_the_selected_tool_stops_after_failed_checks(self):
        self.set_config(routes=dict(ROUTES, hard=dict(ROUTES["hard"], backup="stop")))
        self.claude_numbers((60, HOUR), (10, DAY))
        self.codex_numbers(*CALM)
        self.scenario(codex=["checks_fail", "checks_fail"])
        code, out = self.baton("run", "feature: add a timer")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.state()["status"], "checks_failed")
        self.assertFalse(self.calls("claude"))

    def shifted_run(self, codex_step):
        self.claude_numbers((81, 2 * HOUR), (10, 5 * DAY))
        self.codex_numbers((22, 3 * HOUR), (10, 5 * DAY))
        self.scenario(codex=[codex_step, "ok"])
        return self.baton("run", "feature: add a share button to recipes")

    def test_continue_stays_on_the_same_tool(self):
        self.shifted_run("needs_decision")
        run_id = self.state()["id"]
        self.claude_numbers(*CALM)                       # now Claude has room
        self.codex_numbers((95, 3 * HOUR), (10, 5 * DAY))  # and Codex is nearly out
        code, out = self.baton("continue", run_id, "blue")
        self.assertEqual(code, 0, out)
        self.assertNotIn("balance:", out)
        self.assertEqual((len(self.calls("claude")), len(self.calls("codex")), self.checks_made()), (0, 2, 0))
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["codex", "codex"])

    def test_a_shifted_run_hands_back_to_the_first_choice_on_a_real_limit(self):
        code, out = self.shifted_run("limit")
        self.assertEqual(code, 0, out)
        self.assertIn("handing over to sonnet medium (claude)", out)
        s = self.state()
        self.assertEqual([(a["plan"], a["tool"]) for a in s["attempts"]], [("backup", "codex"), ("first", "claude")])
        self.assertEqual(s["status"], "done")

    def test_show_and_usage_include_shifted_runs_and_their_numbers(self):
        self.shifted_run("ok")
        run_id = self.state()["id"]
        code, shown = self.baton("show", run_id)
        self.assertIn("balance (usage gap): SHIFTED to the backup", shown)
        self.assertIn("  balance: Claude is 81% used and Codex is 22% used, more than 20 points apart, so starting on gpt-6.2-sol medium (codex)", shown)
        self.assertIn("    claude: 5-hour 81% used, resets", shown)
        self.assertIn("    codex: 5-hour 22% used, resets", shown)
        self.assertIn("started on the backup by balancing (see balance above)", shown)
        self.assertIn("mismatches: none", shown)
        code, used = self.baton("usage")
        self.assertIn("started on the backup by balancing 1", used)
        self.assertIn(f"    {run_id}  feature: Claude is 81% used and Codex is 22% used, more than 20 points apart", used)


if __name__ == "__main__":
    unittest.main()
