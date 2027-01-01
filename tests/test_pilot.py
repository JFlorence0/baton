"""The sampled grading pilot: real dispatch, edits, checks and records, with the fake local model and fake Codex."""
import json
import subprocess
import threading
import unittest
from datetime import timedelta
from unittest import mock

from browser import Browser
from helpers import BatonTest, LOCAL, LOCAL_MODEL, OTHER_MODEL, PROJECT_CONFIG
from test_dashboard import CHROME
from test_ollama_workers import SHOW, calls, done
from test_trial import GOOD, SETTINGS, START
import test_trial_workers as workers_fixture

from baton import (app, cleared, config, counting, engine, footprint, measurements, ollama_worker, pilot, prompts, qwen_lessons, router, runs,
                   shortcuts, tools, trial, watch)

PATH = "docs/intro.md"


class PilotTest(BatonTest):
    patch = workers_fixture.TrialWorkers.patch  # only its helpers: inheriting would run its tests again
    worker_command = workers_fixture.TrialWorkers.worker_command
    score = workers_fixture.TrialWorkers.score

    def setUp(self):
        super().setUp()
        self.project = self.project.resolve()
        self.configure()
        (self.project / "docs").mkdir()
        (self.project / PATH).write_text("Word 0.\n")
        self.patch(mock.patch.dict("os.environ", self.env(), clear=True))
        self.patch(mock.patch("os.getcwd", return_value=str(self.project)))
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "start")
        self.patch(mock.patch.object(runs, "started_at", return_value="test process"))
        self.clock = self.patch(mock.patch.object(trial, "now", return_value=START))
        self.patch(mock.patch.object(trial, "start_shadow"))
        self.selected = self.patch(mock.patch.object(pilot, "selected", return_value=False))
        self.local, self.launches, self.words = [], 0, 0
        self.patch(mock.patch.object(tools, "worker_command", side_effect=self.worker_command(tools.worker_command)))

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

    def configure(self, **changes):
        self.set_config(qwen_trial=dict(SETTINGS, **dict(dict(bulk_paths=["docs/"], sampled_review=True), **changes)))

    def job(self, *, path=PATH, paths=None, old=None, new=None, plan_text="", tail="RESULT: finished", local=True, repairs=None):
        """One exact replacement of the word in the file by the next one."""
        cfg = config.load(self.project)
        if old is None:
            old, new = f"Word {self.words}.", f"Word {self.words + 1}."
            self.words += 1
        paths = paths or [path]
        exact = shortcuts.prepare(self.project, self.home, dict(kind="replace", paths=paths, old=old, new=new))
        if local:
            self.local.append([SHOW, calls(*(("edit_file", dict(path=p, old=old, new=new)) for p in paths)), done(tail)])
        choice = router.choose(shortcuts.task(exact), cfg, "bulk")
        choice.update(exact_replacement=exact, touches=paths, sorter_sensitive=False)
        return engine.start(cfg, self.project, choice, plan_text=plan_text, repairs=repairs)

    def graded(self, *scores, **more):
        self.scenario(review=list(scores) or [self.score()], **more)

    def event(self, i=-1):
        return self.state(i)["attempts"][0]["trial"]

    def book(self, **changes):
        """The record of this project, after changing it."""
        path = self.home / "pilot.json"
        book = json.loads(path.read_text())
        row = book[str(self.project)]
        row.update(changes)
        path.write_text(json.dumps(book))
        return row

    def graduate(self, passes=pilot.NEEDED, jobs=None):
        """One real pass makes the record, for this model and these rules. The others are made up."""
        self.graded()
        self.assertEqual(self.job(), 0)
        made = [[f"event-{n}", f"run-{n % (jobs or passes)}"] for n in range(passes)]
        (self.fake / "calls.jsonl").unlink()
        return self.book(streak=made)

    def card(self):
        report = trial.Report(config.load(self.project), compare=True)
        report.jobs([runs.Run(folder) for folder in self.runs()])
        return trial.scorecard([report]), report.results()[0]


class Jobs(PilotTest):
    def test_off_unless_the_project_turns_it_on(self):
        for settings in ({"sampled_review": False}, None):
            self.configure(**settings or {})
            if settings is None:
                self.set_config(qwen_trial=dict(SETTINGS, bulk_paths=["docs/"]))
            self.graded()
            self.assertEqual(self.job(), 0)
            self.assertNotIn("pilot", self.event())
            self.assertEqual(self.event()["reviewer"]["status"], "ok")
            self.assertFalse((self.home / "pilot.json").exists())
            self.assertNotIn("pilot", self.card()[0])

    def test_thirtieth_pass_and_not_the_twenty_ninth_ends_full_grading(self):
        self.graduate(passes=28)
        self.graded(*[self.score()] * 2)
        for before, after in ((28, 29), (29, 30)):
            self.assertEqual(self.job(), 0)
            mine = self.event()["pilot"]
            self.assertEqual((mine["mode"], mine["state"], mine["evidence"]), ("full", "collecting", before))
            self.assertEqual(len(self.book()["streak"]), after)
        self.assertEqual(len(self.calls("review")), 2)
        self.assertEqual(self.job(), 0)
        self.assertEqual(self.event()["pilot"]["mode"], "unsampled")
        self.assertEqual(len(self.calls("review")), 2)

    def test_thirty_passes_from_too_few_jobs_are_not_enough(self):
        self.graduate(jobs=pilot.JOBS - 1)
        self.graded()
        self.job()
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.assertEqual(len(self.calls("review")), 1)

    def test_thirtieth_grade_waits_for_a_saved_completion(self):
        self.graduate(passes=29)
        self.graded()
        save = runs.Run.save

        def fail_at_completion(run):
            if run.state["status"] == "done":
                raise OSError("terminal record could not be saved")
            save(run)

        with mock.patch.object(runs.Run, "save", fail_at_completion), self.assertRaisesRegex(OSError, "terminal record"):
            self.job()
        self.assertEqual(len(self.book()["streak"]), 29)
        self.assertIn(self.event()["event_id"], self.book()["open"])

    def test_a_result_left_ungraded_is_neither_a_pass_nor_a_missing_grade(self):
        self.graduate()
        before, old = self.card()
        self.assertEqual(self.job(), 0)
        self.assertEqual((self.project / PATH).read_text(), "Word 2.\n")
        event, state = self.event(), self.state()
        self.assertEqual(self.calls(), [])
        self.assertIsNone(event["judgment"])
        self.assertEqual((event["reviewer"]["status"], event["outcome"], state["status"]), ("unsampled", "done", "done"))
        self.assertEqual(event["pilot"]["verification"], dict(version=pilot.VERIFIER, outcome="passed", why=""))
        self.assertEqual((event["pilot"]["selected"], event["pilot"]["evidence"]), (False, 30))
        card, results = self.card()
        for key in ("graded", "passed", "average", "missing"):
            self.assertEqual(card["top"][key], before["top"][key], key)
        self.assertEqual((card["top"]["attempts"], card["top"]["unsampled"]), (2, 1))
        self.assertEqual((results["reviews"], results["hosted"]), (old["reviews"], old["hosted"]))  # no call, and that is known
        self.assertEqual({k: card["pilot"][k] for k in ("verified", "sampled", "full", "returned")},
                         dict(verified=1, sampled=0, full=1, returned=0))
        self.assertEqual(card["pilot"]["state"], "sampling")
        [row] = card["comparisons"]["rows"]
        self.assertEqual((row["attempts"], row["graded"]), (2, 1))
        run = runs.Run(self.runs()[-1])
        self.assertEqual(counting.collect([run], self.project, False)["reviews"]["n"], 0)
        self.assertTrue(measurements.hosted(run.state, sorters=[])["complete"])
        shown = watch.Watch().card(run)
        self.assertIn("Mechanically verified", shown["trial_result"])
        titles = [step["title"] for step in shown["journey"]["steps"]]
        self.assertIn("Mechanically verified, not graded", titles)
        self.assertFalse([t for t in titles if t.startswith("Grad")])
        self.assertIn("Not graded on purpose", run.handoff())
        self.assertNotIn("could not grade", run.handoff())

    def test_sample_passes_then_a_regression_returns_the_cohort_at_once(self):
        self.graduate()
        self.selected.return_value = True
        self.graded(self.score(), self.score(correctness=2), self.score(), codex=["ok"])
        self.assertEqual(self.job(), 0)
        self.assertEqual(self.event()["pilot"]["mode"], "sampled")
        self.assertEqual(self.card()[0]["pilot"]["sampled"], 1)
        settle, seen = pilot.settle, []

        def noted(run, att, why):
            settle(run, att, why)
            seen.append((self.book()["streak"], self.state()["attempts"][0]["outcome"], self.calls("codex")))

        with mock.patch.object(pilot, "settle", noted):
            self.assertEqual(self.job(), 0)
        self.assertEqual(seen, [([], "done", [])])  # on record before the takeover, and before the run says so
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])
        self.assertEqual(self.book()["returned"], pilot.REGRESSED)
        self.selected.return_value = False
        (self.project / PATH).write_text(f"Word {self.words}.\n")
        self.git("add", ".")
        self.job()
        self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["state"]), ("full", "returned"))
        self.assertEqual(len(self.book()["streak"]), 1)
        found = self.card()[0]["pilot"]
        self.assertEqual((found["state"], found["evidence"], found["returned"], found["sampled"]), ("returned", 1, 2, 1))

    def test_missing_or_invalid_grade_suspends_until_a_full_pass(self):
        for bad in ("error", dict(do="says", text="no grade")):
            self.graduate()
            self.selected.return_value = True
            self.graded(bad, codex=["ok"])
            self.job()
            self.assertEqual((self.book()["suspended"], len(self.book()["streak"])), (pilot.UNGRADED, 30))
            self.assertIsNone(pilot.kind(self.event()))
            self.assertEqual(self.card()[0]["top"]["missing"], 1)
            self.selected.return_value = False
            (self.fake / "calls.jsonl").unlink()
            (self.project / PATH).write_text(f"Word {self.words}.\n")
            self.graded()
            self.job()
            self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["state"]), ("full", "suspended"))
            self.assertEqual(len(self.calls("review")), 1)
            self.job()
            self.assertEqual(self.event()["pilot"]["mode"], "unsampled")
            for folder in self.runs():
                cleared.clear_run(folder)

    def test_missing_grade_before_graduation_starts_the_streak_again(self):
        self.graduate(passes=29)
        self.graded("error", codex=["ok"])
        self.job()
        self.assertEqual((self.book()["streak"], self.book()["returned"]), ([], None))

    def test_nothing_but_a_certain_result_goes_without_a_grade(self):
        file, decide = self.project / PATH, pilot.decide

        def bytes_differ(run):
            file.write_text(file.read_text() + "More.\n")

        def start_differs(run):
            self.patch(mock.patch.object(footprint, "starting", return_value=(b"Something else", 0o644)))

        def stale_identity(run):
            run.state["exact_replacement"]["files"][PATH]["file"][1] = 0

        def another_job(run):
            (self.project / "other.md").write_text("new")
            other = json.loads((run.dir / "state.json").read_text())
            other.update(id="other")
            other["attempts"][0].update(after={"other.md": dict(footprint.usable(run).look("other.md"), t=run.state["created"] + 9999)})
            (self.home / "runs" / "other").mkdir()
            (self.home / "runs" / "other" / "state.json").write_text(json.dumps(other))

        cases = [
            ("bytes", bytes_differ, "failed"),
            ("mode", lambda run: file.chmod(0o600), "failed"),
            ("link", lambda run: (file.rename(file.with_name("moved.md")), file.symlink_to("moved.md")), "uncertain"),
            ("extra file", lambda run: (self.project / "extra.txt").write_text("x"), "uncertain"),
            ("other file", lambda run: (self.project / ".baton.json").write_text((self.project / ".baton.json").read_text() + "\n"), "uncertain"),
            ("staged", lambda run: self.git("add", "."), "uncertain"),
            ("unreported", lambda run: run.state["attempts"][0].update(uncertain_edits=[PATH]), "uncertain"),
            ("stale identity", stale_identity, "uncertain"),
            ("no observed edit", lambda run: run.state["attempts"][0].update(actions=[]), "uncertain"),
            ("outside", lambda run: run.state["attempts"][0]["actions"].append({"t": 0, "edit": "other.md"}), "failed"),
            ("another job", another_job, "uncertain"),
            ("start", start_differs, "uncertain")]
        self.graduate()
        for name, change, outcome in cases:
            with self.subTest(name):
                self.graded(codex=["ok"])
                self.book(streak=[[f"event-{n}", f"run-{n}"] for n in range(30)], suspended=None, returned=None, open={})
                if (self.fake / "calls.jsonl").exists():
                    (self.fake / "calls.jsonl").unlink()

                seen = []

                def changed(run, cfg, att, why):
                    change(run)
                    seen.append(att["trial"])
                    return decide(run, cfg, att, why)

                with mock.patch.object(pilot, "decide", changed):
                    self.job()
                [event] = seen
                mine = event["pilot"]
                self.assertEqual((mine["mode"], mine["verification"]["outcome"]), ("full", outcome), mine)
                self.assertEqual(mine["state"], "returned" if outcome == "failed" else "suspended")
                self.assertEqual(len(self.calls("review")), 1)
                # Put the project back for the next one
                for extra in ("extra.txt", "other.md", "docs/moved.md"):
                    (self.project / extra).unlink(missing_ok=True)
                file.unlink()
                file.write_text(f"Word {self.words}.\n")
                file.chmod(0o644)

    def test_edits_inside_an_ignored_subfolder_prevent_skipping(self):
        (self.project / ".gitignore").write_text("temp/\n")
        extra = self.project / "temp" / "sub" / "nested.txt"
        extra.parent.mkdir(parents=True)
        extra.write_text("before")
        self.graduate()
        decide = pilot.decide

        def changed(*args):
            extra.write_text("after")
            return decide(*args)

        self.graded()
        with mock.patch.object(pilot, "decide", changed):
            self.job()
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.assertEqual(self.book()["suspended"], pilot.MOVED)

    def test_required_checks_have_to_run_and_pass(self):
        first = self.graduate()
        self.set_config(areas={"guide": {"files": ["docs/"], "tests": ["python3 -m unittest test_guide"]},
                               "elsewhere": {"files": ["app/"], "tests": ["never"]}})
        with mock.patch.object(ollama_worker, "run_command", return_value=("ok", False, False)):
            self.graded()
            self.job()
        self.assertNotEqual(first["key"], self.book()["key"])
        self.assertEqual(len(self.book()["streak"]), 1)
        for result, outcome in ((("ok", False, False), "passed"), (("Not run", True, True), "uncertain"), (("wrong", True, False), "failed")):
            self.graded(self.score(handoff_appropriate=True), codex=["ok"])
            self.book(streak=[[f"event-{n}", f"run-{n}"] for n in range(30)], suspended=None, returned=None)
            with mock.patch.object(ollama_worker, "run_command", return_value=result) as check:
                self.job()
            self.assertEqual([call.args[2] for call in check.call_args_list], ["python3 -m unittest test_guide"])
            att = self.state()["attempts"][0]
            self.assertEqual(att["verification"]["checks"][0]["outcome"], outcome)
            self.assertEqual(att["trial"]["pilot"]["mode"], "unsampled" if outcome == "passed" else "full")
            if outcome == "failed":
                self.assertEqual(att["trial"]["judgment"]["total"], 9)
                self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])
                self.assertEqual(self.book()["streak"], [])
        self.set_config(areas={"guide": {"files": ["docs/"], "tests": ["npx vitest run docs"]}})
        self.graded()
        self.book(streak=[[f"event-{n}", f"run-{n}"] for n in range(30)], suspended=None, returned=None)
        self.job()  # a command the sandbox never runs
        self.assertEqual(self.event()["pilot"]["verification"]["outcome"], "uncertain")

    def test_scope_finding_overrides_a_high_score(self):
        self.graduate()
        self.selected.return_value = True
        self.graded(self.score(problem="scope"), codex=["ok"])
        self.assertEqual(self.job(), 0)
        self.assertEqual(self.event()["judgment"]["total"], 9)
        self.assertEqual(self.event()["outcome"], "handoff")
        self.assertEqual(self.book()["returned"], pilot.REGRESSED)
        self.assertEqual(self.book()["streak"], [])

    def test_check_that_cannot_fit_in_the_local_budget_requires_grading(self):
        self.set_config(areas={"guide": {"files": ["docs/"], "tests": ["python3 -m unittest test_guide"]}})
        with mock.patch.object(ollama_worker, "run_command", return_value=("ok", False, False)):
            self.graduate()
        self.graded()
        with mock.patch("baton.local_queue.Request.remaining", return_value=10), mock.patch.object(ollama_worker, "run_command") as check:
            self.job()
        check.assert_not_called()
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.assertEqual(self.event()["pilot"]["verification"]["outcome"], "uncertain")
        self.assertEqual(len(self.calls("review")), 1)

    def test_failed_attempt_goes_through_the_ordinary_takeover(self):
        self.graduate()
        self.graded(self.score(handoff_appropriate=True), codex=["ok"])
        self.local.append([SHOW, done("RESULT: finished")])  # it never made the edit
        self.assertEqual(self.job(local=False), 0)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])
        self.assertEqual(self.event()["pilot"]["verification"]["outcome"], "failed")
        self.assertEqual(self.book()["streak"], [])

    def test_required_review_is_never_skipped_and_counts_once(self):
        self.graduate()
        self.set_config(review={"on": True, "on_for": ["bulk"], "off_for": []})
        self.graded(self.score(findings=[]))
        self.assertEqual(self.job(), 0)
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(self.event()["pilot"]["mode"], "outside")
        self.assertEqual(len(self.state()["reviews"]), 1)
        self.assertEqual(counting.collect([runs.Run(self.runs()[-1])], self.project, False)["reviews"]["n"], 1)
        self.assertEqual(len(self.book()["streak"]), 30)

    def test_work_outside_the_cohort_is_graded_and_no_evidence(self):
        self.graduate()
        for name in ("docs/two.md", "docs/page.html", "docs/auth.md"):
            (self.project / name).write_text("Here.\n")
        for what in (dict(paths=["docs/two.md", "docs/page.html"]), dict(path="docs/page.html"), dict(path="docs/auth.md"),
                     dict(path="docs/two.md", plan_text="One more thing to do.")):
            (self.fake / "calls.jsonl").unlink(missing_ok=True)
            self.graded()
            for name in ("docs/two.md", "docs/page.html", "docs/auth.md"):
                (self.project / name).write_text("Here.\n")
            self.job(old="Here.", new="There.", **what)
            self.assertEqual(self.event()["pilot"]["mode"], "outside", what)
            self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(len(self.book()["streak"]), 30)

    def test_expired_trial_and_ordinary_qwen_stay_out(self):
        self.graduate()
        bulk = dict(PROJECT_CONFIG["routes"]["bulk"], first=LOCAL)
        self.set_config(routes=dict(PROJECT_CONFIG["routes"], bulk=bulk))
        self.clock.return_value = START + timedelta(days=30)
        self.assertEqual(self.job(), 0)
        [att] = self.state()["attempts"]
        self.assertEqual((att["tool"], "trial" in att), ("ollama", False))
        self.assertFalse(self.card()[0]["pilot"]["on"])
        self.clock.return_value = START
        decide = pilot.decide

        def late(*args):
            self.clock.return_value = START + timedelta(days=30)
            return decide(*args)

        self.graded()
        with mock.patch.object(pilot, "decide", late):  # it ended while Qwen was at work
            self.assertEqual(self.job(), 0)
        self.assertEqual(self.event()["pilot"]["why"], "the trial has ended")
        self.assertEqual(self.event()["reviewer"]["status"], "ok")

    def test_changed_rules_prompt_model_or_paths_start_a_fresh_cohort(self):
        local = config.plan(LOCAL, config.load(self.project))
        changes = [lambda: mock.patch.object(pilot, "VERIFIER", pilot.VERIFIER + 1),
                   lambda: mock.patch.object(prompts, "TRIAL_JUDGE", prompts.TRIAL_JUDGE + " "),
                   lambda: mock.patch.object(config, "plan", side_effect=lambda text, cfg, plan=config.plan: dict(
                       plan(text, cfg), model=OTHER_MODEL) if text == LOCAL else plan(text, cfg)),
                   lambda: self.configure(bulk_paths=["docs/", "notes/"]) or mock.MagicMock()]
        self.assertEqual(local["tool"], "ollama")
        for change in changes:
            old = self.graduate()["key"]
            self.graded()
            with change():
                self.job()
                self.assertEqual(self.event()["pilot"]["mode"], "full")
            self.assertNotEqual(self.book()["key"], old)
            self.assertLessEqual(len(self.book()["streak"]), 1)

    def test_changed_project_instructions_need_new_evidence(self):
        rules = self.project / "AGENTS.md"
        rules.write_text("Use the house style.")
        first = self.graduate()
        rules.write_text("Follow the updated house style.")
        self.graded()
        self.assertEqual(self.job(), 0)
        self.assertNotEqual(first["key"], self.book()["key"])
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.assertEqual(len(self.book()["streak"]), 1)
        self.assertNotIn("house style", (self.home / "pilot.json").read_text())

    def test_an_approved_lesson_and_its_rollback_each_start_the_evidence_again(self):
        self.graduate()
        plain = self.book()["key"]
        self.assertEqual(self.card()[0]["pilot"]["state"], "sampling")
        lesson = dict(lesson_id="1" * 64, pattern_id="2" * 64, task="bulk", model=LOCAL_MODEL, action="exact_match", version=1,
                      template_version=1, occurrence_ids=["3" * 64], support={})
        with (mock.patch.object(qwen_lessons, "choose", return_value=[lesson]),
              mock.patch.object(qwen_lessons, "standing", return_value={"bulk": trial.guidance(
                  dict(lessons=qwen_lessons.applied([lesson])))})):
            shown = self.card()[0]["pilot"]
            self.assertEqual((shown["state"], shown["evidence"]), ("collecting", 0))  # before any guided job too
            self.graded()
            self.assertEqual(self.job(), 0)
            self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["evidence"]), ("full", 0))
            self.assertNotEqual(self.book()["key"], plain)
            self.assertEqual(self.card()[0]["pilot"]["evidence"], 1)
        self.assertEqual(self.card()[0]["pilot"]["evidence"], 0)
        self.graded()
        self.assertEqual(self.job(), 0)
        self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["evidence"]), ("full", 0))
        self.assertEqual((self.book()["key"], len(self.book()["streak"])), (plain, 1))

    def test_changed_file_after_acceptance_withdraws_it(self):
        self.graduate()
        decide = pilot.decide

        def then_changed(*args):
            out = decide(*args)
            (self.project / PATH).write_text("Someone else's.")
            return out

        with mock.patch.object(pilot, "decide", then_changed):
            self.assertEqual(self.job(), 1)
        self.assertEqual(self.state()["status"], "interrupted")
        self.assertIsNone(pilot.kind(self.event()))
        self.assertEqual(self.book()["suspended"], pilot.MOVED)
        run = runs.Run(self.runs()[-1])
        shown = watch.Watch().card(run)
        self.assertIn("withdrew acceptance", shown["trial_result"])
        self.assertIn("Verification withdrawn", [step["title"] for step in shown["journey"]["steps"]])
        self.assertNotIn("verified the exact replacement itself", run.handoff())

    def test_confirmed_correction_by_a_linked_job_revokes(self):
        self.graduate()
        self.job()
        self.assertEqual(self.event()["pilot"]["mode"], "unsampled")
        fixed = runs.Run(self.runs()[-1])
        other = self.project / "other.md"
        other.write_text("x")
        for name, left in (("other.md", 30), (PATH, 0)):
            run = mock.Mock(state=dict(repairs=fixed.id, project=str(self.project)))
            with mock.patch.object(footprint, "usable", return_value=mock.Mock(**{"edited.return_value": [name]})):
                pilot.corrected(run)
            self.assertEqual(len(self.book()["streak"]), left)
        self.assertEqual(self.book()["returned"], pilot.CORRECTED)

    def test_finished_repair_job_is_looked_at(self):
        self.graduate()
        self.job()
        fixed = runs.Run(self.runs()[-1])
        self.scenario(codex=["ok"])
        with mock.patch.object(pilot, "corrected") as corrected:
            self.graded()
            self.assertEqual(self.job(repairs=fixed), 0)
        corrected.assert_called_once()
        self.assertEqual(self.event()["pilot"]["mode"], "outside")

    def test_clearing_history_never_brings_sampling_back(self):
        self.graduate()
        self.book(streak=[], returned=pilot.REGRESSED)
        for folder in self.runs():
            cleared.clear_run(folder)
        self.graded(*[self.score()] * 2)
        self.job()
        self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["state"]), ("full", "returned"))
        (self.home / "pilot.json").unlink()  # nothing makes it again from the runs
        self.job()
        self.assertEqual(len(self.book()["streak"]), 1)
        self.assertNotIn("Word", (self.home / "pilot.json").read_text())

    def test_unusable_record_means_a_grade(self):
        self.graduate()
        with pilot._record("other project") as row:
            row["key"] = "unrelated"
        save = runs.save_private

        def full(path, data):
            if path.name == "pilot.json":
                raise OSError("disk full")
            save(path, data)

        self.graded()
        with mock.patch.object(runs, "save_private", full):
            self.assertEqual(self.job(), 0)
        self.assertEqual((self.event()["pilot"]["mode"], self.event()["pilot"]["why"]), ("full", pilot.BROKEN))
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(len(self.book()["streak"]), 30)
        self.graded(self.score(handoff_appropriate=True), codex=["ok"])
        with mock.patch.object(runs, "save_private", full), mock.patch.object(pilot, "verify", return_value=("failed", "it is wrong")):
            self.job()
        self.assertEqual(self.card()[0]["pilot"]["evidence"], 0)
        self.graded()
        self.job()
        self.assertEqual(self.event()["pilot"]["mode"], "full")
        self.assertEqual(len(self.book()["streak"]), 1)
        self.assertEqual(pilot._read()["other project"], {"key": "unrelated"})


class Record(PilotTest):
    """The saved record by itself, with several jobs at once."""
    def setUp(self):
        super().setUp()
        self.cfg = config.load(self.project)
        self.patch(mock.patch.object(pilot, "outside", return_value=None))
        self.check = self.patch(mock.patch.object(pilot, "verify", return_value=("passed", "")))
        self.made = 0

    def attempt(self):
        self.made += 1
        with mock.patch.object(runs, "this_id", return_value=f"run-{self.made}"):
            run = runs.Run.create(self.project, "swap", "bulk", "")
        event = trial.begin(self.cfg, "worker", "bulk", run.id, attempt=1)
        att = dict(tool="ollama", model=LOCAL_MODEL, model_id=LOCAL_MODEL, outcome="done", trial=event, trial_targets=[PATH])
        run.state.update(exact_replacement={"files": {PATH: {}}}, attempts=[att])
        run.write_state()
        trial.outcome(event, "done")
        return run, att

    def decide(self, run, att):
        return pilot.decide(run, self.cfg, att, "")

    def settle(self, run, att, total=9, usable=True):
        event = att["trial"]
        event["reviewer"]["status"] = "ok"
        event["judgment"] = dict(GOOD, correctness=GOOD["correctness"] + total - 9, total=total,
                                 usable_as_is=usable, problem="none" if usable else "correctness")
        pilot.settle(run, att, "" if usable and total >= 8 else "not good enough")

    def passes(self, n):
        for _ in range(n):
            run, att = self.attempt()
            self.assertFalse(self.decide(run, att))
            self.settle(run, att)
            run.state["status"] = "done"
            run.write_state()

    def test_two_jobs_graduating_at_once_lose_and_repeat_nothing(self):
        self.passes(29)
        pair = [self.attempt(), self.attempt()]
        self.assertEqual([self.decide(*one) for one in pair], [False, False])
        threads = [threading.Thread(target=self.settle, args=one) for one in pair * 2]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        row = self.book()
        self.assertEqual((len(row["streak"]), len({e for e, _ in row["streak"]}), row["open"]), (31, 31, {}))
        self.assertTrue(self.decide(*self.attempt()))

    def test_replaying_a_settled_attempt_cannot_complete_the_streak(self):
        self.passes(28)
        run, att = self.attempt()
        for _ in range(2):
            self.assertFalse(self.decide(run, att))
            self.settle(run, att)
        self.assertEqual(len(self.book()["streak"]), 29)
        self.assertFalse(self.decide(*self.attempt()))

    def test_pending_or_corrupt_sample_is_never_counted_as_passed(self):
        self.passes(30)
        self.selected.return_value = True
        run, att = self.attempt()
        self.assertFalse(self.decide(run, att))
        event = att["trial"]
        self.assertEqual(event["pilot"]["mode"], "sampled")
        self.assertIsNone(pilot.kind(event))
        event["reviewer"]["status"] = "ok"
        event["judgment"] = dict(GOOD, total=10)  # the actual components add up to nine
        pilot.settle(run, att, "")
        self.assertIsNone(pilot.kind(event))
        self.assertEqual(self.book()["suspended"], pilot.UNGRADED)

    def test_changed_grading_model_cannot_complete_a_streak(self):
        self.passes(29)
        run, att = self.attempt()
        self.assertFalse(self.decide(run, att))
        att["trial"]["reviewer"]["model"] = "new-judge"
        self.settle(run, att)
        self.assertEqual(self.book()["streak"], [[att["trial"]["event_id"], run.id]])
        self.assertFalse(self.decide(*self.attempt()))

    def test_high_grade_with_an_unresolved_problem_revokes(self):
        self.passes(30)
        self.selected.return_value = True
        run, att = self.attempt()
        self.assertFalse(self.decide(run, att))
        event = att["trial"]
        event["reviewer"]["status"] = "ok"
        event["judgment"] = trial.score(dict(GOOD, problem="correctness"))
        pilot.settle(run, att, "")
        self.assertEqual(self.book()["returned"], pilot.REGRESSED)
        self.assertEqual(self.book()["streak"], [])

    def test_expiry_during_verification_requires_a_grade(self):
        self.passes(30)

        def expire(*args):
            self.clock.return_value = START + timedelta(days=30)
            return "passed", ""

        self.check.side_effect = expire
        run, att = self.attempt()
        self.assertFalse(self.decide(run, att))
        self.assertEqual(att["trial"]["reviewer"]["status"], "pending")

    def test_open_sample_holds_others_back_and_a_late_pass_is_no_evidence(self):
        self.passes(30)
        self.selected.return_value = True
        sample, late = self.attempt(), self.attempt()
        self.decide(*sample)
        self.selected.return_value = False
        self.assertFalse(self.decide(*late))  # its verdict could still be a regression
        self.assertEqual(late[1]["trial"]["pilot"]["state"], "sampling")
        self.settle(*sample, total=7.5)
        self.settle(*late)
        row = self.book()
        self.assertEqual((row["streak"], row["returned"]), ([], pilot.REGRESSED))
        self.passes(29)
        self.assertEqual(pilot.state(self.book()), "returned")
        self.passes(1)
        self.assertEqual((pilot.state(self.book()), self.book()["returned"]), ("sampling", None))
        self.assertTrue(self.decide(*self.attempt()))

    def test_job_cut_off_while_graded_is_judged_by_what_it_saved(self):
        for saved, state in ((dict(total=5, usable_as_is=False), "returned"), (None, "suspended")):
            self.passes(30)
            self.selected.return_value = True
            run, att = self.attempt()
            self.decide(run, att)
            self.selected.return_value = False
            att["trial"]["judgment"] = saved
            run.state["status"] = "interrupted"
            run.write_state()
            self.assertFalse(self.decide(*self.attempt()))
            self.assertEqual(pilot.state(self.book()), state)
            (self.home / "pilot.json").unlink()

    def test_uncertain_and_failed_checks_act_before_any_grade(self):
        for outcome, state, left in (("uncertain", "suspended", 30), ("failed", "returned", 0)):
            self.check.return_value = ("passed", "")
            self.passes(30)
            self.check.return_value = (outcome, "something")
            self.assertFalse(self.decide(*self.attempt()))
            self.assertEqual((pilot.state(self.book()), len(self.book()["streak"])), (state, left))
            (self.home / "pilot.json").unlink()


class Selection(unittest.TestCase):
    def test_one_in_five_and_always_the_same_ones(self):
        ids = [f"event-{n}" for n in range(5000)]
        chosen = [pilot.selected(i) for i in ids]
        self.assertEqual(chosen, [pilot.selected(i) for i in ids])
        self.assertTrue(900 < sum(chosen) < 1100, sum(chosen))
        script = "import sys; sys.path.insert(0, '.'); from baton import pilot; print([pilot.selected(f'event-{n}') for n in range(50)])"
        import sys
        from helpers import ROOT
        said = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        self.assertEqual(said.strip(), str(chosen[:50]))
        with mock.patch.object(pilot, "VERSION", pilot.VERSION + 1):
            self.assertNotEqual(chosen, [pilot.selected(i) for i in ids])


class Page(PilotTest):
    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_panel_shows_the_four_counts_on_desktop_and_phone(self):
        self.graduate()
        self.job()
        page_app = app.App(self.project)
        self.addCleanup(page_app.chats.close)
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = ("window.state = " + json.dumps(page_app.state({})) + ";"
                  "window.fetch = async () => ({ok: true, json: async () => structuredClone(window.state)});")
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        page.js("document.getElementById('usage').click()")
        page.wait("!!document.querySelector('#usage-more.open [aria-label=\"Sampled grading pilot\"]')")
        body = page.js("document.querySelector('.trial-panel').innerText")
        for part in ("Codex grades one in 5 eligible replacements", "Mechanically verified", "Sampled and passed", "Full grading",
                     "Returned to full grading", "1 left ungraded on purpose", "neither a pass nor a missing grade"):
            self.assertIn(part, body)
        self.assertNotIn("1 not graded", body)
        for width in (1500, 390):
            page.do("Emulation.setDeviceMetricsOverride", width=width, height=800, deviceScaleFactor=1, mobile=False)
            page.wait("""(() => {
              const box = document.getElementById('usage-more'), b = box.getBoundingClientRect();
              return b.left >= 0 && b.right <= innerWidth && box.scrollWidth <= box.clientWidth;
            })()""")


if __name__ == "__main__":
    unittest.main()
