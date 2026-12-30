"""What a job's card in `baton app` says: the worker's title, summary and tasks, and the files, lines and tests baton counted itself."""
import json
import os
import subprocess
import unittest

import app_helpers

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
