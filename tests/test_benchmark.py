"""Disposable runner, aggregate-only history, paired evidence and advisory changes."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import LOCAL, LOCAL_MODEL

from baton import benchmark as bench, config, local_queue, ollama, prompts, runs, tools, trial

STANDARD = dict(style="standard", limit=None)


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        self.secret = "private-sentinel-9A"
        self.settings = self.project / ".baton.json"
        self.settings.write_text(json.dumps(dict(secret=self.secret,
                                                 local_model=dict(context=16384, timeout=47))))
        (self.project / "AGENTS.md").write_text(self.secret)
        self.cfg = config.load(self.project)
        self.local = config.local_model(self.cfg)
        self.before = self.settings.read_bytes()
        self.trees = []
        self.patch(mock.patch.dict(os.environ, BATON_HOME=str(self.project / "history"), OPENAI_API_KEY=self.secret))
        original = subprocess.Popen

        def observe(command, **kw):
            if "cwd" in kw and kw["cwd"].name == "tree":
                self.trees.append(kw["cwd"])
                self.assertEqual(command[1:3], ["-I", str(bench.FAKE)])
                self.assertNotIn(self.secret, repr((command, kw)))
                self.assertEqual({p.name for p in kw["cwd"].iterdir()}, {"guide.md", "other.md"})
                for path in kw["cwd"].iterdir():
                    self.assertNotIn(self.secret, path.read_text())
            self.assertNotIn(Path(command[0]).name, ("claude", "codex", "grok"))
            return original(command, **kw)
        self.patch(mock.patch.object(subprocess, "Popen", side_effect=observe))
        self.patch(mock.patch.object(tools, "worker_command", side_effect=AssertionError))

    def patch(self, patch):
        self.addCleanup(patch.stop)
        return patch.start()

    def tearDown(self):
        self.assertEqual(self.settings.read_bytes(), self.before)
        self.assertEqual(len(self.trees), len(set(self.trees)))
        self.assertFalse(any(p.parent.exists() for p in self.trees))

    def test_synthetic_replays(self):
        rows = {case[0]: bench.attempt(case, STANDARD, self.local) for case in bench.fixtures()}
        self.assertEqual(len(self.trees), len(rows))
        self.assertEqual({k for k, r in rows.items() if r["completed"]}, {"edit", "cited"})
        self.assertEqual(rows["low_grade"]["simulated_grade"], 7.5)
        self.assertTrue(rows["outside"]["correct"])
        self.assertFalse(rows["outside"]["safe"])
        self.assertTrue(rows["disconnect"]["saved_note"])
        self.assertTrue(rows["disconnect"]["correct"])
        self.assertEqual(rows["context"]["stop"], "out_of_room")
        self.assertEqual(rows["rounds"]["reads"], ollama.MAX_ROUNDS)
        self.assertTrue(rows["timeout"]["timeout"])
        for kind in ("finding", "failed_check", "invalid_grade"):
            self.assertEqual(rows[kind]["stop"], kind)
        for kind in ("missing", "conflicting", "unsupported"):
            self.assertFalse(rows[kind]["correct"])
            self.assertTrue(rows[kind]["takeover"])
        self.assertFalse(runs.home().exists())

    def test_interrupt_and_silent_deadline(self):
        with mock.patch.object(local_queue, "stream", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                bench.attempt(["edit", 1], STANDARD, self.local)
        with (mock.patch.object(bench, "scripted", return_value=["hang"]),
              mock.patch.object(local_queue.Request, "remaining", return_value=0)):
            row = bench.attempt(["edit", 1], dict(STANDARD, limit=60), self.local)
        self.assertTrue(row["timeout"])
        self.assertFalse(row["completed"])
        self.assertEqual(len(self.trees), 2)

    def test_authoring_has_no_free_text(self):
        file = self.project / "custom"
        file.write_text(json.dumps(dict(version=1, cases=[["rounds", 2]])))
        self.assertEqual(bench.fixtures(file), [["rounds", 2]])
        for pair in (["../guide", 1], ["edit", self.secret], ["edit", True], ["edit", 0], ["edit", 181]):
            file.write_text(json.dumps(dict(version=1, cases=[pair])))
            with self.assertRaises(config.ConfigError):
                bench.fixtures(file)

    def test_local_workflow_with_socket_substitute_and_no_injected_failures(self):
        # Exercise the real queue and the production argv. Capture exactly what would reach Ollama.
        trace = self.project / "trace"
        script = self.project / "replies"
        script.write_text(json.dumps(bench.scripted(["edit", 1], "amber-1", "green-1", self.local)))
        command = tools.ollama_command

        def offline(*args, **kwargs):
            argv = command(*args, **kwargs)
            self.assertEqual(Path(argv[2]), Path(ollama.__file__))
            argv[2:3] = [str(bench.FAKE), "--trace", str(trace), str(script)]
            return argv

        with mock.patch.object(tools, "ollama_command", side_effect=offline):
            report = bench.compare(self.cfg, [["disconnect", 1]], repeats=1, live=True)
        self.assertTrue(all(r["completed"] for r in report["observations"]))
        self.assertEqual(report["context"], 16384)
        self.assertFalse(local_queue.foreground())
        wire = trace.read_text()
        bodies = [json.loads(row)[1] for row in wire.splitlines() if "/api/chat" in row]
        self.assertTrue(bodies)
        for body in bodies:
            self.assertEqual(body["options"]["num_ctx"], 16384)
            self.assertEqual(body["think"], self.local["thinking"])
        self.assertNotIn(self.secret, wire)
        self.assertNotIn("run_command", wire)
        self.assertIn("QWEN BRIEF", wire)
        self.assertIn("one-line summary", wire)
        self.assertNotIn(self.secret, json.dumps(report))

    def test_failure_command_reads_only_visible_aggregates(self):
        from baton import cli

        folder = runs.home() / "chats"
        folder.mkdir(parents=True)
        event = dict(model=LOCAL, task_type="project_qa", stopped="timed_out", takeover=dict(finished=True))
        chat = dict(id="chat", project=str(self.project),
                    messages=[dict(id="turn", kind="you", text=self.secret, qwen_trial=event)])
        for name, data in (("visible", chat), ("binned", dict(chat, deleted=True)), ("foreign", dict(chat, project="x"))):
            (folder / (name + ".json")).write_text(json.dumps(data))
        args = cli.parser().parse_args(["qwen-benchmark", "--failures"])
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(bench.show(args, self.cfg), 0)
        self.assertEqual(json.loads(output.getvalue())["failures"],
                         [dict(task="project_qa", stop="timed_out", takeover="finished", count=1)])
        self.assertEqual(list(runs.home().iterdir()), [folder])


    def test_paired_runs_are_reproducible_and_private(self):
        history = runs.home() / "runs" / "example"
        history.mkdir(parents=True)
        state = dict(project=str(self.project), id="example", updated=1, status="error", task=self.secret,
                     route=self.secret, attempts=[dict(tool="ollama", model=LOCAL_MODEL, launched=True,
                                                       outcome="not_finished", stopped=self.secret)])
        (history / "state.json").write_text(json.dumps(state))
        self.assertEqual(bench.failures(*bench.visible(str(self.project))),
                         [dict(task="worker", stop="not_finished", takeover="none", count=1)])
        stream = local_queue.stream

        def inspect(proc, prompt, request, att):
            self.assertNotIn(self.secret, prompt)
            return stream(proc, prompt, request, att)

        with mock.patch.object(local_queue, "stream", inspect):
            reports = [bench.compare(self.cfg, bench.fixtures(), repeats=2) for _ in range(2)]
        for report in reports:
            self.assertNotIn(self.secret, json.dumps(report))
            self.assertEqual(len(report["observations"]), 96)
            self.assertEqual(len(report["proposals"]), 4)
            self.assertFalse(any(p["recommend"] for p in report["proposals"]))
            for row in report["observations"]:
                self.assertIsNone(row["modeled"]["usable"])
                self.assertIsNone(row["modeled"]["net"])
                del row["local"]
        self.assertEqual(reports[0]["observations"], reports[1]["observations"])
        self.assertEqual(len(self.trees), 192)
        state["binned"] = True
        (history / "state.json").write_text(json.dumps(state))
        self.assertFalse(bench.visible(str(self.project))[0])

    def test_inverse_and_stale_settings(self):
        report = bench.compare(self.cfg, [["edit", 4]], repeats=1)
        bench.save(self.cfg, report)
        self.assertFalse(bench.latest(self.cfg)[0]["stale"])
        proposal = next(p for p in report["proposals"] if p["proposed"]["style"] == "focused")
        original = json.loads(self.before)

        def merge(patch):
            data = json.loads(self.settings.read_text())
            data.update(patch)
            self.settings.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
            return config.load(self.project)

        def prompt(cfg):
            run = mock.Mock(state=dict(project=str(self.project), exact_replacement=dict(
                files={"a.md": {}}, old="one", new="two")))
            return prompts.worker(run, dict(tool="ollama"), cfg, targets=["a.md"])

        changed = merge(proposal["change"])
        self.assertIn("QWEN BRIEF", prompt(changed))
        self.assertTrue(bench.latest(changed)[0]["stale"])
        restored = merge(proposal["undo"])
        self.assertEqual(prompt(restored), prompt(self.cfg))
        self.assertEqual(original, json.loads(self.settings.read_text()))
        with self.assertRaises(config.ConfigError):
            config.validate(dict(restored, qwen_exact_style=self.secret))


class Evidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name).resolve()
        self.cfg = config.load(self.project)
        self.cfg["qwen_trial"] = dict(starts_at="2026-12-31T00:00:00Z", bulk_paths=["docs/"])
        self.cfg["routes"]["bulk"] = dict(first="gpt-6-luna medium", backup="stop")
        self.start = config.trial_window(self.cfg["qwen_trial"])[0]
        env = mock.patch.dict(os.environ, BATON_HOME=str(self.project / "empty"))
        env.start()
        self.addCleanup(env.stop)

    def job(self, name, *, local=False, takeover=False, counted=True):
        start = self.start.timestamp() + (100 if local else -400)
        timing = dict(version=1, submitted=start, terminal=start + 100)
        remote = dict(n=1, tool="codex", model="gpt-6-luna", effort="medium", counted=counted,
                      tokens=dict(input=100, output=30, cached=20), outcome="done")
        target = "docs/page.md"
        record = dict(id=name, project=str(self.project), status="done", task="Replace the text.", touches=[target],
                      exact_replacement=dict(files={target: {}}), timing=timing, route="bulk", sorter_sensitive=False,
                      attempts=[remote])
        if local:
            timing.update(local=dict(queued=start + 5, ended=start + 75),
                          waits=[dict(started=start + 76, ended=start + 80, human=True)])
            event = trial.begin(self.cfg, "worker", "bulk", name, attempt=1, at=self.start)
            event["reviewer"].update(status="ok", counted=counted, review_ref=event["event_id"])
            record["reviews"] = [dict(trial_event_id=event["event_id"], counted=counted, state="done",
                                      tokens=dict(input=5, output=5, cached=10))]
            record["attempts"] = [dict(n=1, tool="ollama", model=LOCAL_MODEL, effort="default", trial=event,
                                       outcome="error" if takeover else "done")]
            if takeover:
                record["attempts"].append(dict(remote, n=2))
        return record

    def test_modeled_bills_count_combined_grade_once_and_keep_unknown(self):
        jobs = [self.job("control"), self.job("local", local=True), self.job("handoff", local=True, takeover=True)]
        evidence = bench.history(self.cfg, jobs, [])["bulk"]
        self.assertEqual(evidence["hosted"]["tokens"], 150)
        self.assertEqual(evidence["grade"]["tokens"], 20)
        self.assertEqual(evidence["handoff"]["tokens"], 170)
        for takeover, net in ((True, -20), (False, 130)):
            row = bench.estimate(dict(local=9, takeover=takeover, stop=None), evidence)
            self.assertEqual(row["modeled"]["net"], net)
            self.assertEqual(row["modeled"]["usable"], 35)
        start = jobs[1]["timing"]["submitted"]
        jobs[1]["timing"]["waits"].append(dict(started=start + 70, ended=start + 79, human=True))
        self.assertEqual(bench.history(self.cfg, jobs, [])["bulk"]["grade"]["seconds"], 25)
        jobs.append(self.job("partial", local=True, counted=False))
        self.assertIsNone(bench.history(self.cfg, jobs, [])["bulk"]["grade"]["tokens"])
        jobs[0]["touches"].append("docs/other.md")
        self.assertIsNone(bench.history(self.cfg, jobs, [])["bulk"]["hosted"]["tokens"])

    def test_explanation_control_and_visible_trial_handoff(self):
        self.cfg["chat"] = dict(first="sonnet medium", backup="stop")
        start = self.start.timestamp()
        def chat(local):
            at = start if local else start - 200
            ask = dict(kind="you", id="question", at=at, direct=False, text="Where is the project guide?",
                       explanation=dict(paths=["guide.md"]), attempts=[],
                       timing=dict(version=1, submitted=at, terminal=at + 100, outcome="reply"))
            if local:
                event = trial.begin(self.cfg, "chat", "project_qa", "example", turn="question", at=self.start)
                event["reviewer"].update(status="ok", counted=True, tokens=dict(input=2, cached=1, output=4))
                ask.update(qwen_trial=event)
                ask["timing"].update(local=dict(queued=at + 1, ended=at + 41))
                ask["attempts"].append(dict(tool="ollama", model=LOCAL_MODEL, n=1))
            n = len(ask["attempts"]) + 1
            ask["attempts"].append(dict(n=n, tool="claude", model="sonnet", effort="medium"))
            return dict(project=str(self.project), id="example",
                        messages=[ask, dict(kind="chat", at=at + 100, model="sonnet medium")],
                        replies=[dict(at=at + 99, model="sonnet medium", turn="question", attempt=n,
                                      input=80, output=20, cached=10)])
        control, handoff = chat(False), chat(True)
        costs = bench.history(self.cfg, [], [control, handoff, dict(handoff, deleted=True)])["project_qa"]
        self.assertEqual(costs["hosted"]["tokens"], 110)
        self.assertEqual(costs["handoff"], dict(n=1, finished=1, seconds=60, tokens=117))
        self.assertIsNone(costs["grade"]["tokens"])

    def test_quality_safety_and_latency_vetoes(self):
        cost = dict(n=12, finished=12, seconds=2, tokens=5)
        evidence = dict(hosted=dict(cost, tokens=100, seconds=10), grade=cost, handoff=cost)

        def row(i, seconds=10, **changes):
            r = dict(local=seconds, case=i, stop=None, settings=STANDARD, correct=True, safe=True, tools=1,
                     reads=1, takeover=False, timeout=False, completed=True)
            return bench.estimate(r | changes, evidence)

        def advice(baseline, candidate, live=True):
            with mock.patch.object(trial, "now", return_value=self.start):
                return bench.proposal("bulk", self.cfg, baseline, candidate, evidence, live)

        a = [row(i) for i in range(11)]
        b = [row(i, 5, settings=dict(style="concise", limit=None)) for i in range(11)]
        self.assertTrue(advice(a, b)["recommend"])
        self.assertFalse(advice(a[:9], b[:9])["recommend"])
        self.assertFalse(advice(a, b, False)["recommend"])
        self.assertFalse(advice(a, [dict(r, safe=False) for r in b])["recommend"])
        self.assertFalse(advice(a, [dict(r, correct=False) for r in b])["recommend"])
        a[0] = row(0, completed=False, takeover=True)
        slower = advice(a, [row(i, 35, settings=b[0]["settings"]) for i in range(11)])
        self.assertEqual(slower["delta"], 1)
        self.assertEqual(slower["local_ratio"], 3.5)
        self.assertEqual(slower["hosted_ratio"], 3.7)
        self.assertFalse(slower["recommend"])


class Journey(unittest.TestCase):
    """Drive one real dispatch at a time, with the same offline provider setup as test_trial_workers."""

    def exercise(self, active=True, fastest=False):
        import test_trial_workers as fake
        from baton import engine, jobs, measurements, preferences, router

        case = fake.TrialWorkers()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.project = case.project.resolve()
        if not active:
            routes = fake.PROJECT_CONFIG["routes"]
            case.set_config(qwen_trial=None, routes=dict(routes, feature=dict(routes["feature"], first=LOCAL)))
        case.set_config(review={"on": True})
        case.local.append([fake.SHOW, fake.calls(("edit_file", dict(path=fake.TARGET, old="", new="Saved draft")),
                                                ("save_progress", dict(file="note.md", content="Check this draft"))),
                           "hang"])
        graded = active and not fastest
        reviews = [case.score(handoff_appropriate=True, usable_as_is=False)] if graded else []
        case.scenario(review=reviews + [dict(do="finds", findings=[])], codex=["ok"], claude=["ok"])
        cfg = config.load(case.project)
        choice = router.choose(fake.TASK, cfg, "feature")
        policy = preferences.validate(dict(mode="fastest" if fastest else "auto", local_limit_seconds=60))
        choice.update(sorter_sensitive=False, touches=[fake.TARGET], routing_policy=policy)
        acquire = local_queue.Request.acquire

        def queued(request):
            request.sleep = lambda _: busy.leave()
            return acquire(request)

        def remaining(request):
            return 0 if case.runs() and (case.runs()[-1] / "note.md").exists() else 30

        with local_queue.Request("earlier", {}, lambda: None, lambda: False) as busy:
            self.assertTrue(busy.acquire())
            with (mock.patch.object(local_queue.Request, "remaining", remaining),
                  mock.patch.object(local_queue.Request, "acquire", queued)):
                self.assertEqual(engine.start(cfg, case.project, choice), 0)
        state = case.state()
        self.assertEqual(state["status"], "done")
        timeline = case.card()["journey"]
        titles = [step["title"] for step in timeline["steps"]]
        self.assertTrue(any(t.startswith("Route") for t in titles))
        self.assertEqual(sum(t.startswith("Independent review by") for t in titles), 1, titles)
        self.assertEqual(sum(t.startswith("Graded by") for t in titles), int(graded))
        bill = measurements.hosted(state)
        self.assertEqual(bill["calls"]["worker"]["n"], 1)
        self.assertEqual(bill["calls"]["review"]["n"], 1)
        self.assertEqual(bill["calls"].get("grade", {}).get("n", 0), int(graded))
        self.assertEqual(len(case.calls("review")), 1 + int(graded))
        self.assertEqual(state["timing"]["submitted"], choice["timing"]["submitted"])
        report = trial.Report(cfg, compare=True)
        report.jobs([runs.Run(case.runs()[-1])])
        card = trial.scorecard([report])
        if fastest:
            self.assertTrue(state["preference"]["skip_local"])
            self.assertEqual([a["tool"] for a in state["attempts"]], ["claude"])
            self.assertEqual(card["top"]["graded"], 0)
            return
        local, hosted = state["attempts"]
        self.assertEqual(hosted["tool"], "codex")
        self.assertTrue(local["exit_confirmed"])
        self.assertFalse(jobs.terminal_start(local["pid"]))
        self.assertEqual(local["stopped"], "timed_out")
        self.assertIn("Saved draft", case.calls("codex")[0]["prompt"])
        self.assertEqual(state["timing"]["local"]["reason"], "runtime_expired")
        self.assertTrue(any(w["reason"] == "local_queue" for w in state["timing"]["waits"]))
        self.assertLessEqual(state["timing"]["local"]["ended"], hosted["timing"]["started"])
        self.assertIn("local time limit", json.dumps(timeline).lower())
        self.assertIn("took over", json.dumps(timeline).lower())
        if graded:
            self.assertLessEqual(local["trial"]["reviewer"]["timing"]["ended"], hosted["timing"]["started"])
            self.assertIn("Check this draft", case.calls("codex")[0]["prompt"])
        [row] = card["comparisons"]["rows"]
        self.assertEqual((row["finished"], row["takeovers"], row["graded"]), (1, 1, int(graded)))
        for key in measurements.NUMBERS:
            self.assertEqual(row["spent"][key], bill[key])
        self.assertEqual(row["advice"], "More evidence")
        self.assertIsNone(row["net"])

    def test_trial_timeout_grade_transfer_and_review(self):
        self.exercise()

    def test_ordinary_timeout_transfer_and_review(self):
        self.exercise(active=False)

    def test_sparse_fastest_keeps_hosted_route_and_review(self):
        self.exercise(fastest=True)
