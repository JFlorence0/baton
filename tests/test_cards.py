"""What a job's card in `baton app` says: the worker's title, summary and tasks, and the files, lines and tests baton counted itself."""
import json
import os
import subprocess
import unittest

from helpers import LOCAL_MODEL
from unittest import mock

import app_helpers

from baton import progress

LIST = "TITLE: Let the chat read git\n- [{}] Show the branch\n- [{}] Hide secret files\n- [{}] Update the README\n"
DONE = LIST.format("x", "x", "x")
PASS = ["run", "python3 -m unittest tests/test_git.py", 0, "Ran 3 tests in 0.1s\n\nOK"]
FAIL = ["run", "python3 -m unittest tests/test_git.py", 1,
        "FAIL: test_renamed (test_git.Git.test_renamed)\nERROR: test_diff (test_git.Git.test_diff)\nRan 3 tests in 0.1s\n\nFAILED (failures=1, errors=1)"]
ENDS = "I did it, at length.\nSUMMARY: The chat can now look at git itself.\nCHECKS: pass"


class CardTest(app_helpers.AppTest):
    """In a project that is really in git, with old.txt (3 lines), gone.txt and .gitignore committed."""

    def setUp(self):
        super().setUp()
        (self.project / ".git").rmdir()
        self.put("old.txt", "one\ntwo\nthree\n")
        self.put("gone.txt", "a\nb\n")
        self.put(".gitignore", "ignored/\n")
        self.git("init", "-q")
        self.commit()

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd or self.project, check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "start")

    def put(self, name, text):
        (self.project / name).parent.mkdir(parents=True, exist_ok=True)
        (self.project / name).write_text(text)

    def worker(self, *script, tool="claude", answer=ENDS, **more):
        self.scenario(**{tool: [dict({"do": "ok", "script": list(script), "answer": answer}, **more)]})

    def card(self, run_id=None):
        """The card as the page gets it, for the latest run."""
        run_id = run_id or self.runs()[-1].name
        if not self.app:
            self.open_app()
        return self.get("job?id=" + run_id)["card"]

    def ran(self, *script, **more):
        self.worker(*script, **more)
        self.code, self.said = self.baton("run", "feature: let the chat read git")
        return self.card()

    def files(self, card):
        return {f["path"]: (f["how"], f["added"], f["removed"]) if "added" in f else (f["how"], f["why"]) for f in card["files"]}


class Statuses(CardTest):
    def test_done(self):
        c = self.ran(["tasks", DONE], ["edit", "old.txt", "one\n2\nthree\nfour\n"], PASS)
        self.assertEqual((c["state"], c["title"], c["summary"], c["model"]), ("done", "Let the chat read git", "The chat can now look at git itself.", "sonnet medium"))
        self.assertEqual([(t["text"], t["is"], t["note"]) for t in c["tasks"]], [("Show the branch", "done", ""), ("Hide secret files", "done", ""), ("Update the README", "done", "")])
        self.assertEqual((c["totals"], c["tests"]["state"], c["for_you"], c["can"]), ({"files": 1, "unknown": 0, "shared": 0, "added": 2, "removed": 1}, "passed", [], []))
        self.assertIn("-two\n+2", self.get("job/changes?id=" + c["id"])["diffs"]["old.txt"])

    def test_not_finished_lists_the_failed_task_first_with_its_reason(self):
        tasks = "TITLE: Let the chat read git\n- [x] Show the branch\n- [!] Hide secret files -- Renamed files still show\n- [ ] Update the README\n"
        c = self.ran(["tasks", tasks], ["edit", "old.txt", "one\n"], FAIL, answer="Not there.\nSUMMARY: It reads git, but secrets still show.\nRESULT: not finished: renamed secrets show\nCHECKS: fail")
        self.assertEqual((c["state"], c["summary"]), ("unfinished", "It reads git, but secrets still show."))
        self.assertEqual([(t["is"], t["note"]) for t in c["tasks"]], [("failed", "Renamed files still show"), ("open", "Not started"), ("done", "")])
        self.assertEqual((c["tests"]["count"], c["tests"]["names"]), (2, ["test_git.test_renamed", "test_git.test_diff"]))
        self.assertEqual((c["model"], c["can"], c["stronger"]), ("opus medium", ["retry", "handover", "dismiss"], None))  # baton gave it to the stronger model already

    def test_a_worker_that_ticks_everything_while_a_test_fails_did_not_finish(self):
        c = self.ran(["tasks", DONE], ["edit", "old.txt", "one\n"], FAIL)
        self.assertEqual((self.code, c["state"], c["tests"]["count"]), (1, "unfinished", 2))
        self.assertIn("2 tests still failed", c["summary"])
        self.assertNotIn("can now look at git", c["summary"])
        self.assertIn("retry", c["can"])

    def test_ticking_everything_but_saying_not_finished_is_not_finished(self):
        c = self.ran(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS, answer="RESULT: not finished: the hard half is left")
        self.assertEqual((c["state"], c["summary"]), ("unfinished", "the hard half is left"))

    def test_waiting(self):
        c = self.ran(["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"], answer="SUMMARY: x\nNEEDS_DECISION: Which colour?\n- A: blue\n- B: green")
        self.assertEqual((c["state"], c["summary"], c["can"][0]), ("waiting", "", "answer"))
        self.assertIn("Which colour?", c["question"])
        self.assertEqual([t["note"] for t in c["tasks"]], ["Not finished", "Not started", ""])

    def test_working_then_stopped(self):
        self.worker(["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"], ["until", "never"])
        run_id = self.start_outside()
        self.open_app()
        c = app_helpers.wait_for(lambda: (lambda c: c["totals"].get("removed") and c["tasks"] and c)(self.card(run_id)), what="the first count")
        self.assertEqual((c["state"], c["can"][0], [t["is"] for t in c["tasks"]], self.files(c)), ("working", "stop", ["done", "now", "open"], {"old.txt": ("changed", 0, 2)}))
        self.post("job/stop", job=run_id)
        self.ended(run_id)
        c = self.card(run_id)
        self.assertEqual((c["state"], c["can"]), ("stopped", ["retry", "stronger", "handover"]))
        self.assertTrue(c["reason"])
        self.assertNotIn("baton continue", c["reason"])

    def test_for_you_lists_every_item(self):
        c = self.ran(["edit", "old.txt", "one\n"], answer="SUMMARY: Done.\nRUN_YOURSELF: restart baton app\nRUN_YOURSELF: npm run photos\nNOT_RUN: `pytest tests/test_db.py`\nCHECKS: pass")
        self.assertEqual(len(c["for_you"]), 3)
        self.assertIn("pytest tests/test_db.py", c["for_you"][2])


class WhatIsKnown(CardTest):
    def test_no_list_and_no_summary_are_left_out(self):
        c = self.ran(["edit", "old.txt", "one\n"], PASS, answer="Done.\nCHECKS: pass")
        self.assertEqual((c["state"], c["title"], c["summary"], c["tasks"]), ("done", "", "", []))
        self.assertEqual(c["task"], "let the chat read git")

    def test_an_older_job_shows_only_its_files_names_and_tests(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS)
        self.baton("run", "feature: let the chat read git")
        folder = self.runs()[-1]
        state = json.loads((folder / "state.json").read_text())
        state.pop("tasks")
        for a in state["attempts"]:
            a.pop("summary", None), a.pop("now", None)
            for t in a["tests"]:
                t.pop("found", None)
        (folder / "state.json").write_text(json.dumps(state))
        for name in ("changes.json", "changes.diff.json", "start/base.json"):
            (folder / name).unlink()
        c = self.card()
        self.assertEqual((c["state"], c["tasks"], c["files"], c["totals"], c["changes"], c["tests"]["state"]), ("done", [], [{"path": "old.txt"}], {"files": 1}, False, "passed"))

    def test_an_older_job_that_ended_as_done_with_a_failing_test_says_not_finished_everywhere(self):
        self.ran(["edit", "old.txt", "one\n"], FAIL)
        folder = self.runs()[-1]
        state = json.loads((folder / "state.json").read_text())
        state["status"] = "done"
        (folder / "state.json").write_text(json.dumps(state))
        self.assertEqual((self.card()["state"], self.card()["can"]), ("unfinished", []))
        self.assertEqual(self.get("done?n=40")["jobs"][0]["unproven"], "unfinished")

    def test_outside_the_app_the_report_and_show_still_work(self):
        self.ran(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS)
        self.assertIn("I did it, at length.", self.said)
        code, shown = self.baton("show", self.runs()[-1].name)
        self.assertEqual(code, 0)
        self.assertIn("test_git.py", shown)


def attempt(tool, model, start, end, outcome="done", **more):
    row = dict(plan=tool, tool=tool, model=model, effort="medium", outcome=outcome, files=[], tests=[],
               timing=dict(version=1, started=start, ended=end))
    return dict(row, **more)


def record(*attempts, status="done", waits=(), **more):
    timing = dict(version=1, submitted=100, selected=102, terminal=200, outcome=status, waits=list(waits))
    return dict(id="run", project="/p", route="feature", reason="passed with --route", status=status, created=102,
                timing=timing, attempts=list(attempts), **more)


def told(journey):
    return [" ".join([s["title"], *s["facts"]]) for s in journey["steps"]]


class Journey(unittest.TestCase):
    """The card's "How this job ran", from saved records alone."""

    def test_a_named_route_has_no_sorter_and_reports_only_what_was_observed(self):
        state = record(attempt("claude", "sonnet", 103, 150, files=["a.py"],
                               tests=[dict(command="pytest", failed=False)]))
        found = progress.journey(state, "done", [])
        said = told(found)
        self.assertEqual([s["title"] for s in found["steps"]],
                         ["Route “feature” selected", "Worker: Claude (sonnet) · medium effort", "The job finished"])
        self.assertIn("You selected this route with --route.", said[0])
        self.assertIn("Edited 1 file. Checks: 1 passed.", said[1])
        self.assertEqual((found["steps"][1]["seconds"], found["seconds"], found["since"]), (47, 100, None))

    def test_the_sorter_the_queue_and_a_takeover_are_told_in_order(self):
        calls = [dict(run="run", project="/p", what="route", tool="codex", model="small", outcome="ok",
                      timing=dict(started=100, ended=101))]
        state = record(attempt("ollama", LOCAL_MODEL, 144, 150, "checks_failed"),
                       attempt("codex", "gpt", 151, 190))
        state["timing"]["local"] = dict(queued=102, started=144, ended=150)
        said = told(progress.journey(state, "done", calls))
        self.assertTrue(said[0].startswith("Sorted by Codex (small)"))
        self.assertEqual(said[2], "Qwen waited 42 seconds In the local queue.")
        self.assertIn("The checks failed.", said[3])
        self.assertIn("Codex (gpt) · medium effort took over", said[4])
        self.assertIn("failed the checks", said[4])

    def test_a_queue_expiry_invents_no_qwen_attempt(self):
        state = record(attempt("codex", "gpt", 163, 190, dispatch_reason="The local time limit was reached while waiting for Qwen"))
        state["timing"]["local"] = dict(queued=102, ended=162, bypass=True, reason="queue_expired")
        said = told(progress.journey(state, "done", []))
        self.assertEqual(said[1], "Qwen waited 1 minute The local time limit was reached before Qwen could start.")
        self.assertTrue(said[2].startswith("Worker: Codex (gpt)"))
        self.assertIn("while waiting for Qwen", said[2])

    def test_a_combined_review_and_grade_is_one_step_and_a_correction_is_named(self):
        event = dict(event_id="e", outcome="done", judgment=dict(total=9), reviewer=dict(status="ok", model="gpt", review_ref="r"))
        review = dict(state="done", model="gpt", trial_event_id="e", findings=[], timing=dict(started=151, ended=160))
        state = record(attempt("ollama", "qwen", 103, 150, trial=event), attempt("claude", "sonnet", 161, 170, fixes=True),
                       reviews=[review])
        found = progress.journey(state, "done", [])
        titles = [s["title"] for s in found["steps"]]
        self.assertEqual(titles[2:4], ["Review and grade by gpt, in one call", "Correction by Claude (sonnet) · medium effort"])
        self.assertIn("9.0/10", told(found)[2])
        self.assertFalse([t for t in titles if t.startswith("Graded")])

    def test_a_separate_grade_skips_and_shadow_are_labelled(self):
        event = dict(event_id="e", outcome="done", judgment=dict(total=9),
                     reviewer=dict(status="ok", model="gpt", timing=dict(started=151, ended=155)))
        state = record(attempt("ollama", "qwen", 103, 150, trial=event), out=["codex"],
                       initial_skips=[dict(tool="grok", model="grok")],
                       trial_shadow=dict(model="qwen", outcome="invalid", timing=dict(started=102, ended=104)))
        said = " | ".join(told(progress.journey(state, "done", [])))
        for words in ("Graded by gpt", "Not used: Grok (grok)", "Shadow routing (advisory only) No suggestion was recorded."):
            self.assertIn(words, said)
        self.assertNotIn("Codex was unavailable", said)  # the limit list doesn't show that a provider was never called
        state["trial_shadow"]["recommendation"] = dict(route="feature")
        self.assertIn("qwen suggested a route", " ".join(told(progress.journey(state, "done", []))))

    def test_an_attempt_that_never_launched_is_not_shown_as_work(self):
        state = record(attempt("ollama", "qwen", None, None, "error", launched=False, detail="the local worker could not start",
                               started="2026-01-01T10:00:00", ended="2026-01-01T10:00:09"))
        del state["attempts"][0]["timing"]
        steps = {s["title"]: s["seconds"] for s in progress.journey(state, "done", [])["steps"]}
        self.assertIsNone(steps["Qwen via Ollama (qwen) · medium effort did not start"])
        self.assertFalse([t for t in steps if t.startswith("Worker")])

    def test_a_later_trial_exclusion_stays_with_its_attempt(self):
        state = record(attempt("claude", "sonnet", 103, 120), attempt("codex", "gpt", 130, 150),
                       trial_exclusions=[dict(attempt=2, reason="unlisted", at="1970-01-01T00:02:05Z")])
        with mock.patch.dict(progress.trial.EXCLUSION_REASONS, unlisted="of the test"):
            titles = [s["title"] for s in progress.journey(state, "done", [])["steps"]]
        self.assertEqual(titles.index("Qwen trial skipped"), 2, titles)

    def test_routing_and_exact_verification_show_their_measured_time(self):
        state = record(attempt("claude", "sonnet", 110, 150, verification=dict(kind="exact_replacement", outcome="passed",
                                                                             started=140, ended=147)))
        state["timing"].update(routing_started=100, routing_ended=102)
        found = progress.journey(state, "done", [])
        self.assertEqual(found["steps"][0]["seconds"], 2)
        self.assertIn("Verification took 7 seconds.", told(found)[1])

    def test_work_and_waiting_are_live_from_their_own_start(self):
        state = record(attempt("claude", "sonnet", 103, None, None), status="running")
        state["timing"] = dict(version=1, submitted=100)
        del state["attempts"][0]["timing"]["ended"]
        found = progress.journey(state, "running", [])
        self.assertEqual((found["since"], found["seconds"], found["steps"][-1]["since"]), (100, None, 103))
        asked = record(status="needs_decision", waits=[dict(reason="decision", started=150, human=True)])
        self.assertEqual(progress.journey(asked, "needs_decision", [])["steps"][-1]["since"], 150)

    def test_older_and_cleared_records(self):
        old = dict(id="old", status="done", attempts=[dict(tool="claude", model="sonnet"), dict(tool="codex", model="gpt",
                                                          started="2026-01-01T10:00:00", ended="later")])
        found = progress.journey(old, "done", [])
        self.assertEqual([s["seconds"] for s in found["steps"]], [None] * 3)
        self.assertIsNone(found["seconds"])
        self.assertIsNone(progress.journey(dict(old, cleared=True), "done", []))


class DoneCheckATest(CardTest):
    """A failing test that only the worker says was failing before: not the job's fault, as far as anyone knows, but yours to check."""
    BOTH = "ALREADY_FAILING: tests/test_git.py"

    def ends(self, claim, tasks=DONE, *first, fails=FAIL):
        return self.ran(["tasks", tasks], *first, ["edit", "old.txt", "one\n"], fails, answer=ENDS + "\n" + claim)

    def test_it_is_done_and_names_the_tests(self):
        c = self.ends("ALREADY_FAILING: tests/test_git.py (both need the network)")
        self.assertEqual((self.code, c["status"], c["state"], c["can"], c["summary"]), (0, "done", "check", [], "The chat can now look at git itself."))
        self.assertEqual(c["tests"]["claimed"], [{"name": "test_git.test_renamed", "note": "tests/test_git.py (both need the network)"}, {"name": "test_git.test_diff", "note": "tests/test_git.py (both need the network)"}])
        self.assertIn("check a test: test_git.test_renamed, test_git.test_diff (the worker reports it was failing before; baton didn't see that)", self.said)
        self.assertEqual(self.get("done?n=40")["jobs"][0]["unproven"], "check")

    def test_the_finished_sound(self):
        self.worker(["tasks", DONE], ["edit", "old.txt", "one\n"], ["until", "go"], FAIL, answer=ENDS + "\n" + self.BOTH)
        run_id = self.start_outside()
        self.open_app()
        (self.fake / "go").write_text("")
        self.ended(run_id)
        self.assertIn("Glass", app_helpers.wait_for(lambda: self.played.exists() and self.played.read_text(), what="the sound"))
        self.assertNotIn("Funk", self.played.read_text())

    def test_what_still_means_not_finished(self):
        one = "ALREADY_FAILING: tests/test_git.py (test_git.test_renamed)"
        for why, claim, tasks, first in (
                ("no claim", "ALREADY_FAILING: none", DONE, []),
                ("another file", "ALREADY_FAILING: tests/test_other.py", DONE, []),
                ("only one of the two", one, DONE, []),
                ("a task left", self.BOTH, LIST.format("x", "x", " "), []),
                ("a failed task", self.BOTH, LIST.format("x", "x", "!"), []),
                ("baton saw it pass first", self.BOTH, DONE, [PASS]),
                ("baton saw all of them pass first", self.BOTH, DONE, [["run", "python3 -m unittest discover -s tests", 0, PASS[3]]]),
                ("baton saw its folder pass first", self.BOTH, DONE, [["run", "python3 -m pytest tests/", 0, "30 passed in 2.1s"]])):
            with self.subTest(why):
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                c = self.ends(claim, tasks, *first)
                self.assertEqual((self.code, c["status"], c["state"]), (1, "not_finished", "unfinished"))

    def test_when_the_failure_has_no_name(self):
        """Runners often say only which file, and workers cut their output, so sometimes baton can't know."""
        def cargo(files, said):
            return ["run", "cargo test " + " ".join("--test " + f for f in files), 101, said]
        lost = "test result: FAILED. 7 passed; 1 failed; 0 ignored"
        for said, state in ((lost + "\nerror: 1 target failed:\n    `--test ics_import`", "check"), (lost, "unfinished"),
                            (lost + "\nerror: 2 targets failed:\n    `--test ics_import`\n    `--test sync`", "unfinished")):
            with self.subTest(said):
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                self.assertEqual(self.ends("ALREADY_FAILING: backend/tests/ics_import.rs", DONE, fails=cargo(["ics_import", "sync"], said))["state"], state)

    def test_a_package_is_not_a_file(self):
        c = self.ends("ALREADY_FAILING: something in sokal-core", DONE, fails=["run", "cargo test -p sokal-core", 101, "test result: FAILED. 7 passed; 1 failed; 0 ignored"])
        self.assertEqual(c["state"], "unfinished")

    def test_a_run_that_showed_nothing_is_no_proof_that_it_passed(self):
        self.assertEqual(self.ends(self.BOTH, DONE, ["run", PASS[1], 0, "running in the background"])["state"], "check")


class Counts(CardTest):
    def test_new_deleted_binary_and_ignored_files(self):
        c = self.ran(["edit", "sub/new.txt", "1\n2\n"], ["remove", "gone.txt"], ["bytes", "pic.bin", "00ff00"], ["edit", "ignored/x.txt", "x\n"], ["edit", ".env", "KEY=1\n"], ["edit", "same.txt", "x\n"], ["remove", "same.txt"])
        self.assertEqual(self.files(c), {"sub/new.txt": ("new", 2, 0), "gone.txt": ("deleted", 0, 2), "pic.bin": ("new", "binary"), "ignored/x.txt": ("changed", "git ignores it"),
                                         ".env": ("changed", "a hidden file, so it isn't looked at")})
        self.assertEqual((c["totals"]["unknown"], c["totals"]["added"], c["totals"]["removed"]), (3, 2, 2))
        self.assertNotIn("KEY", (self.runs()[-1] / "changes.diff.json").read_text())

    def test_a_file_moved_by_a_command(self):
        c = self.ran(["move", "gone.txt", "sub/there.txt"])
        self.assertEqual(self.files(c), {"gone.txt": ("deleted", 0, 2), "sub/there.txt": ("new", 2, 0)})

    def test_what_was_changed_before_is_not_the_jobs(self):
        self.put("old.txt", "one\ntwo\nthree\nmine\n")
        self.put("mine.txt", "mine\n")
        self.put("untouched.txt", "mine\n")
        c = self.ran(["edit", "old.txt", "one\ntwo\nthree\nmine\nits\n"], ["edit", "mine.txt", "mine\nits\n"])
        self.assertEqual(self.files(c), {"old.txt": ("changed", 1, 0), "mine.txt": ("changed", 1, 0)})

    def test_a_secret_with_changes_is_never_copied(self):
        self.put(".env", "KEY=very-secret\n")
        self.git("add", "-f", ".env")
        self.ran(["edit", ".env", "KEY=other\n"])
        kept = b"".join(p.read_bytes() for p in (self.runs()[-1] / "start").rglob("*") if p.is_file())
        self.assertNotIn(b"very-secret", kept)

    def test_commits_made_by_the_job_still_count(self):
        self.worker(["edit", "old.txt", "one\n"], ["until", "go"])
        run_id = self.start_outside()
        app_helpers.wait_for(lambda: (self.project / "old.txt").read_text() == "one\n")
        self.commit()
        (self.fake / "go").write_text("")
        self.ended(run_id)
        self.assertEqual(self.files(self.card(run_id)), {"old.txt": ("changed", 0, 2)})

    def test_too_big_and_no_git(self):
        c = self.ran(["edit", "big.txt", "x" * 2_100_000])
        self.assertEqual(self.files(c), {"big.txt": ("changed", "too big")})
        subprocess.run(["mv", str(self.project / ".git"), str(self.tmp / "git-away")], check=True)
        c = self.ran(["edit", "old.txt", "one\n"])
        self.assertEqual((self.files(c), "added" in c["totals"]), ({"old.txt": ("changed", "the project isn't in git")}, False))

    def test_two_jobs_on_one_file_are_marked_as_shared(self):
        self.scenario(claude=[{"do": "ok", "script": [["edit", "old.txt", "one\n"], ["edit", "a.txt", "a\n"], ["until", "go"]], "answer": ENDS},
                              {"do": "ok", "script": [["edit", "old.txt", "two\n"], ["edit", "b.txt", "b\n"]], "answer": ENDS}])
        first = self.start_outside("feature: one")
        app_helpers.wait_for(lambda: (self.project / "a.txt").exists())
        self.baton("run", "feature: two")
        (self.fake / "go").write_text("")
        self.ended(first)
        shared = {r.name: [f["path"] for f in self.card(r.name)["files"] if f.get("shared")] for r in self.runs()}
        self.assertEqual(shared[first], ["old.txt"])


class TheListLives(CardTest):
    def test_through_a_handoff_to_another_tool(self):
        half = LIST.format("x", " ", " ")
        self.scenario(claude=[{"do": "limit_midway", "script": [["tasks", half], ["edit", "old.txt", "one\n"]]}],
                      codex=[{"do": "ok", "script": [["tasks", "{tasks}"], ["edit", "b.txt", "b\n"], PASS], "answer": "Done.\nCHECKS: pass"}])
        self.baton("run", "feature: let the chat read git")
        c = self.card()
        self.assertEqual((c["title"], [t["is"] for t in c["tasks"]], sorted(self.files(c))), ("Let the chat read git", ["open", "open", "done"], ["b.txt", "old.txt"]))
        self.assertIn("It's there already", self.calls("codex")[-1]["prompt"])

    def test_when_a_worker_throws_it_away(self):
        self.scenario(claude=[{"do": "needs_decision", "script": [["tasks", LIST.format("x", " ", " ")], ["edit", "old.txt", "one\n"]], "answer": "NEEDS_DECISION: Blue?"},
                              {"do": "ok", "script": [["tasks", "nonsense"], ["edit", "old.txt", "one\n2\n"], PASS], "answer": ENDS}])
        self.baton("run", "feature: let the chat read git")
        self.baton("continue", "--", self.runs()[-1].name, "Blue")
        c = self.card()
        self.assertEqual((c["state"], c["title"], len(c["tasks"])), ("done", "Let the chat read git", 3))

    def test_with_grok_which_writes_it_in_a_folder_of_its_own(self):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg["routes"]["feature"]["first"] = "grok-4.7 medium"
        (self.project / ".baton.json").write_text(json.dumps(cfg))
        c = self.ran(["tasks", DONE], ["edit", "old.txt", "one\n"], PASS, tool="grok")
        self.assertEqual((c["title"], len(c["tasks"]), c["model"].split()[0]), ("Let the chat read git", 3, "grok-4.7"))


FOUND = {"do": "finds", "findings": [{"file": "old.txt", "line": n, "kind": "bug", "problem": f"<b>problem</b> {n}", "fails": f"failure {n}"} for n in (1, 2)]}
FIXED = {"do": "ok", "script": [["edit", "old.txt", "one\nfixed\n"], PASS], "answer": "REVIEW 1: rejected -- it can't happen\nSUMMARY: It works.\nCHECKS: pass"}
CHECK = "old.txt:2: <b>problem</b> 2. How it fails: failure 2"
REJECTED = "old.txt:1: <b>problem</b> 1. How it fails: failure 1 Rejected: it can't happen"


class Reviewed(CardTest):
    def reviewed(self):
        self.set_config(review={"on": True})
        first = {"do": "ok", "script": [["edit", "old.txt", "one\n"], ["edit", "ignored/x.txt", "x\n"], PASS], "answer": ENDS}
        self.scenario(claude=[first, FIXED], review=[FOUND])
        self.code, self.said = self.baton("run", "feature: let the chat read git")
        return self.card()

    def test_the_card_the_full_report_the_copy_and_the_timeline(self):
        c = self.reviewed()
        line = c["review"]["line"]
        self.assertRegex(line, r"^Reviewed by \S+: 2 found, 1 rejected, 1 open, 1 file not seen$")
        self.assertEqual([(f["file"], f["line"], f["fails"]) for f in c["review"]["open"]], [("old.txt", 2, "failure 2")])
        shown = self.get("job?id=" + c["id"])
        full = shown["full"]["review"]
        self.assertEqual((full["unseen"], full["rejected"], full["fixes"]),
                         (["ignored/x.txt: git ignores it"], [REJECTED], "The fixes weren't reviewed again: old.txt"))
        copy = self.get("copy?job=" + c["id"])["text"]
        for words in (line, "## Check this\n\n- " + CHECK, "- ignored/x.txt: git ignores it", "- " + REJECTED, full["fixes"]):
            self.assertIn(words, copy)
        events = [e["text"] for e in shown["events"]]
        self.assertIn(line, events)
        self.assertEqual(events[events.index(line) + 1], "Check this: " + CHECK)

    def test_a_job_without_a_review_has_no_line(self):
        c = self.ran(["edit", "old.txt", "one\n"], PASS)
        self.assertIsNone(c["review"])
        self.assertIsNone(self.get("job?id=" + c["id"])["full"]["review"])
        self.assertNotIn("Review", self.get("copy?job=" + c["id"])["text"])


class Stronger(CardTest):
    def test_hands_the_work_to_the_routes_stronger_model(self):
        self.scenario(claude=[{"do": "ok", "script": [["edit", "old.txt", "one\n"], FAIL], "answer": ENDS}, {"do": "ok", "script": [["edit", "old.txt", "two\n"], PASS], "answer": ENDS}])
        self.baton("run", "feature: let the chat read git")
        c = self.card()
        self.post("job/stronger", job=c["id"])
        self.ended(c["id"])
        after = self.card(c["id"])
        self.assertEqual((after["state"], after["model"], after["stronger"]), ("done", "opus medium", None))

    def test_a_route_without_one_only_names_the_next_model(self):
        self.scenario(codex=[{"do": "ok", "script": [["edit", "old.txt", "one\n"], FAIL], "answer": ENDS}])
        self.baton("run", "small: fix it")
        c = self.card()
        self.assertEqual((c["state"], c["stronger"], c["next"], "stronger" in c["can"]), ("unfinished", None, "sonnet low", False))
        self.post("job/stronger", want=400, job=c["id"])


if __name__ == "__main__":
    unittest.main()
