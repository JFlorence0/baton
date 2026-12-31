"""Offline trial dispatch with the actual edit tool and fake worker and judge providers."""
import json
import subprocess
from datetime import timedelta
from unittest import mock

from helpers import BatonTest, FAKES, PROJECT_CONFIG
from test_ollama_workers import SHOW, calls, done
from test_trial import GOOD, SETTINGS, START

from baton import config, engine, jobs, review, router, runs, tools, trial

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

    def test_excluded_legacy_ollama_slot_uses_configured_hosted_choice(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first=trial.QWEN))
        self.set_config(routes=routes)
        self.scenario(codex=["ok"])
        self.assertEqual(self.job(plan_text="Also change the billing page."), 0)
        state = self.state()
        self.assertEqual(self.launches, 0)
        self.assertEqual((state["current"], state["attempts"][0]["tool"]), ("backup", "codex"))
        self.assertEqual(state["trial_exclusions"][0]["reason"], "blocked_work")
        self.assertEqual(config.load(self.project)["routes"]["feature"]["first"], trial.QWEN)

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
            self.assertEqual(trial.worker_scope(cfg, state)[1], "sensitive" if answer else None)

    def test_manual_switch_cannot_use_a_legacy_slot_until_expiry(self):
        routes = dict(PROJECT_CONFIG["routes"], feature=dict(PROJECT_CONFIG["routes"]["feature"], first=trial.QWEN))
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
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], claude=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual((local["outcome"], hosted["plan"]), ("not_finished", "first"))
        self.assertEqual(local["trial"]["outcome"], "handoff")
        self.assertTrue(local["trial"]["judgment"]["handoff_appropriate"])
        self.assertFalse((self.project / "docs/other.md").exists())
        self.assertEqual((self.project / TARGET).read_text(), "Partial")
        # Why Baton ended it is recorded apart from the problem Codex names, and Codex is told it
        self.assertEqual((local["stopped"], local["trial"]["stopped"]), ("outside_files", "outside_files"))
        self.assertEqual(json.loads(self.calls("review")[0]["prompt"])["stopped"], "outside_files")
        [call] = self.calls("claude")
        for part in ("TAKING OVER", TARGET, "outside its approved targets", "partly written"):
            self.assertIn(part, call["prompt"])

    def test_no_diff_still_scores_and_invalid_judgment_hands_off(self):
        self.local.append([SHOW, done()])
        self.scenario(review=[dict(do="says", text="no score")], claude=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["trial"]["reviewer"]["status"], "invalid")
        self.assertEqual(hosted["tool"], "claude")
        self.assertEqual(len(self.calls("review")), 1)

    def test_failed_checks_get_one_separate_judgment_and_no_local_retry(self):
        self.local.append(self.step(tail="CHECKS: fail\nRESULT: not finished"))
        self.scenario(review=[self.score(usable_as_is=False, handoff_appropriate=True)], claude=["ok"])
        self.assertEqual(self.job(), 0)
        local, hosted = self.state()["attempts"]
        self.assertEqual(local["outcome"], "checks_failed")
        self.assertEqual(local["trial"]["reviewer"]["status"], "ok")
        self.assertEqual(hosted["tool"], "claude")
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
        self.assertFalse(self.calls("review"))

    def findings(self):
        self.set_config(review={"on": True})
        return [dict(file=TARGET, line=1, kind="missing", problem="The opening lacks a title.", fails="The opening is harder to scan.")]

    def test_combined_codex_review_is_charged_once_and_fix_is_scored_separately(self):
        self.local.extend([self.step(), self.step(old="A clear introduction.", new="# Introduction",
                                                tail="REVIEW 1: fixed -- added a title\nRESULT: finished")])
        self.scenario(review=[self.score(findings=self.findings()), self.score()])
        self.patch(mock.patch.object(review, "_tests", return_value=[RAN]))
        self.assertEqual(self.job(), 0)
        state = self.state()
        local, fix = state["attempts"]
        [record] = state["reviews"]
        self.assertEqual(local["trial"]["reviewer"]["review_ref"], record["trial_event_id"])
        self.assertEqual(local["trial"]["reviewer"]["tokens"], record["tokens"])
        self.assertEqual(fix["trial_targets"], [TARGET])
        self.assertTrue(fix["fixes"])
        self.assertIsNone(fix["trial"]["reviewer"]["review_ref"])
        self.assertEqual(record["findings"][0]["is"], "fixed")
        self.assertEqual(len(self.calls("review")), 2)
        combined = self.calls("review")[0]["prompt"]  # the ordinary review's own message, which also supplies the grade
        for part in (state["task"], "+A clear introduction.", "APPROVED QWEN TARGETS", RAN["command"], RAN["output"]):
            self.assertIn(part, combined)
        self.assertEqual(local["trial"]["judgment"]["problem"], "none")

    def test_expiry_between_attempt_and_fix_leaves_score_and_uses_hosted_fix(self):
        self.local.append(self.step())
        self.scenario(review=[self.score(findings=self.findings())], claude=["ok"])
        ordinary_review = engine.review_now

        def expire(*args):
            result = ordinary_review(*args)
            self.clock.return_value = START + timedelta(days=30)
            return result

        with mock.patch.object(engine, "review_now", side_effect=expire):
            self.assertEqual(self.job(), 0)
        local, fix = self.state()["attempts"]
        self.assertEqual(fix["tool"], "claude")
        self.assertTrue(fix["fixes"])
        self.assertIsNotNone(local["trial"]["judgment"])
        self.assertEqual(len(self.calls("review")), 1)

    def test_failed_local_fix_cannot_close_the_findings_on_hosted_takeover(self):
        self.local.extend([self.step(), self.step(old="A clear introduction.", new="Still lacks a title.",
                                                tail="REVIEW 1: fixed -- added one\nCHECKS: fail")])
        self.scenario(review=[self.score(findings=self.findings()),
                              self.score(usable_as_is=False, handoff_appropriate=True)], claude=["ok"])
        self.assertEqual(self.job(), 0)
        state = self.state()
        _, local_fix, hosted_fix = state["attempts"]
        self.assertEqual(local_fix["outcome"], "checks_failed")
        self.assertTrue(hosted_fix["fixes"])
        self.assertEqual(state["reviews"][0]["findings"][0]["is"], "open")
        self.assertEqual(len(self.calls("review")), 2)

    def test_explicit_stop_during_judgment_does_not_take_over_until_resume(self):
        self.local.append(self.step())
        self.scenario(claude=["ok"])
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
        self.assertEqual(hosted["tool"], "claude")
        self.assertFalse(self.calls("review"))

    def test_restart_closes_an_in_flight_judgment_without_starting_it_again(self):
        self.local.append(self.step())
        self.scenario(review=[self.score()], claude=["ok"])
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
        self.assertEqual(hosted["tool"], "claude")
        self.assertNotIn("trial_review", self.state())
        self.assertEqual(len(self.calls("review")), 1)
