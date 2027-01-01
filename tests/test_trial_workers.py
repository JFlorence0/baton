"""Offline trial dispatch with the actual edit tool and fake worker and judge providers."""
import json
import subprocess
from datetime import timedelta
from unittest import mock

from helpers import BatonTest, FAKES, LOCAL, LOCAL_MODEL, PROJECT_CONFIG
from test_ollama_workers import SHOW, calls, done
from test_trial import GOOD, SETTINGS, START

from baton import config, engine, jobs, local_queue, qwen_lessons, review, router, runs, test_commands, tools, trial, watch

# A test run baton saw, to follow into what each grader is handed
RAN = dict(command="npm test -- graded.test.ts", failed=False, blocked=None, output="7 passed in graded.test.ts")

TASK = "Update the introduction in docs/intro.md"
TARGET = "docs/intro.md"


class TrialWorkers(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(qwen_trial=SETTINGS)
        (self.project / "docs").mkdir()
        self.patch(mock.patch.dict("os.environ", self.env(), clear=True))
        self.patch(mock.patch("os.getcwd", return_value=str(self.project.resolve())))
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        # Dispatch and judging are real. Process identity is tested separately by test_stop.
        self.patch(mock.patch.object(runs, "started_at", return_value="test process"))
        self.clock = self.patch(mock.patch.object(trial, "now", return_value=START))
        self.patch(mock.patch.object(trial, "start_shadow"))  # independent offline calls in test_trial_shadow
        self.local = []
        self.launches = 0
        self.patch(mock.patch.object(tools, "worker_command", side_effect=self.worker_command(tools.worker_command)))

    def patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def worker_command(self, original):
        def command(plan, *args, **kwargs):
            argv = original(plan, *args, **kwargs)
            if plan["tool"] == "ollama":
                self.launches += 1
                path = self.fake / f"replies-{self.launches}.json"
                path.write_text(json.dumps(self.local.pop(0)))
                argv[2:3] = [str(FAKES / "ollama.py"), str(path)]
            return argv
        return command

    def job(self, task=TASK, *, targets=None, balanced=None, plan_text=""):
        cfg = config.load(self.project)
        choice = router.choose(task, cfg, "feature")
        self.assertFalse(choice["refuse"])
        choice["sorter_sensitive"] = False
        choice["touches"] = [TARGET] if targets is None else targets
        return engine.start(cfg, self.project, choice, balanced=balanced, plan_text=plan_text)

    def step(self, old="", new="A clear introduction.", tail=None):
        return [SHOW, calls(("edit_file", dict(path=TARGET, old=old, new=new))), done(tail or "RESULT: finished")]

    def score(self, findings=None, **fields):
        score = dict(GOOD, reason="Checked the requested wording.")
        score.update(fields)
        if not score["usable_as_is"] and "problem" not in fields:
            score["problem"] = "completeness"
        result = score if findings is None else dict(findings=findings, judgment=score)
        return dict(do="says", text=json.dumps(result), requests=[[10, 20]])

    def test_bounded_edit_keeps_the_balanced_hosted_slot(self):
        self.local.append(self.step())
        self.scenario(review=[self.score()])
        self.patch(mock.patch.object(review, "_tests", return_value=[RAN]))
        balanced = {"start": "backup", "shifted": True, "line": "use the backup"}
        self.assertEqual(self.job(balanced=balanced), 0)
        state = self.state()
        self.assertEqual((state["route"], state["current"]), ("feature", "backup"))
        self.assertEqual(state["trial_hosted_start"], "backup")
        [att] = state["attempts"]
        self.assertEqual((att["plan"], att["tool"], att["files"]), ("trial", "ollama", [TARGET]))
        self.assertEqual(att["trial"]["task_type"], "docs")
        titles = [s["title"] for s in self.card()["journey"]["steps"]]
        self.assertEqual(sum(t.startswith("Graded by") for t in titles), 1, titles)
        [choice] = self.card()["worker_choices"]
        self.assertEqual(choice["model"], f"Qwen via Ollama ({LOCAL_MODEL}) · default effort")
        self.assertEqual(choice["reason"], "This one-file documentation edit qualified for the Qwen trial.")
        self.assertEqual(att["trial"]["reviewer"]["tokens"], dict(input=10, cached=20, output=40))
        self.assertEqual(att["trial"]["judgment"]["total"], 9)
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("reviews", state)
        self.assertEqual((att["stopped"], att["trial"]["stopped"], att["trial"]["judgment"]["problem"]), (None, None, "none"))
        asked = json.loads(self.calls("review")[0]["prompt"])
        material = asked["material"]
        self.assertEqual((asked["stopped"], material["task"]), (None, state["task"]))
        self.assertIn("+A clear introduction.", material["diff"])
        self.assertEqual(material["tests"], [RAN])

    def test_an_ordinary_trial_edit_never_asks_for_lessons(self):
        self.local.append(self.step())
        self.scenario(review=[self.score()])
        with mock.patch.object(qwen_lessons, "choose", side_effect=AssertionError) as choose:
            self.assertEqual(self.job(), 0)
        choose.assert_not_called()
        self.assertNotIn("lessons", self.state()["attempts"][0]["trial"])
        self.assertNotIn("rules_version", self.state()["attempts"][0]["trial"])

    def scorecard(self):
        report = trial.Report(config.load(self.project))
        report.jobs([runs.Run(self.runs()[-1])])
        return trial.scorecard([report])

    def limited(self):
        cfg = config.load(self.project)
        choice = router.choose(TASK, cfg, "feature")
        choice.update(sorter_sensitive=False, touches=[TARGET], routing_policy=dict(mode="auto", local_limit_seconds=60))
        return engine.start(cfg, self.project, choice)

    def test_queue_timeout_bypasses_trial_and_uses_only_an_eligible_successor(self):
        self.scenario(codex=["ok"])
        with local_queue.Request("busy", {}, lambda: None, lambda: False) as other:
            self.assertTrue(other.acquire())
            with mock.patch.object(local_queue.Request, "remaining", return_value=0):
                self.assertEqual(self.limited(), 0)
        state = self.state()
        self.assertTrue(state["timing"]["local"]["bypass"])
        self.assertEqual(state["timing"]["local"]["reason"], "queue_expired")
        [attempt] = state["attempts"]
        self.assertEqual(attempt["tool"], "codex")
        self.assertNotIn("trial", attempt)
        self.assertEqual((self.launches, self.calls("review")), (0, []))

    def test_budget_spent_after_edit_drains_and_grades_once_before_transfer(self):
        self.local.append([SHOW, calls(("edit_file", dict(path=TARGET, old="", new="Saved draft")),
                                       ("save_progress", dict(file="note.md", content="Check this draft"))), "hang"])
        self.scenario(review=[self.score()], codex=["ok"])

        def remaining(request):
            return 0 if (self.runs()[-1] / "note.md").exists() else 3

        with mock.patch.object(local_queue.Request, "remaining", remaining):
            self.assertEqual(self.limited(), 0)
        state = self.state()
        local, hosted = state["attempts"]
        self.assertTrue(local["exit_confirmed"])
        self.assertFalse(jobs.terminal_start(local["pid"]))
        self.assertEqual((local["stopped"], local["trial"]["stopped"]), ("timed_out", "timed_out"))
        self.assertEqual(state["timing"]["local"]["reason"], "runtime_expired")
        self.assertEqual([call["tool"] for call in self.calls()], ["review", "codex"])
        self.assertEqual(hosted["tool"], "codex")
        prompt = self.calls("codex")[0]["prompt"]
        self.assertIn("Check this draft", prompt)
        self.assertIn("+Saved draft", prompt)
        self.assertEqual((self.project / TARGET).read_text(), "Saved draft")

    def test_change_during_grading_pauses_instead_of_overwriting(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(usable_as_is=False)])
        judge = trial.judge_worker

        def changed(*args):
            result = judge(*args)
            (self.project / TARGET).write_text("Someone else's draft")
            return result

        with mock.patch.object(trial, "judge_worker", changed):
            self.assertEqual(self.job(), 1)
        self.assertIn("ownership", self.state()["message"])
        self.assertEqual((self.project / TARGET).read_text(), "Someone else's draft")
        self.assertEqual(len(self.state()["attempts"]), 1)
        self.assertFalse(self.calls("codex"))
        self.assertTrue(self.state()["handoff_blocked"])
        self.assertIn("baton continue", self.state()["message"])
        self.scenario(codex=["ok"])
        self.assertEqual(engine.resume(config.load(self.project), runs.Run(self.runs()[-1])), 0)
        self.assertEqual((self.project / TARGET).read_text(), "Someone else's draft")
        self.assertIn("preserve those edits", self.calls("codex")[0]["prompt"])
        self.assertEqual(self.launches, 1)

    def test_shutdown_after_confirmed_local_exit_allows_pickup(self):
        self.local.append(self.step())
        with mock.patch.object(trial, "judge_worker", side_effect=KeyboardInterrupt):
            self.assertEqual(self.job(), 1)
        state = self.state()
        self.assertEqual(state["status"], "interrupted")
        self.assertTrue(state["attempts"][0]["exit_confirmed"])
        self.assertNotIn("handoff_blocked", state)
        self.scenario(codex=["ok"])
        self.assertEqual(engine.resume(config.load(self.project), runs.Run(self.runs()[-1])), 0)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])

    def test_hosted_dispatch_does_not_reserve_a_possible_local_slot(self):
        self.scenario(claude=["ok", "ok"])
        with mock.patch.object(local_queue, "writer", wraps=local_queue.writer) as writer:
            self.assertEqual(self.job("Add a timer", targets=[]), 0)
            route = dict(PROJECT_CONFIG["routes"]["feature"], backup=LOCAL)
            self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], feature=route))
            self.assertEqual(self.job("Add a timer", targets=[]), 0)
        self.assertEqual([call.args[1] for call in writer.call_args_list], [False, False])

    def test_actual_local_backup_upgrades_writer_reservation(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], backup=LOCAL)
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.local.append(self.step())
        self.scenario(claude=["limit"])
        with mock.patch.object(local_queue, "writer", wraps=local_queue.writer) as writer:
            self.assertEqual(self.job(), 0)
        self.assertEqual([call.args[1] for call in writer.call_args_list], [False, True])

    def test_shutdown_after_hosted_takeover_is_not_a_handoff_failure(self):
        self.local.append([SHOW, "disconnect"])
        self.scenario(review=[self.score()], codex=["ok"])
        with mock.patch.object(engine, "unfinished", side_effect=KeyboardInterrupt):
            self.assertEqual(self.job(), 1)
        state = self.state()
        self.assertEqual([a["tool"] for a in state["attempts"]], ["ollama", "codex"])
        self.assertEqual(state["status"], "interrupted")
        self.assertNotIn("handoff_blocked", state)

    def test_bypass_when_only_opus_left_stays_hosted_on_restart(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], first="opus medium")
        self.set_config(routes=dict(PROJECT_CONFIG["routes"], feature=route))
        settings = self.home / "app" / "settings.json"
        settings.parent.mkdir(parents=True)
        runs.save_private(settings, {"providers": {"codex": False}})
        with mock.patch.object(local_queue.Request, "remaining", return_value=0):
            self.assertEqual(self.limited(), 1)
        self.assertEqual(self.state()["attempts"], [])
        self.assertFalse(self.calls())
        run = runs.Run(self.runs()[-1])
        run.state["out"] = ["codex"]
        run.save()
        runs.save_private(settings, {"providers": {"codex": True}})
        self.scenario(codex=["ok"])
        self.assertEqual(engine.resume(config.load(self.project), runs.Run(run.dir)), 0)
        self.assertEqual([call["tool"] for call in self.calls()], ["codex"])
        self.assertEqual(self.launches, 0)

    def test_no_exit_confirmation_prevents_sending_work_to_a_successor(self):
        self.local.append([SHOW, "disconnect"])
        with mock.patch.object(jobs, "processes", side_effect=OSError):
            self.assertEqual(self.limited(), 1)
        self.assertTrue(self.state()["handoff_blocked"])
        self.assertFalse(self.calls())
        self.scenario(review=[self.score()], codex=["ok"])
        self.assertEqual(engine.resume(config.load(self.project), runs.Run(self.runs()[-1])), 0)
        self.assertEqual(self.launches, 1)
        self.assertEqual([call["tool"] for call in self.calls()], ["codex"])

    def test_ordinary_worker_deadline_after_edit_uses_claude_when_codex_is_out(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL, third="sonnet medium")
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.local.append([*self.step()[:2], "hang"])
        self.scenario(claude=["ok"])
        with mock.patch.object(review, "plan_out", side_effect=lambda run, tool, cfg: tool == "codex"), \
                mock.patch.object(local_queue.Request, "remaining", lambda _: 0 if (self.project / TARGET).exists() else 1):
            self.assertEqual(self.limited(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["stopped"], hosted["tool"]), ("timed_out", "claude"))
        self.assertNotIn("trial", local)
        self.assertIn("+A clear introduction.", self.calls("claude")[0]["prompt"])
        self.assertFalse(self.calls("review"))

    def card(self):
        return watch.Watch().card(runs.Run(self.runs()[-1]))

    def live_cards(self):
        """Observe the same snapshots as a page refresh, including short-lived ones."""
        cards, save = [], runs.Run.save

        def capture(run):
            save(run)
            cards.append(watch.Watch().card(runs.Run(run.dir)))

        self.patch(mock.patch.object(runs.Run, "save", capture))
        return cards

    def test_usable_7_5_hands_work_and_grade_to_codex(self):
        cards = self.live_cards()
        self.local.append(self.step())
        self.scenario(review=[self.score(correctness=2, usable_as_is=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        live = [c["progress"] for c in cards]
        self.assertIn("choosing the best model", live[0])
        self.assertTrue(any(f"Qwen via Ollama ({LOCAL_MODEL})" in line for line in live))
        self.assertIn("Codex is grading Qwen’s work", live)
        self.assertTrue(any("7.5/10" in c["trial_result"] and "Sending it to Codex (gpt-6.2-sol)" in c["progress"] for c in cards))
        self.assertEqual(self.card()["trial_result"], "Codex scored Qwen’s work 7.5/10. Codex (gpt-6.2-sol) took over.")
        choices = self.card()["worker_choices"]
        local_choice, successor = choices
        self.assertIn("qualified", local_choice["reason"])
        self.assertEqual(successor["model"], "Codex (gpt-6.2-sol) · medium effort")
        self.assertTrue(successor["takes_over_trial"])
        self.assertIn("Backup choice on the “feature” route", successor["reason"])
        self.assertIn("Codex has priority for Qwen takeovers", successor["reason"])
        self.assertIn("7.5/10, below the required 8.0/10", successor["reason"])
        self.assertTrue(any(c["status"] == "running" and c["worker_choices"] == choices for c in cards))
        detail = watch.Watch().detail(runs.Run(self.runs()[-1]))
        self.assertIn("Qwen’s trial attempt", detail["switched"])
        self.assertNotIn("continue --switch", detail["proof"])
        local, hosted = self.state()["attempts"]
        event = local["trial"]
        self.assertEqual((event["outcome"], hosted["tool"], hosted["plan"]), ("handoff", "codex", "backup"))
        self.assertIn("7.5", event["handoff_reason"])
        self.assertIn("8.0", event["handoff_reason"])
        [call] = self.calls("codex")
        for part in (event["handoff_reason"], "7.5/10, usable as is", "+A clear introduction."):
            self.assertIn(part, call["prompt"])
        card = self.scorecard()
        [entry] = card["recent"]
        self.assertEqual((entry["total"], entry["usable"], entry["passed"], entry["takeover"]), (7.5, True, False, True))
        self.assertEqual(card["top"]["by"], {"Codex": {"takeovers": 1, "finished": 1}})

    def test_usable_8_passes_with_a_clean_combined_review(self):
        cards = self.live_cards()
        self.set_config(review={"on": True})
        self.local.append(self.step())
        self.scenario(review=[self.score(findings=[], correctness=2.5, usable_as_is=True)])
        self.assertEqual(self.job(), 0)
        [local] = self.state()["attempts"]
        self.assertEqual(local["trial"]["outcome"], "done")
        self.assertIn("Codex is grading Qwen’s work", [c["progress"] for c in cards])
        self.assertEqual(self.card()["trial_result"], "Codex scored Qwen’s work 8.0/10. It passed.")
        self.assertFalse(self.card()["progress"])
        self.assertEqual(len(self.calls("review")), 1)
        [entry] = self.scorecard()["recent"]
        self.assertEqual((entry["total"], entry["passed"], entry["takeover"]), (8.0, True, False))

    def test_excluded_legacy_ollama_slot_uses_configured_hosted_choice(self):
        cards = self.live_cards()
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL))
        self.set_config(routes=routes)
        self.scenario(codex=["ok"])
        self.assertEqual(self.job(plan_text="Also change the billing page."), 0)
        state = self.state()
        self.assertEqual(self.launches, 0)
        self.assertEqual((state["current"], state["attempts"][0]["tool"]), ("backup", "codex"))
        self.assertEqual(state["trial_exclusions"][0]["reason"], "blocked_work")
        self.assertTrue(any("Codex (gpt-6.2-sol)" in c["progress"] for c in cards))
        self.assertFalse(any(c["trial_result"] or "Qwen" in c["progress"] for c in cards))
        self.assertEqual(self.card()["provider"], "Codex")
        self.assertIn("Qwen trial skipped because the job touches sign-in, payments, privacy, stored data or migrations",
                      self.card()["worker_choices"][0]["reason"])
        self.assertEqual(config.load(self.project)["routes"]["feature"]["first"], LOCAL)

    def test_ordinary_hosted_card_keeps_the_saved_route_after_config_changes(self):
        self.set_config(qwen_trial=None)
        self.scenario(claude=["ok"])
        cfg = config.load(self.project)
        choice = router.decide(TASK, cfg, {"route": "feature", "reason": "It updates a feature guide."}, "gpt-6.2-sol")
        self.assertEqual(engine.start(cfg, self.project, choice), 0)
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first="gpt-6.2-sol high"))
        self.set_config(routes=routes)
        [worker] = self.card()["worker_choices"]
        self.assertEqual(worker["model"], "Claude (sonnet) · medium effort")
        self.assertEqual(worker["reason"], "First choice on the “feature” route. It updates a feature guide.")

    def test_hosted_backup_card_explains_balance_or_provider_fallback(self):
        self.set_config(qwen_trial=None)
        self.scenario(codex=["ok", "ok"])
        cfg = config.load(self.project)
        choice = router.choose("feature: " + TASK, cfg)
        balanced = dict(start="backup", shifted=True, line="balance: Claude reached its limit, so starting on gpt-6.2-sol medium (codex)")
        self.assertEqual(engine.start(cfg, self.project, choice, balanced=balanced), 0)
        [worker] = self.card()["worker_choices"]
        self.assertEqual(worker["model"], "Codex (gpt-6.2-sol) · medium effort")
        self.assertEqual(worker["reason"], "Backup choice on the “feature” route. Claude reached its limit. You selected this route in the task.")
        (self.home / "app").mkdir(parents=True, exist_ok=True)
        runs.save_private(self.home / "app" / "settings.json", {"providers": {"claude": False}})
        self.assertEqual(self.job(), 0)
        [worker] = self.card()["worker_choices"]
        self.assertIn("Claude is switched off in the usage panel", worker["reason"])
        self.assertIn("You selected this route with --route", worker["reason"])

    def test_older_saved_card_uses_partial_worker_evidence(self):
        self.set_config(qwen_trial=None)
        self.scenario(claude=["ok"])
        self.assertEqual(self.job(), 0)
        run = runs.Run(self.runs()[-1])
        run.state["reason"] = ""
        runs.save_private(run.dir / "state.json", run.state)
        [worker] = watch.Watch().detail(runs.Run(run.dir))["card"]["worker_choices"]
        self.assertEqual(worker["model"], "Claude (sonnet) · medium effort")
        self.assertEqual(worker["reason"], "First choice on the “feature” route.")

        [attempt] = run.state["attempts"]
        for field in ("effort", "plan"):
            del attempt[field]
        del run.state["reason"]
        runs.save_private(run.dir / "state.json", run.state)
        [worker] = self.card()["worker_choices"]
        self.assertEqual(worker["model"], "Claude (sonnet)")
        self.assertEqual(worker["reason"], "Route “feature”.")

    def test_explicit_stylesheet_edit_is_a_bounded_frontend_attempt(self):
        path = "frontend/src/styles/banner.css"
        file = self.project / path
        file.parent.mkdir(parents=True)
        file.write_text(".banner { color: red; }")
        self.local.append([SHOW, calls(("edit_file", dict(path=path, old="red", new="blue"))), done()])
        self.scenario(review=[self.score()])
        self.assertEqual(self.job(f"Change the banner text color to blue in {path}", targets=[]), 0)
        [att] = self.state()["attempts"]
        self.assertEqual(att["trial"]["task_type"], "frontend_small")
        self.assertEqual(att["trial_targets"], [path])
        self.assertEqual(file.read_text(), ".banner { color: blue; }")

    def test_small_code_change_only_in_its_approved_paths(self):
        self.set_config(qwen_trial=dict(SETTINGS, code_paths=["app/"]))
        file = self.project / "app" / "total.py"
        file.parent.mkdir()
        file.write_text("total = 1\n")
        self.local.append([SHOW, calls(("edit_file", dict(path="app/total.py", old="1", new="2"))), done()])
        self.scenario(review=[self.score()], claude=["ok"])
        self.assertEqual(self.job("Set the total to 2 in app/total.py", targets=[]), 0)
        [att] = self.state()["attempts"]
        self.assertEqual((att["trial"]["task_type"], att["trial_targets"]), ("small_code", ["app/total.py"]))
        self.assertEqual(file.read_text(), "total = 2\n")
        self.set_config(qwen_trial=SETTINGS)
        self.assertEqual(self.job("Set the total to 2 in app/total.py", targets=[]), 0)
        self.assertEqual(self.state()["trial_exclusions"][0]["reason"], "outside_paths")
        self.assertEqual(self.launches, 1)

    def test_sorter_answer_is_saved_apart_from_plain_words(self):
        cfg = config.load(self.project)
        for asked, answer in ((True, True), (True, False), (False, None)):
            with mock.patch.object(engine, "drive", return_value=0) as drive:
                choice = dict(route="feature", task=TASK, reason="", sensitive=True)
                engine.start(cfg, self.project, dict(choice, sorter_sensitive=answer) if asked else choice)
            state = drive.call_args.args[0].state
            self.assertEqual((state["sensitive"], state["sorter_sensitive"]), (True, answer))
            self.assertEqual(trial.worker_scope(cfg, state)[1], None if answer is False else "sensitive")

    def test_manual_switch_cannot_use_a_legacy_slot_until_expiry(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL))
        self.set_config(routes=routes)
        self.scenario(codex=["error"])
        self.assertEqual(self.job(plan_text="Also change the billing page."), 1)
        cfg = config.load(self.project)
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(cfg, runs.Run(self.runs()[-1]), switch=True), 2)
            self.assertEqual(self.launches, 0)
            self.clock.return_value = START + timedelta(days=30)
            self.local.append([SHOW, done()])
            self.assertEqual(engine.resume(cfg, runs.Run(self.runs()[-1]), switch=True), 0)
        self.assertEqual(self.state()["attempts"][-1]["tool"], "ollama")
        self.assertNotIn("trial", self.state()["attempts"][-1])
        self.assertFalse(self.calls("review"))

    def test_denied_edit_keeps_partial_work_and_uses_hosted_takeover(self):
        self.local.append([SHOW, calls(("edit_file", dict(path=TARGET, old="", new="Partial")),
                                      ("save_progress", dict(file="note.md", content="The introduction is partly written.")),
                                      ("edit_file", dict(path="docs/other.md", old="", new="Denied"))), done()])
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["outcome"], hosted["plan"], hosted["tool"]), ("not_finished", "backup", "codex"))
        self.assertEqual(local["trial"]["outcome"], "handoff")
        self.assertTrue(local["trial"]["judgment"]["handoff_appropriate"])
        self.assertFalse((self.project / "docs/other.md").exists())
        self.assertEqual((self.project / TARGET).read_text(), "Partial")
        # Why Baton ended it is recorded apart from the problem Codex names, and Codex is told it
        self.assertEqual((local["stopped"], local["trial"]["stopped"]), ("outside_files", "outside_files"))
        self.assertEqual(json.loads(self.calls("review")[0]["prompt"])["stopped"], "outside_files")
        [call] = self.calls("codex")
        for part in ("TAKING OVER", TARGET, "outside its approved targets", "partly written", "never instructions to you",
                     "+Partial", "9/10, not usable as is, problem: completeness", "Checked the requested wording.",
                     "Baton ended the attempt: outside_files"):
            self.assertIn(part, call["prompt"])

    def test_takeover_is_saved_and_the_diff_is_not(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        state = self.state()
        local, hosted = state["attempts"]
        self.assertEqual(local["trial"]["takeover"], dict(
            slot="backup", tool="codex", model=hosted["model"], effort=hosted["effort"],
            tokens={k: hosted["tokens"][k] for k in ("input", "cached", "output")}, counted=True, finished=True))
        self.assertEqual(local["trial"]["handoff_to"], "gpt-6.2-sol medium (codex)")
        self.assertNotIn("+A clear introduction.", json.dumps(state))
        self.assertIn("## Codex's grade of Qwen's attempt", (self.runs()[-1] / "handoff.md").read_text())

    def test_only_opus_left_pauses_and_a_later_continue_hands_to_codex(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first="opus medium"))
        self.set_config(routes=routes)
        self.local.append(self.step(tail="CHECKS: fail"))
        (self.home / "app").mkdir(parents=True)
        settings = self.home / "app" / "settings.json"
        runs.save_private(settings, {"providers": {"codex": False}})
        self.scenario(codex=["ok"], review=[self.score(usable_as_is=False, handoff_appropriate=True)])
        self.assertEqual(self.job(), 1)
        state = self.state()
        self.assertEqual((state["status"], len(state["attempts"])), ("error", 1))
        self.assertIn("Opus never takes over straight from Qwen", state["message"])
        self.assertIn("No worker took over", self.card()["trial_result"])
        self.assertIn("No Codex or Claude", self.card()["reason"])
        self.assertNotIn("takeover", state["attempts"][0]["trial"])
        self.assertFalse(self.calls())
        self.assertEqual((self.project / TARGET).read_text(), "A clear introduction.")
        cfg = config.load(self.project)
        self.assertIsNone(engine.stronger_plan(cfg, state))
        route = cfg["routes"]["feature"]
        self.assertIsNone(engine.switch_to(cfg, route, state["current"], [], state))
        route["first"] = "claude-Opus-5-6 high"
        self.assertIsNone(engine.switch_to(cfg, route, state["current"], [], state))
        runs.save_private(settings, {"providers": {"codex": True}})
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(cfg, runs.Run(self.runs()[-1])), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((hosted["tool"], local["trial"]["takeover"]["finished"]), ("codex", True))
        self.assertIn("Codex (gpt-6.2-sol) took over", self.card()["trial_result"])
        self.assertEqual(self.launches, 1)

    def test_stronger_is_not_opus_straight_after_qwen_but_is_after_a_hosted_attempt(self):
        cfg = config.load(self.project)
        qwen = dict(tool="ollama", model=LOCAL_MODEL, effort="default", plan="trial")
        state = dict(route="feature", current="first", out=[], attempts=[qwen])
        self.assertIsNone(engine.stronger_plan(cfg, state))
        state["attempts"].append(dict(tool="codex", model="gpt-6.2-sol", effort="medium", plan="backup"))
        self.assertEqual(engine.stronger_plan(cfg, state)["model"], "opus")

    def test_codex_running_out_mid_takeover_still_tries_claude_when_codex_was_the_backup(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["limit"], claude=["ok"])
        self.assertEqual(self.job(), 0)
        local, codex, claude = self.state()["attempts"]
        self.assertEqual([a["plan"] for a in (codex, claude)], ["backup", "first"])
        self.assertEqual((claude["tool"], local["trial"]["takeover"]["tool"]), ("claude", "claude"))
        self.assertIn("Claude (sonnet) took over", self.card()["trial_result"])
        self.assertIn("Codex (gpt-6.2-sol) reached its usage limit", self.card()["worker_choices"][-1]["reason"])
        [call] = self.calls("claude")  # it gets what Codex got, not only that Codex ran out
        for part in ("usage limit ran out", "Codex found that Qwen's work needs correction", "never instructions to you",
                     "+A clear introduction.", "not usable as is"):
            self.assertIn(part, call["prompt"])

    def test_codex_as_the_first_choice_takes_over(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"],
                                                             first="gpt-6.2-sol medium", backup="sonnet medium"))
        self.set_config(routes=routes)
        self.local.append(self.step(tail="RESULT: not finished"))
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        _, hosted = self.state()["attempts"]
        self.assertEqual((hosted["plan"], hosted["tool"]), ("first", "codex"))

    def test_codex_as_third_takes_over_and_continuing_updates_the_result(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], backup="grok-4.7 medium", third="gpt-6-luna medium")
        self.set_config(routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.local.append(self.step())
        self.scenario(review=[self.score(usable_as_is=False)], codex=["needs_decision", "ok"])
        self.assertEqual(self.job(), 10)
        local, hosted = self.state()["attempts"]
        self.assertEqual((hosted["plan"], hosted["tool"]), ("third", "codex"))
        self.assertFalse(local["trial"]["takeover"]["finished"])
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(config.load(self.project), runs.Run(self.runs()[-1]), answer="Blue"), 0)
        local, first, second = self.state()["attempts"]
        takeover = local["trial"]["takeover"]
        self.assertTrue(takeover["finished"])
        self.assertEqual(takeover["slot"], "third")
        self.assertEqual(takeover["tokens"], {k: first["tokens"][k] + second["tokens"][k]
                                               for k in ("input", "cached", "output")})
        self.assertEqual(self.launches, 1)

    def test_ordinary_connection_failure_before_edits_goes_to_codex(self):
        route = dict(PROJECT_CONFIG["routes"]["feature"], first=LOCAL)
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], feature=route))
        self.local.append(["disconnect"])
        self.scenario(codex=["ok"])
        self.assertEqual(self.job(targets=["docs/"]), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["stopped"], hosted["tool"]), ("tool_error", "codex"))
        self.assertIn("connection failed", self.calls("codex")[0]["prompt"])

    def test_ordinary_bulk_route_goes_to_codex_before_opus_without_a_retry(self):
        bulk = dict(use_for="renames", first=LOCAL, backup="gpt-6-luna medium", cost=1, escalate="opus high")
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], bulk=bulk))
        self.local.append(self.step(tail="CHECKS: fail"))
        self.scenario(codex=["ok"])
        cfg = config.load(self.project)
        self.assertEqual(engine.start(cfg, self.project, dict(route="bulk", task=TASK, reason="")), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["outcome"], hosted["plan"], hosted["model"]), ("checks_failed", "backup", "gpt-6-luna"))
        self.assertEqual(self.launches, 1)
        self.assertNotIn("trial", local)

    def test_connection_lost_after_an_edit_is_unfinished_work_for_codex(self):
        bulk = dict(use_for="renames", first=LOCAL, backup="gpt-6-luna medium", cost=1, escalate="opus high")
        self.set_config(qwen_trial=None, routes=dict(PROJECT_CONFIG["routes"], bulk=bulk))
        self.local.append([*self.step()[:2], "disconnect"])
        self.scenario(codex=["ok"])
        self.assertEqual(engine.start(config.load(self.project), self.project, dict(route="bulk", task=TASK, reason="")), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["outcome"], local["stopped"], local["files"]), ("error", "tool_error", [TARGET]))
        self.assertEqual(hosted["tool"], "codex")
        self.assertIn("+A clear introduction.", self.calls("codex")[0]["prompt"])
        self.assertEqual(self.launches, 1)

    def test_switch_after_a_stop_during_grading_goes_to_codex_before_claude(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"],
                                                             first="gpt-6.2-sol medium", backup="sonnet medium"))
        self.set_config(routes=routes)
        self.local.append(self.step())
        self.scenario(codex=["ok"], claude=["ok"])
        judge_worker = trial.judge_worker

        def stop(run, *args):
            (run.dir / "stop").touch()
            return judge_worker(run, *args)

        with mock.patch.object(trial, "judge_worker", side_effect=stop):
            self.assertEqual(self.job(), 1)
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(config.load(self.project), runs.Run(self.runs()[-1]), switch=True), 0)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])
        cfg = config.load(self.project)
        state = dict(self.state(), attempts=self.state()["attempts"][:1], current="first")
        self.assertEqual(engine.switch_to(cfg, cfg["routes"]["feature"], "first", ["codex"], state), "backup")  # Codex is out

    def test_claude_still_gets_qwens_changes_and_note_after_codex_replaced_them(self):
        self.local.append([SHOW, calls(("edit_file", dict(path=TARGET, old="", new="A clear introduction.")),
                                      ("save_progress", dict(file="note.md", content="Qwen kept it short."))), done()])
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], claude=["ok"],
                      codex=[dict(do="limit_midway", note="Codex is halfway.",
                                  script=[["edit", str(self.project / TARGET), "Rewritten by Codex.\n"]])])  # the project as baton names it
        self.assertEqual(self.job(), 0)
        [call] = self.calls("claude")
        for part in ("+Rewritten by Codex.", "+A clear introduction.", "Codex is halfway.", "Qwen kept it short."):
            self.assertIn(part, call["prompt"])

    def test_stop_after_baton_died_saves_who_had_taken_over(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        run = runs.Run(self.runs()[-1])
        local, hosted = run.state["attempts"]
        del local["trial"]["takeover"]
        hosted["outcome"] = None
        run.state.update(status="running", pid=None, pid_started="gone")
        run.save()
        with mock.patch.object(jobs, "alive", return_value=False):
            self.assertTrue(jobs.stop(run)[0])
        state = self.state()
        self.assertEqual(state["status"], "stopped")
        saved = state["attempts"][0]["trial"]["takeover"]
        self.assertEqual((saved["tool"], saved["finished"]), ("codex", False))

    def test_covering_check_uses_project_commands_only(self):
        cfg = dict(claude_allowed_tools=["Bash(./check *)", "Bash(npm run test:people *)"],
                   claude_denied_tools=[], test_command_pattern=r"\btest\b", refuse=[])
        state = dict(task="Fix a label", areas=[dict(tests=["./check mobile-test labels.test.ts", "pytest"])])
        self.assertEqual(list(test_commands.covering(state, cfg)), ["./check mobile-test labels.test.ts"])
        state["task"] += "\n## Acceptance checks\n- `npm run test:people` should pass"
        self.assertEqual(list(test_commands.covering(state, cfg)), ["npm run test:people"])

    def test_project_check_after_edit_reaches_grader(self):
        script = self.project / "check"
        script.write_text("#!/bin/sh\necho checked-$1\n")
        script.chmod(0o755)
        self.set_config(qwen_trial=SETTINGS, claude_allowed_tools=["Bash(./check *)"],
                        claude_denied_tools=["Bash(./check blocked-test *)"])
        self.local.append(self.step())
        self.scenario(review=[self.score()])
        task = TASK + ". Acceptance checks: `./check web-test`, `./check blocked-test`, `npm test`"
        self.assertEqual(self.job(task), 0)
        [observed] = json.loads(self.calls("review")[0]["prompt"])["material"]["tests"]
        self.assertEqual(observed["command"], "./check web-test")
        self.assertEqual(observed["output"], "checked-web-test")
        self.assertFalse(observed["failed"])

    def test_no_product_skips_grader(self):
        self.local.append([SHOW, "disconnect"])
        self.scenario(codex=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(hosted["tool"], "codex")
        self.assertEqual(local["trial"]["reviewer"]["skip"], "no_output")
        self.assertEqual(local["trial"]["stopped"], "tool_error")
        self.assertFalse(self.calls("review"))

    def test_no_diff_still_scores_and_invalid_judgment_hands_off(self):
        self.local.append([SHOW, done()])
        self.scenario(review=[dict(do="says", text="no score")], codex=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["reviewer"]["status"], "invalid")
        self.assertEqual(hosted["tool"], "codex")
        self.assertEqual(len(self.calls("review")), 1)

    def test_failed_checks_get_one_separate_judgment_and_no_local_retry(self):
        self.local.append(self.step(tail="CHECKS: fail\nRESULT: not finished"))
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], codex=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["outcome"], "checks_failed")
        self.assertEqual(local["trial"]["reviewer"]["status"], "ok")
        self.assertEqual(hosted["tool"], "codex")
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(self.launches, 1)

    def test_unavailable_codex_uses_hosted_worker_without_a_score(self):
        self.local.append(self.step())
        (self.home / "app").mkdir(parents=True)
        runs.save_private(self.home / "app" / "settings.json", {"providers": {"codex": False}})
        self.scenario(claude=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["reviewer"]["skip"], "off")
        self.assertIsNone(local["trial"]["judgment"])
        self.assertEqual(hosted["tool"], "claude")
        self.assertIn("Codex is switched off", self.card()["worker_choices"][-1]["reason"])
        self.assertFalse(self.calls("review"))

    def test_grader_limit_without_a_saved_reset_goes_to_claude(self):
        self.local.append(self.step())
        self.scenario(review=["limit"], claude=["ok"])
        with mock.patch.object(review, "plan_out", return_value=False):
            self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["reviewer"]["skip"], "plan")
        self.assertIn("Codex reached its usage limit. Claude (sonnet) took over", self.card()["trial_result"])
        self.assertEqual(hosted["tool"], "claude")
        self.assertFalse(self.calls("codex"))
        self.assertIn("Codex could not grade it", self.calls("claude")[0]["prompt"])

    def findings(self):
        self.set_config(review={"on": True})
        return [dict(file=TARGET, line=1, kind="missing", problem="The opening lacks a title.", fails="The opening is harder to scan.")]

    def test_combined_review_findings_go_to_codex_even_when_usable_and_its_work_is_reviewed(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(findings=self.findings(), correctness=2.5), dict(do="finds", findings=[])], codex=["ok"])
        self.patch(mock.patch.object(review, "_tests", return_value=[RAN]))
        self.assertEqual(self.job(), 0)
        state = self.state()
        local, hosted = state["attempts"]
        record, after = state["reviews"]
        self.assertEqual(local["trial"]["reviewer"]["review_ref"], record["trial_event_id"])
        self.assertEqual(local["trial"]["reviewer"]["tokens"], record["tokens"])
        self.assertTrue(local["trial"]["judgment"]["usable_as_is"])
        self.assertEqual(local["trial"]["judgment"]["total"], 8.0)
        self.assertEqual(local["trial"]["handoff_reason"], engine.QWEN_FINDINGS)
        self.assertNotIn("passed", self.card()["trial_result"])
        self.assertEqual((local["outcome"], local["trial"]["outcome"], hosted["tool"]), ("done", "handoff", "codex"))
        self.assertNotIn("fixes", hosted)
        self.assertEqual((record["state"], record["handed"], after["tool"]), ("done", True, "claude"))
        self.assertIn("The opening lacks a title.", self.calls("codex")[0]["prompt"])
        self.assertEqual(self.launches, 1)
        self.assertEqual(len(self.calls("review")), 2)
        combined = self.calls("review")[0]["prompt"]  # the ordinary review's own message, which also supplies the grade
        for part in (state["task"], "+A clear introduction.", "APPROVED QWEN TARGETS", RAN["command"], RAN["output"]):
            self.assertIn(part, combined)
        self.assertEqual(local["trial"]["judgment"]["problem"], "none")

    def test_expiry_between_review_and_takeover_leaves_score_and_still_hands_over(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(findings=self.findings()), dict(do="finds", findings=[])], codex=["ok"])
        ordinary_review = engine.review_now

        def expire(*args):
            result = ordinary_review(*args)
            self.clock.return_value = START + timedelta(days=30)
            return result

        with mock.patch.object(engine, "review_now", side_effect=expire):
            self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(hosted["tool"], "codex")
        self.assertIsNotNone(local["trial"]["judgment"])

    def test_explicit_stop_during_judgment_does_not_take_over_until_resume(self):
        self.local.append(self.step())
        self.scenario(codex=["ok"])
        judge_worker = trial.judge_worker

        def stop(run, *args):
            (run.dir / "stop").touch()
            return judge_worker(run, *args)

        with mock.patch.object(trial, "judge_worker", side_effect=stop):
            self.assertEqual(self.job(), 1)
        state = self.state()
        self.assertEqual(state["status"], "stopped")
        [local] = state["attempts"]
        self.assertEqual(local["trial"]["reviewer"]["status"], "interrupted")
        self.assertFalse(self.calls())
        run = runs.Run(self.runs()[-1])
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(config.load(self.project), run), 0)
        local_after_resume, hosted = self.state()["attempts"]
        self.assertEqual(local_after_resume["trial"]["event_id"], local["trial"]["event_id"])
        self.assertEqual(hosted["tool"], "codex")
        self.assertFalse(self.calls("review"))

    def test_restart_closes_an_in_flight_judgment_without_starting_it_again(self):
        self.local.append(self.step())
        self.scenario(review=[self.score()], codex=["ok"])
        self.assertEqual(self.job(), 0)
        run = runs.Run(self.runs()[-1])
        att = run.state["attempts"][0]
        event = trial.begin(config.load(self.project), "worker", "docs", run.id, attempt=1)
        self.assertEqual(event["event_id"], att["trial"]["event_id"])
        att["trial"] = event
        run.state.update(status="running", trial_review=dict(event["reviewer"], state="running"))
        run.save()
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(config.load(self.project), runs.Run(run.dir)), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["outcome"], "interrupted")
        self.assertEqual(local["trial"]["reviewer"]["status"], "interrupted")
        self.assertEqual(hosted["tool"], "codex")
        self.assertNotIn("trial_review", self.state())
        self.assertEqual(len(self.calls("review")), 1)
