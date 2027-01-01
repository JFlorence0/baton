"""Exercise real dispatch and the tool-free subprocess with offline providers only."""
import json
import subprocess
from datetime import timedelta
from unittest import mock

from helpers import BatonTest, FAKES, LOCAL_MODEL
from test_ollama_workers import SHOW, calls, done
from test_trial import GOOD, SETTINGS, START

from baton import balance, cli, config, engine, jobs, review, router, runs, tools, trial, watch


TASK = "Fix the pantry API"
PROPOSAL = dict(route="feature", handoff=False, refuse=False, reason="Adds a pantry feature.")
SCORE = dict(do="says", text=json.dumps(GOOD), requests=[[10, 20]])  # only ever for the worker's grade


class ShadowRouting(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(qwen_trial=SETTINGS)
        self.patch(mock.patch.dict("os.environ", self.env(), clear=True))
        self.patch(mock.patch("os.getcwd", return_value=str(self.project.resolve())))
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.patch(mock.patch.object(runs, "started_at", return_value="fake process"))
        self.patch(mock.patch.object(runs, "_next", None))
        self.clock = self.patch(mock.patch.object(trial, "now", return_value=START))
        self.cfg = config.load(self.project)
        self.trace = self.fake / "local.jsonl"
        self.local = [SHOW, done(json.dumps(PROPOSAL))]
        self.commands = []
        original = tools.ollama_command

        def offline(model, settings, project=None, *args, **kwargs):
            argv = original(model, settings, project, *args, **kwargs)
            if project is None:
                self.commands.append(argv.copy())
            path = self.fake / ("shadow" if project is None else "worker")
            path.write_text(json.dumps(self.local if project is None else [SHOW, done()]))
            argv[2:3] = [str(FAKES / "ollama.py"), "--trace", str(self.trace), str(path)]
            return argv

        self.patch(mock.patch.object(tools, "ollama_command", side_effect=offline))
        self.scenario(claude=["ok"], review=[SCORE])

    def patch(self, patch):
        obj = patch.start()
        self.addCleanup(patch.stop)
        return obj

    def job(self, task="feature: " + TASK, *flags):
        args = cli.parser().parse_args(["run", task, "--no-balance", *flags])
        return cli.cmd_run(args, self.project, self.cfg)

    def requests(self):
        return [json.loads(row)[1] for row in self.trace.read_text().splitlines() if "/api/chat" in row]

    def test_named_route_is_blind_and_tool_free_and_never_graded(self):
        self.assertEqual(self.job(), 0)
        [folder] = self.runs()
        run = runs.Run(folder)
        event = run.state["trial_shadow"]
        self.assertEqual((event["source_id"], event["kind"], event["task_type"]), (run.id, "shadow", "shadow_route"))
        self.assertEqual(event["actual"], dict(route="feature", reason="named at the start of the task",
                                               refuse=False, worker="sonnet medium (claude)", slot="first"))
        self.assertTrue(event["agreement"])
        self.assertEqual(event["recommendation"], PROPOSAL)
        self.assertIsNone(event["judgment"])
        self.assertNotIn("reviewer", event)
        self.assertEqual(event["tokens"], dict(input=70, cached=30, output=10))
        self.assertNotIn("routing_prompt", event)
        self.assertNotIn("reviews", run.state)
        self.assertNotIn("shadow_process", run.state)
        self.assertNotIn("trial_review", run.state)
        self.assertEqual(len(run.state["attempts"]), 1)
        self.assertEqual(watch.qwen_jobs(str(self.project), [run]), dict(jobs_finished=0, jobs_rerouted=0))
        [cmd] = self.commands
        self.assertEqual(json.loads(cmd[3]), config.local_settings(self.cfg, LOCAL_MODEL))
        self.assertEqual(cmd[4:], [LOCAL_MODEL, ""])
        [body] = self.requests()
        self.assertNotIn("tools", body)
        [message] = body["messages"]
        self.assertIn(TASK, message["content"])
        self.assertNotIn("feature: " + TASK, message["content"])
        self.assertNotIn(event["actual"]["reason"], message["content"])
        self.assertNotIn("sonnet", message["content"])
        for name, route in self.cfg["routes"].items():
            self.assertIn(f"- {name}: {route['use_for']}", message["content"])
        [worker] = self.calls()
        self.assertEqual(worker["tool"], "claude")
        self.assertNotIn(PROPOSAL["reason"], worker["prompt"])

    def test_sorted_task_and_plan_context_match_the_real_sorter(self):
        self.scenario(codex=["sort:small", "ok"], review=[SCORE])
        plan = self.tmp / "plan.md"
        plan.write_text("Use the pantry fixtures. " + "x" * 2100 + "unseen tail")
        self.assertEqual(self.job(TASK, "--plan", str(plan)), 0)
        sorter, worker = self.calls()
        self.assertEqual([sorter["tool"], worker["tool"]], ["codex", "codex"])
        [body] = self.requests()
        prompt = body["messages"][0]["content"]
        self.assertEqual(prompt.split("Routes:")[1], sorter["prompt"].split("Routes:")[1])
        self.assertIn("Use the pantry fixtures.", prompt)
        self.assertNotIn("unseen tail", prompt)
        self.assertNotIn("the fake sorter said so", prompt)
        self.assertFalse(self.state()["trial_shadow"]["agreement"])
        self.assertEqual(self.state()["route"], "small")

    def test_part_and_picture_notice_without_background_or_picture_data(self):
        run = runs.Run.create(self.project, TASK, "small", "passed with --route", "Other jobs edit the API.")
        run.state.update(part_of_plan="a file", pictures=["private.png"])
        trial.start_shadow(run, self.cfg)
        trial.finish_shadow(run)
        [body] = self.requests()
        prompt = body["messages"][0]["content"]
        self.assertIn(cli.PART, prompt)
        self.assertIn(router.with_pictures(TASK, 1), prompt)
        self.assertNotIn("private.png", prompt)
        self.assertNotIn("Other jobs", prompt)

    def test_dry_refused_held_and_expired_jobs_never_start_shadow(self):
        self.scenario(codex=["judge:asks", "sort:feature!"])
        self.assertEqual(self.job("feature: deploy the pantry API"), 3)
        self.assertEqual(self.job(TASK), 3)
        self.assertEqual(self.job("feature: " + TASK, "--dry-run"), 0)
        with mock.patch.object(balance, "decide", return_value=dict(line="held", hold=True)):
            self.assertEqual(self.job(), 5)
        self.assertFalse(self.runs())
        self.clock.return_value = START + timedelta(days=30)
        self.assertEqual(self.job(), 0)
        self.assertNotIn("trial_shadow", self.state())
        self.assertFalse(self.commands)
        self.assertFalse(self.calls("review"))

    def test_proposed_refusal_does_not_change_balance_fallback_or_verdict(self):
        self.scenario(codex=["judge:mention", "ok"] * 2, claude=["limit", "limit"], review=[SCORE])
        self.local = [SHOW, done(json.dumps(dict(PROPOSAL, refuse=True)))]
        states = []
        for setting in (None, SETTINGS):
            self.cfg["qwen_trial"] = setting
            choice = router.choose("small: Fix the deploy warning", self.cfg)
            self.assertFalse(choice["refuse"])
            balanced = dict(start="backup", shifted=True, line="balance shift")
            self.assertEqual(engine.start(self.cfg, self.project, choice, balanced=balanced), 0)
            states.append(self.state())
        before, after = states
        for key in ("route", "current", "balance", "status", "refusal_check", "out"):
            self.assertEqual(before[key], after[key], key)
        for s in states:
            self.assertEqual([(a["tool"], a["plan"]) for a in s["attempts"]], [("claude", "backup"), ("codex", "first")])
        self.assertNotIn("trial_shadow", before)
        self.assertEqual(after["trial_shadow"]["outcome"], "refuse")
        self.assertFalse(after["trial_shadow"]["agreement"])
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.calls("review"))

    def test_local_worker_and_shadow_are_separate(self):
        self.scenario(codex=["sort:feature"], review=[SCORE])
        self.assertEqual(self.job("Update the introduction in docs/intro.md"), 0)
        state = self.state()
        [worker] = state["attempts"]
        self.assertEqual(worker["tool"], "ollama")
        self.assertNotEqual(state["trial_shadow"]["event_id"], worker["trial"]["event_id"])
        self.assertEqual([json.loads(row["prompt"])["kind"] for row in self.calls("review")], ["worker"])
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(sum("tools" in body for body in self.requests()), 1)

    def test_invalid_route_is_recorded_but_cannot_dispatch(self):
        self.local = [SHOW, done(json.dumps(dict(PROPOSAL, route="made_up")))]
        self.assertEqual(self.job(), 0)
        shadow = self.state()["trial_shadow"]
        self.assertEqual(shadow["outcome"], "invalid")
        self.assertIsNone(shadow["agreement"])
        self.assertIsNone(shadow["recommendation"])
        self.assertFalse(self.calls("review"))
        self.assertEqual(self.state()["route"], "feature")
        for bad in (dict(PROPOSAL, refuse=1), dict(PROPOSAL, reason=""), dict(PROPOSAL, handoff=True, refuse=True),
                    dict(PROPOSAL, extra=True), dict(PROPOSAL, route=[])):
            with self.assertRaises(ValueError):
                trial.recommendation(json.dumps(bad), self.cfg)

    def test_proposed_handoff_is_recorded_without_calling_a_sorter(self):
        self.local = [SHOW, done(json.dumps(dict(PROPOSAL, handoff=True)))]
        self.assertEqual(self.job(), 0)
        shadow = self.state()["trial_shadow"]
        self.assertEqual(shadow["handoff_to"], "hosted sorter")
        self.assertFalse(shadow["agreement"])
        self.assertEqual([row["tool"] for row in self.calls()], ["claude"])

    def test_model_error_unrequested_tool_and_deadline_have_no_worker_effect(self):
        for reply, result in [("disconnect", "error"), (calls(("read_file", {"path": "README.md"})), "error"),
                              ("hang", "timeout")]:
            with self.subTest(result=result), mock.patch.object(trial, "SHADOW_SECONDS", 1):
                self.local = [SHOW, reply]
                self.assertEqual(self.job(), 0)
                state = self.state()
                self.assertEqual(state["trial_shadow"]["outcome"], result)
                self.assertIsNone(state["trial_shadow"]["agreement"])
                self.assertIsNone(state["trial_shadow"]["recommendation"])
                self.assertEqual([att["tool"] for att in state["attempts"]], ["claude"])
        self.assertFalse(self.calls("review"))
        self.assertEqual(len(self.commands), 3)

    def test_stop_cancels_a_silent_local_turn_and_restart_does_not_repeat_it(self):
        self.local = [SHOW, "hang"]
        run = runs.Run.create(self.project, TASK, "feature", "passed with --route")
        trial.start_shadow(run, self.cfg)
        shadow = run.shadow
        try:
            self.assertIn("trial_shadow", runs.Run(run.dir).state)
            (run.dir / "stop").touch()
            shadow.thread.join(3)
            self.assertFalse(shadow.thread.is_alive())
        finally:
            trial.finish_shadow(run, cancel=True)
        self.assertIsNotNone(shadow.proc.returncode)
        run.save()
        self.assertEqual(run.state["trial_shadow"]["outcome"], "interrupted")
        (run.dir / "stop").unlink()
        trial.start_shadow(runs.Run(run.dir), self.cfg)
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.calls())

    def test_stale_reader_cannot_duplicate_and_stop_preserves_completed_reply(self):
        run = runs.Run.create(self.project, TASK, "feature", "passed with --route")
        stale = runs.Run(run.dir)
        trial.start_shadow(run, self.cfg)
        try:
            trial.start_shadow(stale, self.cfg)
            self.assertEqual(len(self.commands), 1)
            run.shadow.thread.join(3)
        finally:
            trial.finish_shadow(run, cancel=True)
        event = run.state["trial_shadow"]
        self.assertEqual(event["recommendation"], PROPOSAL)
        self.assertEqual(event["outcome"], "route")
        self.assertFalse(self.calls())

    def test_resuming_failed_job_does_not_repeat_recommendation(self):
        self.scenario(claude=["error", "ok"])
        self.assertEqual(self.job(), 1)
        before = self.state()["trial_shadow"]
        self.assertTrue(before["agreement"])
        with mock.patch.object(jobs, "stop_worker", return_value=False):
            self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[0])), 0)
        self.assertEqual(self.state()["trial_shadow"], before)
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.calls("review"))

    def test_restart_closes_in_flight_process_without_replay(self):
        for scored in (False, True):
            run = runs.Run.create(self.project, TASK, "feature", "passed with --route")
            event = trial.begin(self.cfg, "shadow", "shadow_route", run.id)
            run.state["trial_shadow"] = event
            child = dict(state="running", pid=1234, pid_started="fake process")
            if scored:  # saved while guesses were still graded, and stopped during the grade
                grade = trial.begin(self.cfg, "worker", "docs", run.id, attempt=1)["reviewer"]
                event.update(outcome="route", recommendation=PROPOSAL, reviewer=grade)
                run.state["trial_review"] = dict(event["reviewer"], **child)
            else:
                run.state["shadow_process"] = child
            run.save()
            with mock.patch.object(jobs, "stop_worker", return_value=True) as stop:
                self.assertEqual(engine.resume(self.cfg, runs.Run(run.dir)), 0)
            self.assertEqual(stop.call_count, 1)
            state = self.state()
            if scored:
                self.assertEqual(state["trial_shadow"]["reviewer"]["status"], "interrupted")
            else:
                self.assertEqual(state["trial_shadow"]["outcome"], "interrupted")
                self.assertNotIn("reviewer", state["trial_shadow"])
            self.assertNotIn("shadow_process", state)
            self.assertNotIn("trial_review", state)
        self.assertFalse(self.commands)
        self.assertFalse(self.calls("review"))

    def test_recording_finishes_after_expiry_and_exception_never_restarts_worker(self):
        original = trial._record_shadow

        def expire(*args):
            self.clock.return_value = START + timedelta(days=30)
            return original(*args)

        with mock.patch.object(trial, "_record_shadow", side_effect=expire):
            self.assertEqual(self.job(), 0)
        self.assertEqual(self.state()["trial_shadow"]["outcome"], "route")
        self.clock.return_value = START
        with mock.patch.object(trial, "_record_shadow", side_effect=RuntimeError):
            self.assertEqual(self.job(), 0)
        self.assertEqual(self.state()["trial_shadow"]["outcome"], "error")
        self.assertEqual(len(self.calls("claude")), 2)
