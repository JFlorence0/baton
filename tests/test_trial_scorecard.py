"""The Qwen scorecard: figures, verdicts and recent grades from saved grades, for one project and for all."""
import json
import unittest
from datetime import timedelta
from unittest import mock

from helpers import LOCAL_MODEL, OTHER_MODEL

from browser import Browser
from test_dashboard import CHROME
from test_trial import GOOD, SETTINGS, START
from test_trial_reporting import Records, tokens

from baton import app, benchmark, cleared, config, measurements, qwen_comparison, qwen_log, runs, trial

WEAK = dict(GOOD, usable_as_is=False, handoff_appropriate=True, problem="completeness")


def at(minute):
    return (START + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")


class Verdicts(unittest.TestCase):
    def test_routing_advice_uses_grade_savings_and_latency_thresholds(self):
        hosted = dict(n=10, median=100)
        def advice(median, *, n=10, passed=8, net=1):
            return trial._comparison_advice(dict(n=n, median=median), hosted, passed, 10, net, at(0), True)
        self.assertEqual(advice(150), "Prefer Qwen")
        self.assertEqual(advice(151), "Bounded trial")
        self.assertEqual(advice(201), "Keep hosted")
        self.assertEqual(advice(201, n=9), "More evidence")
        self.assertEqual(advice(90, passed=7), "Bounded trial")
        self.assertEqual(advice(90, passed=4), "Keep hosted")
        self.assertEqual(advice(90, net=-1), "Keep hosted")
        self.assertEqual(advice(90, net=None), "More evidence")

    def test_thresholds_from_the_last_twenty(self):
        def of(passed, failed, before=()):
            return trial.verdict([dict(passed=p) for p in [*before, *[True] * passed, *[False] * failed]])
        self.assertEqual(of(0, 0), ("learning", 0, 0))
        self.assertEqual(of(9, 0)[0], "learning")
        self.assertEqual(of(8, 2)[0], "trust")
        self.assertEqual(of(16, 4), ("trust", 16, 20))
        self.assertEqual(of(15, 4)[0], "mixed")  # 79%
        self.assertEqual(of(5, 5)[0], "mixed")
        self.assertEqual(of(9, 10)[0], "codex")
        self.assertEqual(of(16, 4, before=[False] * 30), ("trust", 16, 20))

    def test_problem_is_the_one_codex_named(self):
        self.assertEqual(trial.problem(trial.score(dict(WEAK, correctness=0, problem="scope"))), "scope")
        self.assertEqual(trial.problem(trial.score(dict(WEAK, usable_as_is=True))), "handoff")  # accepted, then taken over

    def test_problem_of_an_older_grade_is_the_largest_share_lost(self):
        def of(**scores):
            raw = dict(WEAK, correctness=4, evidence=2, completeness=2, scope=2) | scores
            del raw["problem"]
            return trial.problem(trial.score(raw, saved=True))
        self.assertEqual(of(correctness=3, completeness=1), "completeness")
        self.assertEqual(of(correctness=2, scope=1), "correctness")
        self.assertEqual(of(evidence=0, correctness=1), "evidence")
        self.assertEqual(of(), "handoff")
        self.assertEqual(of(completeness=1, usable_as_is=True), "handoff")  # accepted, then taken over


class Scorecards(Records):
    def setUp(self):
        super().setUp()
        self.other = self.tmp / "other"
        self.other.mkdir()
        self.other = self.other.resolve()

    def card(self, reopen=False):
        if reopen and self.page:  # chats are read once, when the app opens
            self.page.chats.close()
            self.page = None
        return self.activity()["scorecard"]

    def in_other(self, **settings):
        """The other project's own trial, and the made-up records that follow go to it."""
        (self.other / ".baton.json").write_text(json.dumps(dict(json.loads((self.project / ".baton.json").read_text()), **settings)))
        self.cfg = config.load(self.other)
        return dict(project=str(self.other))

    def work(self, name, task="docs", to=None, status="done", tasks=None, project=None, ended="done", **changes):
        """A job with one attempt by Qwen, and one by the model that took over, which ended as `ended`."""
        event = self.event(name, task, 1, **(dict(outcome="handoff", handoff_to=to) if to else {}), **changes)
        qwen = dict(plan="first", tool="ollama", model=LOCAL_MODEL, effort="default", tokens=tokens(20, 0, 0), n=1, trial=event,
                    started="2026-12-31T00:00:00", files=[], tests=[], messages=[], outcome="done", counted=True,
                    blocked=[], actions=[], errors=[], not_run=[], detail="", ended="2026-12-31T00:01:00")
        hosted = dict(qwen, n=2, tool="codex" if "codex" in (to or "") else "claude", model=(to or "").split(" ")[0], effort="medium", outcome=ended)
        del hosted["trial"]
        self.make_run(name, f"Edit {name}", status, attempts=[qwen, hosted] if to else [qwen], counted=runs.COUNTED,
                      created=START.timestamp(), tasks=tasks or {"title": "", "list": []}, project=project)

    def journey(self, name, *, local=False, files=1, charge=100, takeover=None, measured=True, counted=True,
                ordinary=False, failed=False, preparation=None, **extra):
        start = START.timestamp() + (0 if local else -300)
        timing = measurements.submission(start)
        timing.update(terminal=start + (100 if local else 90), outcome="error" if failed else "done",
                      waits=[dict(started=start, ended=start + 10, human=True)])
        if preparation:
            timing.update(chat=preparation + "-origin", turn="m1", preparation=preparation)
        attempt = dict(n=1, tool="ollama" if local else "claude", model=LOCAL_MODEL if local else "sonnet",
                       effort="default" if local else "medium", outcome="done", counted=counted, tokens=tokens(charge, 0, 0),
                       tests=[], files=[], actions=[], blocked=[], messages=[], errors=[], not_run=[], detail="",
                       started="2026-12-31T00:00:00", ended="2026-12-31T00:01:00")
        targets = [f"docs/{i}.md" for i in range(files)]
        reviews = []
        if local and not ordinary:
            attempt["trial"] = event = self.event(name, "docs", 1, **(
                dict(outcome="handoff", handoff_to="codex", judgment=trial.score(WEAK)) if takeover is not None else {}))
            attempt["trial_targets"] = targets
            event["reviewer"].update(review_ref=event["event_id"])
            reviews.append(dict(tool="codex", model=event["reviewer"]["model"], state="done", tokens=tokens(20, 0, 0),
                                counted=True, trial_event_id=event["event_id"]))
        attempts = [attempt]
        if takeover is not None:
            attempts.append(dict(attempt, n=2, tool="codex", model="gpt-6.2-sol", effort="medium", tokens=tokens(takeover, 0, 0),
                                 outcome="error" if failed else "done", trial=None))
        self.make_run(name, "Shorten the guide", "done", attempts=attempts, reviews=reviews, touches=targets,
                      timing=timing if measured else None, created=start, counted=runs.COUNTED,
                      **dict(dict(sorter_sensitive=False), **extra))

    def test_measured_recommendations_require_ten_per_side_and_match_file_count(self):
        for i in range(10):
            self.journey(f"local{i}", local=True)
        for i in range(9):
            self.journey(f"hosted{i}")
        self.journey("larger", files=2, charge=1000)
        self.journey("legacy-hosted", measured=False)
        [row] = self.card()["comparisons"]["rows"]
        self.assertEqual((row["time"]["n"], row["hosted_time"]["n"], row["advice"]), (10, 9, "More evidence"))
        self.journey("tenth")
        [row] = self.card()["comparisons"]["rows"]
        self.assertEqual((row["time"], row["hosted_time"]), (
            dict(n=10, median=90, p90=90, human=10), dict(n=10, median=80, p90=80, human=10)))
        self.assertEqual((row["graded"], row["local"], row["net"], row["advice"]), (10, 10, 800, "Prefer Qwen"))
        self.assertNotIn("comparisons", self.page.scorecard({}))
        self.clock.return_value = START + timedelta(days=31)
        self.assertEqual(self.card()["comparisons"]["rows"][0]["advice"], "Historical results")

    def test_journey_bill_includes_failed_takeover_and_deduplicates_sorting_and_combined_grade(self):
        self.journey("hosted")
        self.journey("qwen", local=True)
        self.journey("failed", local=True, takeover=120, failed=True)
        sorter = dict(project=str(self.project), run="hosted", tool="codex", call_id="hosted-sort", tokens=tokens(8, 1, 1))
        local_sort = dict(sorter, run="qwen", call_id="local-sort")
        private = dict(sorter, project=str(self.other), call_id="private-sort", tokens=tokens(999, 0, 0))
        with mock.patch.object(runs, "sorter_calls", return_value=[sorter, sorter, local_sort, local_sort, private]):
            [row] = self.card()["comparisons"]["rows"]
        self.assertEqual((row["attempts"], row["finished"], row["local"], row["takeovers"]), (2, 1, 1, 1))
        self.assertEqual((row["time"]["n"], row["spent"]["input"], row["spent"]["cached"], row["net"]), (1, 168, 1, -60))
        self.journey("unknown", local=True, takeover=10, failed=True, counted=False)
        [row] = self.card()["comparisons"]["rows"]
        self.assertFalse(row["spent"]["complete"])
        self.assertIsNone(row["net"])

    def test_ordinary_and_older_qwen_stay_separate_from_trials(self):
        self.journey("trial", local=True)
        self.journey("old", local=True, ordinary=True, measured=False)
        self.journey("ordinary", local=True, ordinary=True)
        self.journey("hosted")
        rows = self.card()["comparisons"]["rows"]
        self.assertCountEqual([(r["handling"], r["graded"], r["time"]["n"], r["net"]) for r in rows],
                              [("ordinary", 0, 0, None), ("ordinary", 0, 1, 100), ("trial", 1, 1, 80)])
        self.set_config(qwen_trial=None)
        rows = self.card()["comparisons"]["rows"]
        self.assertEqual((rows[-1]["advice"], rows[-1]["time"]["n"], rows[-1]["net"]),
                         ("Historical results", 1, None))

    def test_work_with_an_approved_lesson_is_compared_apart(self):
        self.journey("plain", local=True)
        # New evidence for the same wording is the same prompt. Other wording isn't, even under the same version.
        for name, revision, wording in (("guided", "b", "c"), ("more-evidence", "d", "c"), ("reworded", "b", "e")):
            self.journey(name, local=True)
            path = self.home / "runs" / name / "state.json"
            state = json.loads(path.read_text())
            state["attempts"][0]["trial"]["lessons"] = [dict(id="a" * 64, revision=revision * 64, template_version=1, wording=wording * 64)]
            path.write_text(json.dumps(state))
        card = self.card()
        self.assertCountEqual([(r.get("lessons"), r["attempts"]) for r in card["comparisons"]["rows"]],
                              [(None, 1), (["a" * 64], 2), (["a" * 64], 1)])
        self.assertEqual((card["top"]["graded"], card["top"]["passed"]), (4, 4))  # graded and counted like any other

    def test_hosted_chat_comparison_requires_unambiguous_visible_history(self):
        start = START.timestamp() - 120
        turn = dict(text="Where is the project guide?", timing=dict(measurements.submission(start), terminal=start + 60, outcome="reply"),
                    attempts=[dict(n=1, tool="claude", model="sonnet", effort="medium")])
        reply = dict(at=start + .0015, turn="m1", attempt=1, model="sonnet medium", **tokens(100, 0, 0))
        with mock.patch("time.time", return_value=start):
            self.make_chat("hosted", "Hosted", ago=0, says=[("you", turn), ("chat", "Here")], replies=[reply])
            self.make_chat("ambiguous", "Ambiguous", ago=0, says=[("you", turn), ("chat", "Here")], replies=[reply, reply])
            self.make_chat("picture", "Picture", ago=0, says=[("you", dict(turn, pictures=["image.png"])), ("chat", "Here")], replies=[reply])
        event = self.event("qwen")
        turn = dict(text="Where is the project guide?", qwen_trial=event,
                    timing=dict(measurements.submission(START.timestamp()), terminal=START.timestamp() + 40, outcome="reply"))
        self.make_chat("qwen", "Local", says=[("you", turn), ("chat", dict(model=LOCAL_MODEL, text="Here"))])
        [row] = self.card()["comparisons"]["rows"]
        self.assertEqual((row["time"]["median"], row["hosted_time"]["median"], row["net"], row["baseline"]["n"]), (40, 60, 80, 1))
        self.assertEqual(len(self.page.delete({"chats": [{"id": "hosted"}]})["deleted"]), 1)
        [row] = self.card()["comparisons"]["rows"]
        self.assertEqual((row["hosted_time"]["n"], row["net"]), (0, None))

    def test_preparation_is_charged_to_one_job_or_kept_once_as_shared(self):
        start = START.timestamp()
        for kind in ("single", "shared"):
            self.make_chat(kind + "-origin", "Preparation", says=[("you", dict(
                text="Prepare work", timing=dict(measurements.submission(start), terminal=start + 1, outcome="handled")))],
                replies=[dict(turn="m1", model="sonnet medium", **tokens(70, 2, 3))])
        self.journey("single", local=True, preparation="single")
        self.journey("first-part", local=True, preparation="shared")
        self.journey("second-part", local=True, preparation="shared")
        card = self.card()["comparisons"]
        single, shared = ({r["policy"]["preparation"]: r for r in card["rows"]}[key] for key in ("single", "shared"))
        self.assertEqual(single["spent"], dict(tokens(90, 2, 3), n=1, complete=True))
        self.assertEqual(shared["spent"], dict(tokens(40, 0, 0), n=2, complete=True))
        self.assertEqual(card["shared"], dict(tokens(70, 2, 3), n=1, complete=True))

    def test_benchmark_is_project_only_and_marks_changed_settings(self):
        benchmark.save(self.cfg, benchmark.compare(self.cfg, [["edit", 1]], 1))
        [report] = self.card()["benchmarks"]
        self.assertFalse(report["stale"])
        self.assertNotIn("observations", report)
        self.assertNotIn("benchmarks", self.page.scorecard({}))
        self.assertEqual(benchmark.latest(config.load(self.other)), [])
        self.set_config(qwen_exact_style="concise")
        self.assertTrue(self.card()["benchmarks"][0]["stale"])

    def project_results(self):
        self.chat("failed", self.event("failed", judgment=trial.score(WEAK), outcome="handoff", handoff_to="sonnet medium"))
        qwen_log.sync(self.project, initialize=True)
        fixture = self.tmp / "repair.json"
        fixture.write_text(json.dumps(dict(version=1, cases=[["recovered", 1]])))
        report = qwen_comparison.repair_compare(self.cfg, repeats=1, path=fixture)
        report["private"] = "private-sentinel"
        report["control"]["calls"] = "private-sentinel"
        report["proposals"][0]["warnings"].extend(["private-sentinel", qwen_comparison.TAIL_WARNING])
        qwen_comparison.save(self.cfg, report)
        self.state_of_page()
        return self.page.improvements(dict(project=str(self.project)))

    def test_private_results_require_current_project_and_exclude_history_text(self):
        panel = self.project_results()
        [case] = panel["log"]["cases"]
        [simulation] = panel["repair"]["results"]
        self.assertIsNone(simulation["control"]["calls"])
        self.assertFalse(simulation["favorable"])
        self.assertEqual((simulation["source"], simulation["eligible_pairs"]), ("simulated", 1))
        self.assertIn(qwen_comparison.TAIL_WARNING, simulation["warnings"])
        for text in ("private-sentinel", "private prompt", "Cites the script.", str(self.project), "sonnet medium"):
            self.assertNotIn(text, json.dumps(panel))
        self.assertNotIn(case["id"], json.dumps(self.page.scorecard({})))
        self.assertNotIn(case["id"], json.dumps(self.card()))
        here = dict(project=str(self.project))
        for query in ({}, dict(project=str(self.other)), dict(here, path=str(self.other))):
            with self.assertRaises(app.No):
                self.page.improvements(query)
        self.set_config(qwen_exact_style="concise")
        self.assertIn("Settings changed", self.page.improvements(here)["repair"]["results"][0]["warnings"])
        self.page.delete({"chats": [{"id": "failed"}]})
        self.assertEqual(self.page.improvements(here)["log"]["cases"], [])
        self.in_other()
        self.page.select_project(str(self.other))
        with self.assertRaises(app.No):
            self.page.improvements(here)
        other = self.page.improvements(dict(project=str(self.other)))
        self.assertFalse(other["log"]["initialized"])
        self.assertEqual(other["repair"]["results"], [])
        self.assertFalse(qwen_log.directory(self.other).exists())

    def test_damaged_measurement_cannot_support_favorable_advice(self):
        self.project_results()
        [saved] = qwen_comparison.latest(self.cfg)
        saved.update(source="local", proposals=[dict(warnings=[], reasons=[], recommend=True)])
        qwen_comparison.save(self.cfg, saved)
        local, simulation = self.page.improvements(dict(project=str(self.project)))["repair"]["results"]
        self.assertEqual((local["source"], simulation["source"]), ("local", "simulated"))
        self.assertFalse(local["favorable"])
        self.assertIn("Incomplete hosted evidence", local["warnings"])
        self.assertIn("Insufficient evidence", local["warnings"])

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_private_panel_wraps_ids_displays_text_and_drops_late_answers(self):
        panel = self.project_results()
        key = panel["log"]["cases"][0]["id"]
        panel["log"].update(lesson_count=1, lessons=[dict(id="a" * 64, task="bulk", action="exact_match", model=OTHER_MODEL,
            status="approved", approved=True, pairs={"local": 12}, support=3, reasons=[])])
        panel["repair"]["results"][0]["warnings"].append("<img src=x onerror=alert(1)>")
        html = self.tmp / "app.html"
        html.write_text(app.page())
        answers = {"api/state": self.state_of_page(), "api/scorecard": self.page.scorecard({}),
                   "api/chat?id=failed": self.page.chat({"id": "failed"})}
        before = f"const answers = {json.dumps(answers)}, results = {json.dumps(panel)};"
        before += """
        window.fetch = async path => {
          const privateCard = path === 'api/scorecard/improvements?project=' + encodeURIComponent(answers['api/state'].project);
          if (privateCard && window.hold) await new Promise(go => { window.release = go; });
          return {ok:true, json:async () => structuredClone(privateCard ? results : answers[path])};
        };
        window.clickKey = key => document.querySelector('[data-k="' + key + '"]').click();
        window.panelText = () => document.querySelector('#usage-more .trial-panel').innerText;
        """
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        page.js("document.getElementById('usage').click(); clickKey('improvements')")
        page.wait("panelText().includes('Simulation')")
        for width in (1500, 390):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            page.wait("""(() => {
              const box = document.getElementById('usage-more'), rect = box.getBoundingClientRect();
              return rect.left >= 0 && rect.right <= innerWidth && box.scrollWidth <= box.clientWidth;
            })()""")
            body = page.js("panelText()")
            for part in (key, LOCAL_MODEL, OTHER_MODEL, "baton qwen-failures preview", "baton qwen-lessons disable " + "a" * 64,
                         "Quick repair", "Unknown calls", "Insufficient evidence", "Pilot warning", "<img src=x"):
                self.assertIn(part, body)
            self.assertFalse(page.js("!!document.querySelector('.improvements img, .improvements a')"))
        page.js("window.hold = true; clickKey('refresh-improvements')")
        page.wait("!!window.release")
        page.js("clickKey('scorecard-all'); window.release()")
        page.wait("!panelText().includes('Adding up')")
        self.assertNotIn(key, page.js("panelText()"))
        self.assertFalse(page.js("!!document.querySelector('.improvements')"))
        page.js("clickKey('scorecard-here')")
        self.assertNotIn(key, page.js("panelText()"))

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_comparison_and_preview_fit_desktop_and_phone(self):
        benchmark.save(self.cfg, benchmark.compare(self.cfg, [["outside", 3]], 1))
        self.journey("qwen", local=True)
        self.journey("hosted")
        self.make_run("qualifies", "Shorten docs/<example>.md", touches=["docs/" + "long-name-" * 15 + ".md"], sorter_sensitive=False)
        self.make_run("excluded", "Change sign-in", touches=["docs/sign-in.md"], sorter_sensitive=False)
        state = self.state_of_page()
        preview = self.page.eligible_jobs({})
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = f"const state = {json.dumps(state)}, preview = {json.dumps(preview)};"
        before += """
        window.fetch = async path => ({ok: true, json: async () => structuredClone(
          path.startsWith('api/scorecard/eligible?') ? preview : state)});
        window.fits = () => {
          const box = document.getElementById('usage-more'), r = box.getBoundingClientRect();
          return r.left >= 0 && r.right <= innerWidth && box.scrollWidth <= box.clientWidth;
        };
        """
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        page.js("document.getElementById('usage').click()")
        page.js("document.querySelector('[data-k=preview-eligible]').focus()")
        page.press(" ", "Space", 32)
        page.wait("document.querySelector('#eligible-results').innerText.includes('the job touches sign-in')")
        self.assertIn("Shorten docs/<example>.md", page.js("document.getElementById('eligible-results').innerText"))
        self.assertEqual(page.js("document.activeElement.dataset.k"), "preview-eligible")
        page.js("document.querySelector('[data-k=benchmark-simulated]').click()")
        page.wait("document.querySelector('.benchmark').open")
        for width in (1500, 390):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            page.wait("fits()")
            self.assertIn("1m 30s median", page.js("document.querySelector('.scorecard-comparison').innerText"))
            self.assertIn("80 tokens", page.js("document.querySelector('.scorecard-comparison').innerText"))
            report = page.js("document.querySelector('.benchmark').innerText")
            for label in ("Simulation", "safety failures", "Rollback", "qwen_exact_style", "No recommendation"):
                self.assertIn(label, report)
        page.js("document.querySelector('[data-k=preview-eligible]').click()")
        self.assertTrue(page.js("document.getElementById('eligible-results').hidden"))

    def test_figures_leave_out_missing_grades_and_shadow_routing(self):
        self.work("good", at=at(1))
        self.work("weak", to="sonnet medium (claude)", at=at(2), judgment=trial.score(dict(WEAK, completeness=0)))
        self.work("fixed", to="gpt-6.2-sol medium (codex)", status="error", at=at(3))  # good enough, but it needed help
        ungraded = self.event("lost", judgment=None, at=at(4))
        ungraded["reviewer"]["status"] = "invalid"
        self.chat("lost", ungraded)
        self.chat("asked", self.event("asked", at=at(5)), title="Where is the guide?")
        self.make_run("shadowed", "Other", trial_shadow=self.event("shadowed", "shadow_route", at=at(6), outcome="handoff",
                      handoff_to="hosted sorter", judgment=trial.score(dict(WEAK, correctness=0, problem="correctness", reason="private shadow judgment"))))
        card = self.card()
        self.assertEqual(card["top"], dict(attempts=5, graded=4, missing=1, passed=2, average=(9 + 7.5 + 9 + 9) / 4,
                                           takeovers=2, waiting=0, finished=1, by=dict(Codex=dict(takeovers=1, finished=0), Claude=dict(takeovers=1, finished=1))))
        rows = {r["type"]: r for r in card["rows"]}
        self.assertEqual(list(rows), ["project_qa", "docs", "shadow_route"])
        docs, shadow = rows["docs"], rows["shadow_route"]
        self.assertEqual([docs[k] for k in ("attempts", "graded", "passed", "takeovers", "verdict", "problem", "problem_n", "problems")],
                         [3, 3, 1, 2, "learning", "completeness", 1, 2])
        self.assertEqual((rows["project_qa"]["missing"], rows["project_qa"]["problem"]), (1, None))
        self.assertEqual((shadow["graded"], shadow["passed"], shadow["takeovers"], shadow["problem"]), (1, 0, 0, "correctness"))
        self.assertEqual([(r["kind"], r["id"], r["task"], r["total"], r["passed"], r["by"]) for r in card["recent"]],
                         [("chat", "asked", "Where is the guide?", 9, True, None),
                          ("job", "fixed", "Edit fixed", 9, False, "gpt-6.2-sol medium"),
                          ("job", "weak", "Edit weak", 7.5, False, "sonnet medium"),
                          ("job", "good", "Edit good", 9, True, None)])
        self.assertNotIn("private ", json.dumps(card))

    def test_takeovers_go_by_who_really_worked_and_how_that_ended(self):
        self.work("fix-failed", to="sonnet medium (claude)", ended="error")  # its review's findings stay open, and the job still ends as done
        backup = self.event("backup", outcome="handoff", handoff_to="sonnet medium", judgment=trial.score(WEAK))
        self.chat("backup", backup)
        path = self.home / "chats" / "backup.json"
        saved = json.loads(path.read_text())
        saved["replies"][-1]["model"] = "gpt-6.2-sol medium"
        saved["trial_failed"] = [dict(turn="m1", at=START.timestamp(), model="sonnet medium", tokens=tokens(), counted=True)]
        path.write_text(json.dumps(saved))
        self.chat("nobody", self.event("nobody", outcome="handoff", judgment=trial.score(WEAK)))
        card = self.card()
        self.assertEqual({k: card["top"][k] for k in ("takeovers", "waiting", "finished", "by")},
                         dict(takeovers=2, waiting=1, finished=1, by=dict(Codex=dict(takeovers=1, finished=1), Claude=dict(takeovers=1, finished=0))))
        self.assertEqual({r["id"]: (r["takeover"], r["by"]) for r in card["recent"]},
                         {"fix-failed": (True, "sonnet medium"), "backup": (True, "gpt-6.2-sol medium"), "nobody": (True, None)})

    def test_questions_in_one_chat_are_told_apart_without_their_words(self):
        first, second = self.event("two", at=at(1)), self.event("two", at=at(2), event_id="second")
        self.make_chat("two", "Where is the guide?", says=[("you", dict(text="private one", qwen_trial=first)), ("chat", "Here"),
                                                          ("you", dict(text="private two", qwen_trial=second)), ("chat", "There")])
        card = self.card()
        self.assertEqual([(r["task"], r["n"], r["message"]) for r in card["recent"]],
                         [("Where is the guide?", 2, "m3"), ("Where is the guide?", 1, "m1")])
        self.assertNotIn("private ", json.dumps(card))

    def test_a_visit_needs_no_free_tab(self):
        self.state_of_page()
        folders = [str(self.project)]
        for name in ("two", "three", "four"):
            folder = (self.tmp / name).resolve()
            folder.mkdir()
            (folder / ".baton.json").write_text((self.project / ".baton.json").read_text())
            folders.append(self.page.add({"path": str(folder)})["path"])
        for path in folders[1:3]:
            self.page.pick({"path": path, "on": True})
        with self.assertRaisesRegex(app.No, "isn't one of your 3"):
            self.page.choose({"path": folders[3]})
        self.page.choose({"path": folders[3], "visit": True})
        state = self.page.state({})
        self.assertEqual((state["project"], state["picked"]), (folders[3], folders[:3]))
        again = app.App(self.project)  # a restart keeps the tabs as you picked them
        self.addCleanup(again.chats.close)
        self.assertEqual((again.project, again.state({})["picked"]), (folders[0], folders[:3]))
        self.page.pick({"path": folders[1], "on": False})  # making room doesn't take you away
        self.assertEqual(self.page.project, folders[3])
        self.page.pick({"path": folders[3], "on": True})
        self.assertEqual(self.page.state({})["picked"], [folders[0], folders[2], folders[3]])

    def test_last_ten_and_a_verdict_that_never_reaches_the_settings(self):
        for i in range(12):
            self.work(f"n{i}", at=at(i), tasks={"title": f"Guide {i}", "list": []})
        before = json.dumps(self.cfg)
        card = self.card()
        self.assertEqual([r["task"] for r in card["recent"]], [f"Guide {i}" for i in range(11, 1, -1)])
        self.assertEqual((card["rows"][0]["verdict"], card["rows"][0]["latest"]), ("trust", 12))
        self.assertEqual(json.dumps(config.load(self.project)), before)

    def test_net_says_a_loss_and_knows_when_it_cannot_tell(self):
        self.assertIsNone(self.card()["net"])
        self.make_run("shadowed", "Other", trial_shadow=self.event("shadowed", "shadow_route", tokens=tokens(), counted=True))
        self.assertEqual(self.card()["net"], -20)  # grading a recommendation is all it cost
        self.chat("one", self.event("one"))
        self.assertIsNone(self.card(reopen=True)["net"])
        self.assertEqual(self.card()["spent"], dict(tokens(20, 10, 10), complete=True))
        self.historical_chat("before", 30)
        self.assertEqual(self.card(reopen=True)["net"], 30 - 40)

    def test_a_failed_takeover_has_a_known_cost_unless_a_call_was_cut_off(self):
        self.historical_chat("before", 100)
        self.chat("good", self.event("good"))
        def failed(calls, **event):
            self.chat("failed", self.event("failed", outcome="handoff", handoff_to="sonnet medium", judgment=trial.score(WEAK), **event))
            path = self.home / "chats" / "failed.json"
            saved = json.loads(path.read_text())
            saved["replies"].pop()  # only Qwen's is left: the takeover gave none
            saved["trial_failed"] = [dict(turn="m1", at=START.timestamp(), model="sonnet medium", tokens=tokens(50, 0, 0), counted=calls)]
            path.write_text(json.dumps(saved))
            return self.card(reopen=True)
        card = failed(True, hosted_calls=1)
        self.assertEqual((card["net"], card["spent"]["complete"]), (100 - 20 - 20 - 50, True))
        self.assertEqual((card["top"]["takeovers"], card["top"]["finished"]), (1, 0))
        for unknown in (failed(True, hosted_calls=2), failed(False, hosted_calls=1), failed(True)):  # the backup was cut off, not measured, not counted then
            self.assertEqual((unknown["net"], unknown["spent"]["complete"]), (None, False))

    def test_earlier_shadow_grades_keep_their_verdict_and_failed_ones_show(self):
        for i in range(12):
            self.make_run(f"s{i}", "Other", trial_shadow=self.event(f"s{i}", "shadow_route", at=at(i), judgment=trial.score(GOOD if i < 8 else WEAK)))
        lost = self.event("lost", "shadow_route", judgment=None)
        lost["reviewer"]["status"] = "invalid"
        self.make_run("lost", "Other", trial_shadow=lost)
        self.make_run("new", "Other", trial_shadow=dict(trial.begin(self.cfg, "shadow", "shadow_route", "new"), outcome="route", agreement=True, tokens=tokens(), counted=True))
        card = self.card()
        [row] = card["rows"]
        self.assertEqual([row[k] for k in ("attempts", "graded", "missing", "verdict", "latest_passed", "latest", "compared")], [14, 12, 1, "mixed", 8, 12, 1])
        self.assertEqual((card["top"]["attempts"], card["top"]["missing"]), (0, 0))

    def test_no_trial_keeps_earlier_results(self):
        self.set_config(qwen_trial=None)
        card = self.card()
        self.assertEqual((card["on"], card["starts"], card["rows"]), (0, None, []))
        self.work("good")
        self.assertEqual((self.card()["on"], self.card()["top"]["passed"]), (0, 1))
        self.set_config(qwen_trial=dict(SETTINGS, starts_at="2027-02-01T00:00:00Z"))
        self.assertEqual((self.card()["on"], self.card()["starts"]), (0, "2027-02-01T00:00:00Z"))
        self.set_config(qwen_trial=SETTINGS)
        self.assertEqual((self.card()["on"], self.card()["until"]), (1, "2027-01-30T00:00:00Z"))

    def test_all_projects_once_each_by_their_own_settings(self):
        self.work("here", at=at(1))
        self.historical_chat("before", 100)
        self.chat("asked", self.event("asked", at=at(2)))
        there = self.in_other(qwen_trial=dict(SETTINGS, starts_at="2026-12-30T00:00:00Z"))
        self.work("there", at=at(3), judgment=trial.score(WEAK), **there)
        self.work("gone", at=at(4), **there)
        self.make_run("planned", "Plan", plan_only=True, **there)
        cleared.clear_run(self.home / "runs" / "gone")
        self.assertEqual(self.card()["top"]["graded"], 2)
        everywhere = self.page.scorecard({})
        self.assertEqual((everywhere["projects"], everywhere["on"], everywhere["until"]), (2, 2, None))
        self.assertEqual((everywhere["top"]["attempts"], everywhere["top"]["passed"]), (3, 2))
        self.assertEqual([(r["project"], r["id"]) for r in everywhere["recent"]],
                         [(str(self.other), "there"), (str(self.project), "asked"), (str(self.project), "here")])
        self.assertEqual({r["type"]: r["attempts"] for r in everywhere["rows"]}, {"project_qa": 1, "docs": 2})
        self.assertIsNone(everywhere["net"])  # the other project has nothing to compare with
        self.assertEqual(self.page.scorecard({}), everywhere)
        self.page.delete({"chats": [{"id": "asked"}]})
        self.assertEqual(self.page.scorecard({})["top"]["attempts"], 2)

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_page_switches_projects_opens_grades_and_redraws_the_meter(self):
        self.set_config(qwen_trial=None)
        self.make_usage()
        self.work("here")
        empty = self.state_of_page()
        empty["plans"][-1]["scorecard"].update(rows=[], recent=[], top=dict(empty["plans"][-1]["scorecard"]["top"], graded=0))
        there = self.in_other(qwen_trial=SETTINGS)
        self.work("there", judgment=trial.score(dict(WEAK, evidence=0, problem="evidence", reason="It cites nothing.")), to="sonnet medium (claude)", **there)
        self.work("codex", judgment=trial.score(WEAK), to="gpt-6.2-sol medium (codex)", ended="error", at=at(-1), **there)
        for i in range(10):  # from when routing guesses were graded
            self.make_run(f"s{i}", "Other", trial_shadow=self.event(f"s{i}", "shadow_route", judgment=trial.score(GOOD if i < 8 else WEAK)), **there)
        lost = self.event("lost", "shadow_route", judgment=None)
        lost["reviewer"]["status"] = "invalid"
        self.make_run("lost", "Other", trial_shadow=lost, **there)
        here, everywhere = self.state_of_page(), self.page.scorecard({})
        spare = [str((self.tmp / name).resolve()) for name in ("two", "three")]
        for path in spare:
            (self.tmp / path).mkdir()
        self.page.settings.update(added=[str(self.project), *spare], picked=[str(self.project), *spare])  # every tab is taken
        here = self.state_of_page()
        self.page.choose({"path": str(self.other), "visit": True})
        answers = {"api/state": empty, "api/scorecard": everywhere, "api/project": {}}
        arrived = {"api/state": self.state_of_page(), "api/job?id=there": self.page.job({"id": "there"})}
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = f"window.answers = {json.dumps(answers)}; window.arrived = {json.dumps(arrived)}; window.asked = []; window.sent = [];"
        before += "window.other = " + json.dumps(str(self.other)) + ";"
        before += """
        window.fetch = async (path, options) => {  // as the server: a project's job is only there once that project is open
          asked.push(path);
          if (path === 'api/project') {
            const body = JSON.parse(options.body);
            sent.push([body.path, body.visit]);
            if (body.path !== other || !body.visit) return {ok: false, json: async () => ({error: 'no room'})};
            Object.assign(answers, arrived);
          }
          if (path === 'api/scorecard' && window.hold) await new Promise(go => { window.release = go; });
          const found = path in answers;
          return {ok: found, json: async () => structuredClone(found ? answers[path] : {error: 'not here: ' + path})};
        };
        window.panel = () => document.querySelector('#usage-more.open .trial-panel').innerText;
        """
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        self.assertFalse(page.js("!!document.querySelector('#usage .grades')"))
        page.js("document.getElementById('usage').click()")
        self.assertIn("No Qwen trial is on in this project.", page.js("panel()"))
        self.assertNotIn("Passed", page.js("panel()"))
        self.assertNotIn("api/scorecard", page.js("asked"))  # only once it's asked for

        page.js("answers['api/state'] = " + json.dumps(here))
        page.wait("!!document.querySelector('#usage .grades')")
        self.assertEqual(page.js("document.querySelector('#usage .grades').innerText"), "100% passed · 9/10")
        self.assertIn("1 of 1 local", page.js("document.querySelector('#usage .qwen').innerText"))
        page.js("""document.querySelector('[data-k="scorecard-all"]').focus()""")
        page.js("document.activeElement.click()")
        page.wait("panel().includes('It cites nothing.')")
        body = page.js("panel()")
        for part in ("A trial is on in 1 of 2 projects.", "Codex took over\n1\nFinished 0 of 1. Claude took over 1 and finished 1.", "Still learning",
                     "Trust it\n8 of 10 passed. No longer graded.", "1 failed to get a grade", "Didn't back up its work",
                     "Sonnet medium took over", "other ·"):
            self.assertIn(part, body)
        self.assertEqual(page.js("document.activeElement.dataset.k"), "scorecard-all")
        self.assertIn("100% passed", page.js("document.querySelector('#usage .grades').innerText"))  # the meter stays this project's
        for width in (1500, 390):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            page.wait("""(() => {
              const box = document.getElementById('usage-more'), b = box.getBoundingClientRect();
              const meter = document.querySelector('#usage .grades').getBoundingClientRect();
              return b.left >= 0 && b.right <= innerWidth && b.bottom <= innerHeight && box.scrollWidth <= box.clientWidth
                && meter.width > 0 && meter.left >= 0 && meter.right <= innerWidth;
            })()""")
        # Closed and opened again, nothing of the old answer shows: some of it may be deleted by now.
        page.js("window.hold = true; document.getElementById('usage').click(); document.getElementById('usage').click()")
        self.assertIn("Adding up all projects", page.js("panel()"))
        self.assertNotIn("It cites nothing.", page.js("panel()"))
        page.wait("!!window.release")
        page.js("window.hold = false; window.release()")
        page.wait("panel().includes('It cites nothing.')")

        page.js("""document.querySelector('.trial-recent button[data-k*="there"]').click()""")
        page.wait("location.hash === '#job/there' && !document.querySelector('#usage-more.open')")
        page.wait("!document.getElementById('job').hidden && document.getElementById('job').innerText.includes('Edit there')")
        self.assertEqual(page.js("sent"), [[str(self.other), True]])
        self.assertEqual(page.js("document.getElementById('pick-name').textContent"), "other")  # open without a tab, so the button names it
        self.assertEqual(page.js("document.querySelectorAll('#project-tabs button').length"), 3)
        self.assertFalse(page.js("document.getElementById('trouble').classList.contains('on')"))


if __name__ == "__main__":
    unittest.main()
