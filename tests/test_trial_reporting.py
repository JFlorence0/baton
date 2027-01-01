"""Offline trial reports from the same private files as the app and usage views."""
import json
import os
import shutil
import unittest
from datetime import timedelta
from unittest import mock

from browser import Browser
from helpers import BatonTest, FAKES, LOCAL, LOCAL_MODEL
from sidebar_helpers import Made
from test_dashboard import CHROME
from test_ollama_chat import ChatPage
from test_ollama_protocol import end, frame, stream
from test_trial import GOOD, SETTINGS, START

from baton import app, cleared, config, counting, dashboard, measurements, reviewed, runs, trial


def tokens(i=10, c=5, o=5):
    return dict(input=i, cached=c, output=o)


class TrialChatUsage(ChatPage):
    settings = dict(qwen_trial=SETTINGS, chat=dict(first="gpt-6.2-sol medium", backup="sonnet medium"))

    def test_partial_codex_takeover_keeps_only_new_session_usage(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        answer = json.dumps(dict(answer=None, reason="Hand off", evidence=[]))
        for _ in range(3):
            self.simulate(stream(frame(answer), end()))
        judge = dict(do="says", text=json.dumps(dict(GOOD, usable_as_is=False, handoff_appropriate=True, problem="scope")),
                     requests=[[10, 20]])
        self.scenario(chat=[dict(do="says", text="Hosted answer", requests=[[90, 20]]),
                            dict(do="says", text="Another answer", requests=[[50, 30]]),
                            dict(do="error", requests=[[30, 10]])], review=[judge, judge, judge])
        with mock.patch.object(trial, "now", return_value=START):
            chat = self.say("Where is the project guide?")
            self.assertEqual(self.ended(chat)[-1]["text"], "Hosted answer")
            self.assertEqual(self.ended(self.say("Where is the project manual?", chat=chat))[-1]["text"], "Another answer")
            self.ended(self.say("Where are the project files?", chat=chat))
            report = self.page.state({})["plans"][-1]["trials"][0]
            saved = json.loads((self.home / "chats" / f"{chat}.json").read_text())
            first, second, failed = [m["qwen_trial"]["takeover"] for m in saved["messages"] if "qwen_trial" in m]
        self.assertEqual(second, dict(slot="first", tool="codex", model="gpt-6.2-sol", effort="medium",
                                      tokens=tokens(50, 30, 40), counted=True, finished=True))
        self.assertTrue(first["finished"])
        self.assertFalse(failed["finished"])
        self.assertFalse(failed["counted"])
        self.assertEqual(report["takeovers"], dict(tokens(170, 60, 120), complete=False))
        self.assertEqual(report["reviews"], dict(tokens(30, 60, 120), complete=True))
        self.assertEqual(report["tasks"]["project_qa"]["finished"], 2)
        self.assertEqual(counting.collect([], self.project, False)["reviews"]["n"], 3)
        turns = [m for m in saved["messages"] if m.get("qwen_trial")]
        for turn, amount in zip(turns, [90, 50, 30]):
            bill = measurements.hosted(turn, chat=saved)
            self.assertEqual(bill["input"], amount + 10)
            self.assertEqual(bill["complete"], turn is not turns[-1])
            self.assertEqual(set(measurements.phases(turn)), {"routing", "chat", "grade", "takeover"})
            self.assertIsNotNone(measurements.elapsed(turn))
            local, hosted = turn["attempts"]
            grade = turn["qwen_trial"]["reviewer"]["timing"]
            self.assertLessEqual(local["timing"]["ended"], grade["started"])
            self.assertLessEqual(grade["ended"], hosted["timing"]["started"])


class Records(Made, BatonTest):
    """Makes saved trial attempts, for the tests here and those of the scorecard."""
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        env = mock.patch.dict(os.environ, self.env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        clock = mock.patch.object(trial, "now", return_value=START)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.set_config(qwen_trial=SETTINGS)
        self.cfg = config.load(self.project)
        self.page = None

    def state_of_page(self):
        if not self.page:
            self.page = app.App(self.project)
            self.addCleanup(self.page.chats.close)
        return self.page.state({})

    def activity(self):
        return self.state_of_page()["plans"][-1]

    def report(self):
        return self.activity()["trials"][0]

    def event(self, source, task="project_qa", attempt=None, **changes):
        kind = "worker" if attempt else "shadow" if task == "shadow_route" else "chat"
        event = trial.begin(self.cfg, kind, task, source, attempt=attempt, turn="m1" if kind == "chat" else None)
        if kind == "shadow":  # these stand for guesses saved while they were still graded, which must still read
            event["reviewer"] = trial.begin(self.cfg, "worker", "docs", source, attempt=1)["reviewer"]
        event["reviewer"].update(status="ok", tokens=tokens(), counted=True)
        reason = "private shadow judgment" if kind == "shadow" else "Codex's reason"
        event.update(judgment=trial.score(dict(GOOD, reason=reason)), outcome="answer" if kind == "chat" else "done")
        event.update(changes)
        return event

    def chat(self, name, event, title="Question", **more):
        replies = [dict(at=START.timestamp(), turn="m1", model=LOCAL, **tokens(80, 0, 10))]
        handoff = bool(event.get("handoff_to"))
        if handoff:
            replies.append(dict(at=START.timestamp(), turn="m1", model=event["handoff_to"], **tokens(100, 20, 30)))
        turn = dict(text="private prompt", qwen_trial=event,
                    local_chat=dict(model=LOCAL, outcome="rerouted" if handoff else "local"))
        self.make_chat(name, title, says=[("you", turn), ("chat", dict(model=replies[-1]["model"], text="Answer"))],
                       replies=replies, **more)

    def historical_chat(self, name, amount, **more):
        at = START.timestamp() - 3600
        with mock.patch("time.time", return_value=at):
            self.make_chat(name, "History", says=[("you", "Where is the project guide?"), ("chat", "Here")], ago=0,
                           replies=[dict(at=at + .0015, model="sonnet medium", **tokens(amount, 0, 0))], **more)

    def job(self):
        first = self.event("work", "docs", 1)
        first["reviewer"]["review_ref"] = first["event_id"]
        second = self.event("work", "docs", 2, outcome="handoff", handoff_to="sonnet medium")
        review = dict(tool="codex", model="gpt-6.2-sol", state="done", tokens=tokens(), counted=True,
                      trial_event_id=first["event_id"])
        shadow = self.event("work", "shadow_route", agreement=False, tokens=tokens(40, 10, 5), counted=True,
                            recommendation={"reason": "private evidence"})
        base = dict(plan="first", tool="ollama", model=LOCAL_MODEL, effort="default", tokens=tokens(20, 8, 2),
                    started="2026-12-31T00:00:00", files=[], tests=[], messages=[], outcome="done", counted=True)
        attempts = [dict(base, n=1, trial=first), dict(base, n=2, trial=second, fixes=True),
                    dict(base, n=3, tool="claude", model="sonnet", effort="medium", fixes=True, tokens=tokens(100, 20, 30),
                         extra=dict(helpers=tokens(1, 2, 3)))]
        self.make_run("work", "Edit README.md", attempts=attempts, trial_shadow=shadow, reviews=[review],
                      counted=runs.COUNTED, created=START.timestamp())
        return base


class Reporting(Records):
    def test_worker_takeover_records_only_launched_successors(self):
        event = self.event("work", "docs", 1, outcome="handoff", handoff_to="sonnet medium")
        pending = dict(tool="claude", model="sonnet", plan="backup", effort="medium",
                       outcome="error", tokens=tokens(), counted=True, launched=False)
        state = dict(attempts=[dict(tool="ollama", trial=event), pending])
        trial.record_takeovers(state, "error")
        self.assertNotIn("takeover", event)
        failed = dict(pending, launched=True)
        finished = dict(failed, outcome="done", tokens=tokens(100, 10, 1))
        state["attempts"].extend([failed, finished])
        trial.record_takeovers(state, "done")
        self.assertTrue(event["takeover"]["finished"])
        self.assertEqual(event["takeover"]["tokens"], tokens(110, 15, 6))

    def test_only_intentionally_ungraded_results_have_no_grade_and_no_missing_count(self):
        report = trial.Report(self.cfg)
        for n, status in enumerate(("ok", "unsampled", "unavailable")):
            event = self.event(str(n), "bulk", 1)
            if status != "ok":
                event.update(judgment=None)
                event["reviewer"].update(status=status, tokens=tokens(0, 0, 0), counted=True)
            if status == "unsampled":
                event.update(pilot=dict(version=1, mode="unsampled", verification=dict(version=1, outcome="passed")))
            report.event(event, "worker", dict(project=self.cfg["project"], kind="job", id=str(n), task="Swap"))
        card = trial.scorecard([report])
        self.assertEqual(card["pilot"]["verified"], 1)
        self.assertEqual(len(card["recent"]), 1)
        for row in (card["top"], card["rows"][0]):
            self.assertEqual((row["attempts"], row["graded"], row["unsampled"], row["missing"], row["passed"]),
                             (3, 1, 1, 1, 1))
            self.assertEqual(row["average"], 9)

    def test_attempts_and_shared_review_once_and_positive_net_per_job(self):
        base = self.job()
        hosted = dict(base, n=1, tool="claude", model="sonnet", tokens=tokens(200, 80, 20))
        for name, task in [("earlier", "Edit README.md"), ("unrelated", "Update backend APIs")]:
            self.make_run(name, task, counted=runs.COUNTED, attempts=[hosted], created=START.timestamp() - 1000,
                          sorter_sensitive=False)
        self.make_run("old", "Older Qwen", attempts=[base])
        self.assertEqual((self.activity()["local"], self.activity()["total"]), (1, 2))
        report = self.report()
        docs, shadow = (report["tasks"][k] for k in ("docs", "shadow_route"))
        self.assertEqual((docs["attempts"], docs["judged"], docs["finished"], docs["handoffs"]), (2, 2, 1, 1))
        self.assertEqual((shadow["agreed"], shadow["compared"]), (0, 1))
        self.assertEqual(report["reviews"], dict(tokens(30, 15, 15), complete=True))
        self.assertEqual(report["hosted"], dict(tokens(131, 37, 48), complete=True))
        self.assertEqual(report["takeovers"], dict(tokens(101, 22, 33), complete=True))
        self.assertEqual(report["local"], dict(tokens(80, 26, 9), complete=True))
        self.assertEqual((docs["baseline_n"], docs["net"], report["net"]), (1, 104, 84))
        run = runs.Run(self.home / "runs" / "work")
        self.assertEqual(len(reviewed.all_of(run.state)), 1)
        self.assertEqual(counting.collect([run], self.project, False)["reviews"], dict(tokens(30, 15, 15), n=3, unknown=0))
        self.assertEqual(counting.collect([run], self.project, False)["sorter"]["input"], 40)
        self.assertEqual(counting.collect([run, run], self.project, False), counting.collect([run], self.project, False))
        self.assertIn("30 · 15 · 15", "\n".join(counting.of_run(run, str)))
        plans = self.page.watch.plans(str(self.project), [run, run])[0]
        self.assertEqual(plans[-1]["trials"][0]["reviews"], report["reviews"])

    def test_chat_zero_missing_and_negative_net_with_cached_reads(self):
        self.historical_chat("a", 40)
        self.historical_chat("b", 60)
        self.historical_chat("incomplete", None)
        zero = trial.score(dict(GOOD, correctness=0, evidence=0, scope=0, completeness=0, usable_as_is=False,
                                correction="private correction", handoff_appropriate=False, problem="evidence"))
        self.chat("one", self.event("one", judgment=zero, outcome="handoff", handoff_to="sonnet medium"),
                  trial_failed=[dict(turn="m1", at=START.timestamp(), model="sonnet medium", tokens=tokens(), counted=True)])
        self.chat("two", self.event("two"))
        invalid = self.event("three", judgment=None)
        invalid["reviewer"]["status"] = "invalid"
        self.chat("three", invalid)
        report = self.report()
        row = report["tasks"]["project_qa"]
        self.assertEqual((row["attempts"], row["judged"], row["missing"], row["average"]), (3, 2, 1, 4.5))
        self.assertEqual((row["usable"], row["corrections"], row["handoffs"], row["assessed"], row["appropriate"]), (1, 1, 1, 1, 0))
        self.assertEqual((row["baseline_n"], row["baseline_tokens"], report["net"]), (2, 100, -80))
        self.assertEqual(row["takeovers"], dict(tokens(110, 25, 35), complete=True))
        self.job()  # with a shadow recommendation
        shown = json.dumps(self.activity())
        self.assertIn("Codex's reason", shown)  # the recent grades show it, but no prompt, correction or shadow evidence
        self.assertNotIn("private ", shown)
        self.assertEqual(counting.collect([], self.project, False, START.timestamp())["reviews"]["n"], 3)
        self.assertEqual(counting.collect([], self.project, False, START.timestamp() + 1)["reviews"]["n"], 0)

    def test_partial_measurements_unavailable_and_no_comparable_history(self):
        self.historical_chat("hosted", 100)
        event = self.event("cut", judgment=None)
        event["reviewer"].update(status="interrupted", counted=False, tokens=tokens(30, 10, 0))
        self.chat("cut", event)
        event = self.event("off", "script_qa", judgment=None)
        event["reviewer"].update(status="unavailable", skip="off", tokens=tokens(0, 0, 0))
        self.chat("off", event)
        report = self.report()
        self.assertIsNone(report["net"])
        self.assertEqual(report["reviews"], dict(tokens(30, 10, 0), complete=False))
        for row in report["tasks"].values():
            self.assertIsNone(row["average"])
            self.assertIsNone(row["net"])
            self.assertEqual((row["missing"], row["usable"]), (1, 0))
        self.assertEqual(report["tasks"]["script_qa"]["baseline_n"], 0)
        self.assertEqual(counting.collect([], self.project, False)["reviews"], dict(tokens(30, 10, 0), n=1, unknown=1))

    def test_problems_and_stops_are_counted_and_saved_grades_without_a_problem_read(self):
        old = self.event("old")
        del old["judgment"]["problem"], old["stopped"]
        self.chat("old", old)
        failed = self.event("cut", outcome="handoff", stopped="timed_out", judgment=trial.score(
            dict(GOOD, usable_as_is=False, problem="completeness")))
        self.chat("cut", failed)
        row = self.report()["tasks"]["project_qa"]
        self.assertEqual((row["judged"], row["missing"]), (2, 0))
        self.assertEqual((row["problems"], row["stops"]), ({"completeness": 1}, {"timed_out": 1}))

    def test_a_new_routing_guess_is_compared_but_neither_graded_nor_missing(self):
        event = trial.begin(self.cfg, "shadow", "shadow_route", "guess")
        self.assertNotIn("reviewer", event)
        event.update(outcome="route", agreement=True, tokens=tokens(), counted=True)
        self.make_run("guess", "Routing", trial_shadow=event)
        report = self.report()
        row = report["tasks"]["shadow_route"]
        self.assertEqual((row["compared"], row["agreed"], row["judged"], row["missing"]), (1, 1, 0, 0))
        self.assertEqual(report["reviews"], dict(tokens(0, 0, 0), complete=True))
        self.assertEqual(report["hosted"], dict(tokens(0, 0, 0), complete=True))
        [shown] = self.activity()["scorecard"]["rows"]
        self.assertEqual((shown["compared"], shown["agreed"], shown["missing"]), (1, 1, 0))
        self.assertEqual(counting.collect([], self.project, False)["reviews"]["n"], 0)

    def test_duplicate_event_and_other_windows_are_separate(self):
        event = self.event("once")
        self.make_chat("once", "Attempts", says=[("you", dict(text="test", qwen_trial=event))] * 2)
        self.set_config(qwen_trial=dict(SETTINGS, starts_at="2027-02-01T00:00:00Z"))
        current, previous = self.activity()["trials"]
        self.assertEqual((current["status"], current["tasks"]), ("scheduled", {}))
        self.assertEqual((previous["status"], previous["tasks"]["project_qa"]["attempts"]), ("disabled", 1))
        self.assertEqual(counting.collect([], self.project, False)["reviews"]["n"], 1)

    def test_project_deletion_exclusions_expiry_and_early_disable(self):
        other = self.tmp / "other"
        other.mkdir()
        self.chat("here", self.event("here"))
        self.chat("there", self.event("there"), project=str(other))
        self.historical_chat("other-baseline", 500, project=str(other))
        self.make_run("excluded", "API", trial_exclusions=[dict(starts_at=SETTINGS["starts_at"], reason="excluded_work")])
        self.make_run("deleted", "Deleted", binned=True, trial_shadow=self.event("deleted", "shadow_route"))
        self.assertIsNone(self.report()["net"])
        self.assertEqual(self.report()["status"], "active")
        self.assertEqual(self.report()["exclusions"], {trial.EXCLUSION_REASONS["excluded_work"]: 1})
        self.assertEqual(self.report()["tasks"]["project_qa"]["attempts"], 1)
        self.clock.return_value = START + timedelta(days=30)
        self.assertEqual(self.report()["status"], "expired")
        self.assertEqual(self.report()["expires_at"], "2027-01-30T00:00:00Z")
        self.clock.return_value = START
        self.set_config(qwen_trial=None)
        self.assertEqual(self.report()["status"], "disabled")
        self.page.delete({"chats": [{"id": "here"}]})
        self.assertEqual(self.report()["tasks"], {})
        self.assertEqual(counting.collect([], self.project, False)["reviews"]["n"], 1)
        self.assertEqual(counting.collect([], self.project, True)["reviews"]["n"], 2)

    def test_clearing_drops_evidence_keeps_usage_and_no_duplicate_charges(self):
        self.job()
        self.chat("chat", self.event("chat"), trial_failed=[dict(turn="m1", at=START.timestamp(), model="sonnet medium",
                                                               tokens=tokens(), counted=False)])
        folder = self.home / "runs" / "work"
        path = self.home / "chats" / "chat.json"
        def totals():
            data = dashboard.collect(self.project, self.cfg, START.timestamp() + 10)
            return counting.collect(runs.all_runs(), self.project, False), data["runs"][0]["reviews"], data["calls"]
        before = totals()
        self.assertEqual(before[0]["reviews"]["n"], 4)
        self.assertEqual(sum(c["kind"] == "reviews" for c in before[2]), 1)
        for _ in range(2):
            cleared.clear_run(folder)
            cleared.clear_chat(path)
            self.assertEqual(totals(), before)
        for file in (folder / "state.json", path):
            for text in ("private ", "judgment", "event_id", "recommendation", "trial_shadow"):
                self.assertNotIn(text, file.read_text())
        self.assertEqual(self.report()["tasks"], {})
        self.assertEqual((self.activity()["scorecard"]["rows"], self.activity()["scorecard"]["recent"]), ([], []))

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_expanded_panel_on_desktop_and_phone(self):
        self.job()
        self.make_usage()
        self.clock.return_value = START + timedelta(days=30)
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = ("window.state = " + json.dumps(self.state_of_page()) + ";"
                  "window.fetch = async () => ({ok: true, json: async () => structuredClone(window.state)});")
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        page.js("document.getElementById('usage').click()")
        page.wait("!!document.querySelector('#usage-more.open .trial-panel')")
        page.js("document.querySelector('.trial-panel summary').click()")
        page.wait("!!document.querySelector('#usage-more.open .trial-panel details[open]')")
        body = page.js("document.querySelector('.trial-panel').innerText")
        for part in ("No Qwen trial is on in this project.", "Not enough data", "Qwen trial · expired", "2027-01-30", "Routing agreement", "Codex reviews", "60", "Net savings cannot yet be estimated"):
            self.assertIn(part, body)
        for width in (1500, 390):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            page.wait("""(() => {
              const box = document.getElementById('usage-more'), b = box.getBoundingClientRect();
              return b.left >= 0 && b.right <= innerWidth && b.bottom <= innerHeight && box.scrollWidth <= box.clientWidth;
            })()""")
        page.js("delete window.state.plans[2].trials")
        page.wait("!document.querySelector('#usage-more .trial-panel details')")
        self.assertIn("handled locally", page.js("document.getElementById('usage-more').innerText"))
