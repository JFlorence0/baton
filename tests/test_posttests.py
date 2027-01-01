"""Offline, disposable runs only. No worker, server, or project history."""
import concurrent.futures
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton import checklist, cli, keeper, posttests, runs, watch
import test_shells

EXACT = 'python3 -m unittest discover -s tests -p "test_refusals.py"'
OK = "Ran 41 tests in 62.022s\n\nOK\n"
FILES = ["test_refusals.py", "test_areas.py", "test_app_page.py"]
PATTERN = "pytest|unittest|test"


def fixture(root):
    project = root / "project"
    (project / "tests").mkdir(parents=True)
    for file in FILES:
        (project / "tests" / file).write_text("import unittest\nclass Example(unittest.TestCase):\n" +
                                              "".join(f"    def test_ok_{i}(self): pass\n" for i in range(41)))
    with mock.patch.object(runs, "home", return_value=root / "home"):
        run = runs.Run.create(project, "Shortcuts", "feature", "example")
    run.state.update(status="done", check=FILES, attempts=[dict(files=[], tests=[], blocked=[], messages=[], started=run.state["started"],
                                                               not_run=[EXACT], outcome="done", tool="codex", model="m", effort="low")])
    run.write_state()
    return run


class Results(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = fixture(Path(tmp.name))
        self.project = Path(self.job.state["project"])

    def begin(self, command=EXACT):
        return posttests.Observation(self.job, command, PATTERN)

    def view(self):
        return posttests.view(self.job, posttests.testruns.result(self.job, PATTERN), PATTERN)

    def test_one_pass_then_failure_and_user_report(self):
        before = (self.job.dir / "state.json").read_bytes()
        run = self.begin()
        run.feed("never save this\r\nRan 41 tests in 62.")
        run.feed("022s\r\n\r\nOK\r\n")
        self.assertEqual(run.finish(0), "passed")
        tests, left, _, rows, failed = self.view()
        self.assertEqual((tests["names"], left, failed), (FILES[1:], [], []))
        self.assertEqual(rows[0]["result"], {"passed": 41})
        self.assertEqual(rows[0]["targets"], ["tests/test_refusals.py"])
        self.assertEqual((rows[0]["job"], rows[0]["command"], rows[0]["exit"]), (self.job.id, EXACT, 0))
        self.assertNotIn("never save", json.dumps(rows))
        self.begin().finish(1)
        self.assertEqual(self.view()[1], [EXACT])
        self.assertEqual(self.view()[-1], [EXACT])
        self.begin().finish(reported="passed")
        self.assertTrue(self.view()[0]["reported"])
        self.assertEqual(self.view()[0]["names"], FILES[1:])
        self.assertEqual((self.job.dir / "state.json").read_bytes(), before)

    def test_old_inspections_are_neither_suggested_nor_recordable(self):
        from baton import card, engine

        inspections = ['cat tests/test_pilot.py; rg "pytest|unittest" tests',
                       "/bin/zsh -lc 'grep test ./check'", "python3 -c 'import unittest'", "pytest --collect-only"]
        self.job.state["attempts"][0]["not_run"] += inspections
        self.job.write_state()
        self.job = runs.Run(self.job.dir)
        before = (self.job.dir / "state.json").read_bytes()
        shown = card.of(self.job, "done", {"test_command_pattern": PATTERN})
        self.assertEqual(shown["for_you_tests"], [EXACT])
        self.assertEqual(shown["tests"]["not_run"], 1)
        self.assertEqual(self.job.not_run(), [EXACT])
        report = engine.report(self.job)
        self.assertIn("NOT run here, run these yourself: " + EXACT + "\n", report)
        for line in inspections:
            self.assertNotIn(line, report)
            self.assertNotIn(line, [c["command"] for c in shown["test_choices"]])
            with self.assertRaises(ValueError):
                self.begin(line)
        attempt = self.begin()
        attempt.feed(OK)
        self.assertEqual(attempt.finish(0), "passed")
        self.assertEqual(self.view()[1], [])
        self.begin().finish(1)
        self.assertEqual(self.view()[1], [EXACT])
        self.assertEqual((self.job.dir / "state.json").read_bytes(), before)

    def test_concurrent_updates_and_checkout_changes(self):
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.begin().finish(reported="passed"), range(6)))
        self.assertEqual(len(self.view()[3]), 6)
        changed = self.begin()
        (self.project / "new").write_text("change")
        changed.feed(OK)
        changed.finish(0)
        tests, left, _, rows, _ = self.view()
        self.assertEqual((tests["names"], left), (FILES, [EXACT]))
        self.assertTrue(all(r["reason"] for r in rows))
        self.begin().finish(reported="passed")
        (self.project / "new").write_text("second")
        self.assertEqual(self.view()[1], [EXACT])

    def test_no_proof(self):
        for output, status in (("", 0), ("Ran 0 tests in 0s\nOK", 0), (OK, -2), (OK, 130), (OK, 1), (OK + "FAILED (errors=1)", 0)):
            run = self.begin()
            run.feed(output)
            run.finish(status)
            self.assertEqual(self.view()[1], [EXACT])
        for suffix in (" | tail", " || true", "; true", " && echo ok", " -k test_x", " -v"):
            with self.assertRaises(ValueError):
                self.begin(EXACT + suffix)
        cmd = EXACT + " || true"
        self.job.state["attempts"][0]["not_run"].append(cmd)
        run = self.begin(cmd)
        run.feed(OK)
        run.finish(0)
        self.assertEqual(self.view()[1], [EXACT, cmd])
        self.assertIn("reason", self.view()[3][-1])

    def test_git_dirty_untracked_and_job_continuation(self):
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        subprocess.run(["git", "add", "tests"], cwd=self.project, check=True)
        path = self.project / "tests" / FILES[0]
        path.write_text("one")
        self.begin().finish(reported="passed")
        self.assertEqual(self.view()[1], [])
        path.write_text("two")
        self.assertEqual(self.view()[1], [EXACT])
        self.begin().finish(reported="passed")
        (self.project / "new.py").touch()
        self.assertEqual(self.view()[1], [EXACT])
        self.begin().finish(reported="passed")
        self.job.state["writer_epoch"] = "continued"
        self.assertEqual(self.view()[3][-1]["reason"], "Job changed")
        self.assertEqual(self.view()[1], [EXACT])

    def test_same_basename_filters_and_prefixes(self):
        other = EXACT.replace("-s tests", "-s elsewhere")
        narrowed = EXACT + " -k test_ok_1"
        similar = EXACT.replace("refusals", "refusals_live")
        self.job.state["attempts"][0]["not_run"] += [other, narrowed, similar]
        self.begin(other).finish(reported="passed")
        self.assertEqual(self.view()[0]["names"], FILES)
        self.begin().finish(reported="passed")
        self.assertEqual(self.view()[1], [narrowed, similar])
        self.assertEqual(self.view()[0]["names"], FILES[1:])
        (self.project / FILES[0]).touch()
        self.begin().finish(reported="passed")
        self.assertIn(FILES[0], self.view()[0]["names"])

    def test_pytest_whole_file_covers_nodes_but_one_node_cannot_clear_the_file(self):
        file = "pytest tests/test_refusals.py"
        node = file + "::Example::test_ok_1"
        self.job.state["attempts"][0]["not_run"] = [file, node, EXACT]
        run = self.begin(node)
        run.feed("1 passed in 0.10s")
        run.finish(0)
        self.assertEqual(self.view()[1], [file, EXACT])
        self.assertEqual(self.view()[0]["names"], FILES)
        self.begin(node).finish(1)
        self.begin(file).finish(reported="passed")
        self.assertEqual(self.view()[1], [EXACT])
        self.assertEqual(self.view()[0]["names"], FILES[1:])

    def test_named_cases_in_an_old_job_without_suggestions(self):
        self.job.state.pop("check")
        attempt = self.job.state["attempts"][0]
        attempt.update(not_run=[], already_failing=FILES, tests=[
            dict(command=EXACT.replace(FILES[0], f), failed=True, before_edits=False,
                 output_tail=f"FAIL: test_case ({f[:-3]}.Example.test_case)\nFAILED (failures=1)") for f in FILES])
        run = self.begin()
        run.feed(OK)
        run.finish(0)
        self.assertEqual(self.view()[0]["names"], ["test_areas.test_case", "test_app_page.test_case"])

    def test_old_named_check_without_a_command(self):
        self.job.state["check"] = ["widget.spec.ts", "other.spec.ts"]
        self.job.state["attempts"][0]["not_run"] = []
        self.assertEqual(self.view()[2][0]["targets"], ["widget.spec.ts"])
        with self.assertRaises(ValueError):
            posttests.Observation(self.job, "", PATTERN, target="different.spec.ts")
        posttests.Observation(self.job, "", PATTERN, target="widget.spec.ts").finish(reported="passed")
        self.assertEqual(self.view()[0]["names"], ["other.spec.ts"])
        self.assertEqual(self.view()[3][0]["source"], "user")
        posttests.Observation(self.job, "", PATTERN, target="widget.spec.ts").finish(reported="failed")
        self.assertEqual(self.view()[-1], ["widget.spec.ts"])

    def test_cli_requires_confirmation_and_project(self):
        args = cli.parser().parse_args(["test", self.job.id, EXACT])
        cfg = {"test_command_pattern": PATTERN}
        with mock.patch.object(runs, "home", return_value=self.job.dir.parent.parent), mock.patch("sys.stdout", new=io.StringIO()):
            with mock.patch("builtins.input", return_value="no"):
                self.assertEqual(cli.cmd_test(args, self.project, cfg), 130)
            with mock.patch("builtins.input", return_value="yes"):
                self.assertEqual(cli.cmd_test(args, self.project.parent, cfg), 2)
                self.assertFalse(self.view()[3])
                self.assertEqual(cli.cmd_test(args, self.project, cfg), 0)
        self.assertEqual(self.view()[0]["names"], FILES[1:])

    def test_refresh_worker_claims_checklist_and_cached_job(self):
        job = self.job
        job.state.pop("check")
        attempt = job.state["attempts"][0]
        attempt.update(already_failing=FILES, tests=[
            dict(command=EXACT.replace(FILES[0], f).replace('"', ''), failed=True, before_edits=False, output_tail="FAILED (errors=1)")
            for f in FILES])
        job.write_state()
        seen = watch.Watch()
        part = dict(id="p1", name="Shortcuts", jobs=[dict(id=job.id, at=1)], set=None)
        chat = dict(project=str(self.project), parts=dict(n=1, title="Todo", parts=[part]), messages=[])

        def check(state, note, warnings):
            shown = seen.detail(job)
            self.assertEqual(shown["report"], "historical")
            self.assertEqual(shown["card"]["state"], state)
            self.assertEqual(seen.brief(job, "done")["unproven"], state if state != "done" else "")
            self.assertEqual([c["name"] for c in shown["card"]["tests"]["claimed"]], warnings)
            row = checklist.shown(chat, seen)["parts"][0]
            self.assertEqual((row["state"], row["note"]), ("failed" if state == "unfinished" else "done", note))

        with mock.patch.object(runs, "home", return_value=job.dir.parent.parent), mock.patch.object(
                seen, "_detail", side_effect=lambda *args: dict(report="historical", card=seen.card(job))) as detail:
            check("check", "check a test", FILES)
            for i, file in enumerate(FILES):
                run = self.begin(EXACT.replace(FILES[0], file).replace('"', ''))
                run.feed(OK)
                run.finish(0)
                if i < 2:
                    check("check", "check a test", FILES[i+1:])
            check("done", "", [])
            self.begin().finish(1)
            check("unfinished", "tests failed", FILES[:1])
            self.begin().finish(reported="passed")
            check("done", "", [])
            (self.project / "other.py").touch()
            check("check", "check a test", FILES)
            detail.assert_called_once()


class LinkedTerminal(unittest.TestCase):
    setUp = test_shells.ProjectShell.setUp
    post = test_shells.ProjectShell.post
    until = test_shells.ProjectShell.until

    def test_project_and_command_checks_and_real_pty(self):
        root = Path(self.a).parent
        run = fixture(root)
        self.a = run.state["project"]
        self.site.settings.update(project=self.a, picked=[self.a, self.b], added=[self.a, self.b])
        self.site.watch = watch.Watch()
        with mock.patch.object(runs, "home", return_value=root / "home"), mock.patch.object(
                keeper, "environment", return_value=dict(HOME=str(root), SHELL="/bin/sh", PATH=str(Path(sys.executable).parent) + ":/usr/bin:/bin")):
            fields = dict(job=run.id, command=EXACT, rows=24, cols=80)
            for change in ({"command": EXACT + " -v"}, {"job": "other"}, {"project": self.b}):
                self.post("shell/test", 400, **(fields | change))
            self.key = self.post("shell/test", **fields)["id"]
            self.assertIn("OK", self.until(None))
            [row] = posttests.history(run, posttests.mark(run))
            self.assertEqual((row["outcome"], row["exit"], row["source"]), ("passed", 0, "baton"))
            self.assertEqual(row["result"], {"passed": 41})
            Path(self.a, "tests", FILES[0]).write_text("raise RuntimeError('original private failure')\n")
            self.key = self.post("shell/test", **fields)["id"]
            self.assertIn("original private failure", self.until(None))
            last = posttests.history(run, posttests.mark(run))[-1]
            self.assertNotIn("original private failure", json.dumps(last))
            self.assertEqual((last["outcome"], last["exit"]), ("failed", 1))
            self.post("job/test-result", job=run.id, command=EXACT, outcome="failed")
            self.post("job/test-result", 400, job=run.id, command="unrelated", outcome="passed")
            self.key = self.post("shell/test", **fields)["id"]
            self.post("project", path=self.b)
            self.post("shell/test", 400, **fields)
            self.post("job/test-result", 400, job=run.id, command=EXACT, outcome="passed")
            rows = posttests.history(run, posttests.mark(run))
            self.assertEqual([r["source"] for r in rows], ["baton", "baton", "user", "baton"])
            self.assertEqual(rows[-1]["outcome"], "cancelled")
