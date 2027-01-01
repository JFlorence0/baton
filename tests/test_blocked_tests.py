"""Tests that Codex's sandbox stops: baton runs them itself after the worker ends, and nothing else a worker writes."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import wait_for
from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import blocked, config, jobs, prompts, runs, test_commands  # noqa: E402

TEST = "python3 -m unittest tests.test_port"
REFUSED = "PermissionError: [Errno 1] Operation not permitted"
MISSING = ("MISSING: Sandbox permission to bind localhost for the app tests", "MISSING: Sandbox permission to run ps")
UNFINISHED = "RESULT: not finished: the localhost tests are blocked by the sandbox"
PORT = """import pathlib, unittest


class Port(unittest.TestCase):
    def test_it(self):
        with open("ran.txt", "a") as f:
            f.write("ran\\n")
        self.assertEqual(pathlib.Path("code.txt").read_text(), "good\\n")
"""
GOOD, BAD = ["edit", "code.txt", "good\n"], ["edit", "code.txt", "bad\n"]
BLOCKED = ["run", f"/bin/zsh -lc '{TEST}'", 1, REFUSED]


def says(*lines):
    return "\n".join(("The code is written.",) + lines)


def ends(*lines, edit=GOOD, more=(BLOCKED,)):
    return {"do": "ok", "script": [edit, *more] if edit else list(more), "answer": says(*lines)}


class Blocked(BatonTest):
    def setUp(self):
        super().setUp()
        (self.project / "tests").mkdir()
        (self.project / "tests" / "__init__.py").write_text("")
        (self.project / "tests" / "test_port.py").write_text(PORT)

    def go(self, *codex, **more):
        self.scenario(codex=list(codex), **more)
        return self.baton("run", "small: make the port free itself")

    def times(self):
        ran = self.project / "ran.txt"
        return len(ran.read_text().splitlines()) if ran.exists() else 0

    def outside(self):
        return [(t["command"], t["failed"]) for a in self.state()["attempts"] for t in a["tests"] if t.get("outside")]


class RunByBaton(Blocked):
    def test_only_blocked_tests_left_and_they_pass(self):
        code, out = self.go(ends(UNFINISHED, *MISSING, "SUMMARY: The port frees itself.", "CHECKS: none", f"NOT_RUN: `{TEST}`"))
        s = self.state()
        self.assertEqual((code, s["status"], len(s["attempts"]), self.times()), (0, "done", 1, 1), out)
        self.assertEqual(self.outside(), [(TEST, False)])
        self.assertNotIn("missing", s)
        self.assertNotIn("check_process", s)
        self.assertNotIn("NOT run", out)
        self.assertIn(f"tests: last run passed: {TEST}{runs.OUTSIDE}", out)
        self.assertIn("SUMMARY: The port frees itself.", s["attempts"][0]["messages"][-1])
        self.assertIn("Baton then ran the tests", s["attempts"][0]["summary"])
        self.assertIn(f"passed  {TEST}", self.baton("show", s["id"])[1])
        self.assertIn(runs.OUTSIDE, (self.runs()[-1] / "handoff.md").read_text())

    def test_a_finished_worker_that_lists_them_is_checked_too(self):
        code, out = self.go(ends("RESULT: finished", "CHECKS: none", f"NOT_RUN: {TEST}"))
        self.assertEqual((code, self.outside()), (0, [(TEST, False)]), out)

    def test_a_failure_goes_back_to_the_worker_which_carries_on(self):
        last = ("RESULT: finished", "CHECKS: none")
        code, out = self.go(ends(UNFINISHED, *MISSING, f"NOT_RUN: {TEST}", edit=BAD), ends(*last, more=()))
        s = self.state()
        self.assertEqual((code, s["status"], [a["outcome"] for a in s["attempts"]]), (0, "done", ["checks_failed", "done"]), out)
        self.assertEqual(self.outside(), [(TEST, True), (TEST, False)])  # run again after the fix, though it wasn't listed again
        first, second = self.calls("codex")
        self.assertIn("resume", second["argv"])
        self.assertIn("Baton ran them itself, outside it, and they failed", second["prompt"])
        self.assertIn("'bad\\n' != 'good\\n'", second["prompt"])
        self.assertNotIn("NOT run", out)

    def test_it_stops_at_the_limit_for_failed_checks(self):
        code, out = self.go(ends(UNFINISHED, *MISSING, f"NOT_RUN: {TEST}", edit=BAD))
        s = self.state()
        self.assertEqual((code, s["status"], len(s["attempts"]), self.times()), (1, "checks_failed", 2, 2), out)
        self.assertIn("Checks failed 2 times", out)
        self.assertIn(f"What `{TEST}` said when baton ran it:", (self.runs()[-1] / "handoff.md").read_text())

    def test_one_that_failed_before_the_first_edit_is_not_the_jobs(self):
        failing = "FAIL: test_it (tests.test_port.Port.test_it)\nRan 1 test in 0.001s\n\nFAILED (failures=1)"
        code, out = self.go(ends("RESULT: finished", "CHECKS: none", f"NOT_RUN: {TEST}", edit=None,
                                 more=(["run", TEST, 1, failing], BAD, BLOCKED)))
        self.assertEqual((code, self.state()["status"], len(self.state()["attempts"])), (0, "done", 1), out)
        self.assertEqual(self.outside(), [(TEST, True)])

    def test_named_in_codex_cant_run_counts_without_trying(self):
        self.set_config(codex_cant_run="suites that need a browser: tests/test_port.py")
        code, out = self.go(ends("RESULT: not finished: a browser isn't here", "MISSING: a browser", "CHECKS: none", f"NOT_RUN: {TEST}", more=()))
        self.assertEqual((code, self.outside()), (0, [(TEST, False)]), out)

    def test_tasks_that_waited_for_it_are_ticked(self):
        tasks = ["tasks", "TITLE: Free the port\n- [x] Write it\n- [!] Run the tests -- the sandbox blocks localhost\n"]
        code, out = self.go(ends(UNFINISHED, *MISSING, f"NOT_RUN: {TEST}", more=(tasks, BLOCKED)))
        self.assertEqual((code, [t["is"] for t in self.state()["tasks"]["list"]]), (0, ["done", "done"]), out)
        self.assertIn("- [x] Run the tests", (self.runs()[-1] / "tasks.md").read_text())

    def test_claude_is_left_as_it_was(self):
        self.scenario(claude=[ends(UNFINISHED, *MISSING, f"NOT_RUN: {TEST}")])
        code, out = self.baton("run", "feature: make the port free itself")
        self.assertEqual((code, self.state()["status"], self.times()), (1, "not_finished", 0), out)

    def test_stopping_the_job_stops_the_test(self):
        (self.project / "tests" / "test_port.py").write_text(
            "import os, subprocess, time, unittest\n\n\nclass Port(unittest.TestCase):\n    def test_it(self):\n"
            "        helper = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
            "        open('pids.part', 'w').write(f'{os.getpid()} {helper.pid}')\n        os.rename('pids.part', 'pids.txt')\n        time.sleep(60)\n")
        self.scenario(codex=[ends(UNFINISHED, *MISSING, f"NOT_RUN: {TEST}")])
        self.baton("run", "--background", "small: make the port free itself")
        pids = [int(p) for p in wait_for(lambda: (self.project / "pids.txt").exists() and (self.project / "pids.txt").read_text().split(), 30, "the test")]
        code, out = self.baton("stop")
        self.assertEqual((code, self.state()["status"]), (0, "stopped"), out)
        self.assertFalse([p for p in pids if runs.started_at(p)])
        self.assertNotIn("check_process", self.state())


class StillStops(Blocked):
    def stops(self, *lines, **more):
        code, out = self.go(ends(*lines, "CHECKS: none", f"NOT_RUN: {TEST}", **more))
        self.assertEqual((code, self.state()["status"], len(self.state()["attempts"]), self.times()), (1, "not_finished", 1, 0), out)
        self.assertIn("because something it needs isn't here", out)
        return out

    def test_something_the_work_needs(self):
        self.stops("RESULT: not finished: the client isn't written", "MISSING: an API key for the recipe service", MISSING[1])
        self.assertIn("an API key for the recipe service", self.state()["missing"])

    def test_the_sandbox_in_the_way_of_the_work_itself(self):
        self.stops("RESULT: not finished: the client code is missing", "MISSING: Sandbox network access to download the client")

    def test_work_still_open_on_its_task_list(self):
        self.stops(UNFINISHED, *MISSING, more=(["tasks", "TITLE: Port\n- [ ] Write the parser\n- [ ] Run the tests\n"], BLOCKED))


class NeverRun(Blocked):
    def listed(self, command, **cfg):
        """The job is done, and the command is left for the person."""
        self.set_config(**cfg)
        code, out = self.go(ends(UNFINISHED, *MISSING, "CHECKS: none", f"NOT_RUN: {command}", more=()))
        self.assertEqual((code, self.state()["status"], self.times(), self.outside()), (0, "done", 0, []), out)
        self.assertIn(f"NOT run here, run these yourself: {command}", out)

    def test_a_command_the_project_does_not_allow(self):
        self.listed(TEST, claude_allowed_tools=["Read", "Bash(npm test *)"])

    def test_a_command_the_project_denies(self):
        self.listed(TEST, claude_denied_tools=["Bash(python3 -m unittest tests.test_port *)"])

    def test_shell_tricks(self):
        self.listed(f"{TEST}; touch hacked.txt")
        self.assertFalse((self.project / "hacked.txt").exists())

    def test_every_trick_is_refused_and_plain_ones_are_not(self):
        cfg = dict(config.load(self.project), claude_allowed_tools=["Bash(python3 -m unittest *)", "Bash(pytest *)", "Bash(git status *)"])
        for trick in (f"{TEST} && touch x", f"{TEST} || touch x", f"{TEST} | tee x", f"{TEST} > x", f"{TEST} < x", f"{TEST} & touch x", f"{TEST}\ntouch x",
                      f"{TEST} $(touch x)", f"{TEST} `touch x`", f"{TEST} $HOME", f"{TEST} *", f"{TEST} {{a,b}}", f"{TEST} \\; x", f"{TEST} # x", f"{TEST} 'a b'", f"{TEST} 'x",
                      f"{TEST} '; touch x'", f"PYTHONPATH=x {TEST}", f"PYTHONDONTWRITEBYTECODE=1 {TEST}", f"env {TEST}", f"cd tests && {TEST}", f"sh -c '{TEST}'",
                      "python3 -m unittest /tmp/test_x.py", "python3 -m unittest ../test_x.py", "pytest --rootdir=/tmp tests", "pytest -c/tmp/x tests", "pytest tests/../../x",
                      "python3 -c pass", "git status x", "npm test", "", "python3 -m unittest " + "x" * 300):
            with self.subTest(trick=trick):
                self.assertIsNone(test_commands.permitted(trick, cfg))
        for plain in (TEST, 'python3 -m unittest discover -s tests -p "test_port.py"', "pytest tests/test_port.py::Port::test_it -q"):
            with self.subTest(plain=plain):
                self.assertEqual(" ".join(test_commands.permitted(plain, cfg)), plain.replace('"', ""))

    def test_a_denied_command_cannot_hide_behind_quotes(self):
        cfg = dict(config.load(self.project), claude_denied_tools=["Bash(python3 -m unittest tests.test_port *)"])
        self.assertIsNone(test_commands.permitted("python3 -m unittest 'tests.test_port'", cfg))


class Parts(Blocked):
    def setUp(self):
        super().setUp()
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home)):
            self.job = runs.Run.create(self.project, "x", "small", "test")

    def outside_run(self, text, command=TEST, seconds=20):
        (self.project / "tests" / "test_port.py").write_text(text)
        return test_commands.outside(self.job, command, command.split(), seconds)

    def test_a_time_limit(self):
        test = self.outside_run("import time, unittest\n\n\nclass P(unittest.TestCase):\n    def test_it(self):\n        time.sleep(60)\n", seconds=1)
        self.assertTrue(test["failed"])
        self.assertIn("still running after 1 seconds", test["output_tail"])

    def test_nothing_ran_is_not_a_pass(self):
        skipped = "import unittest\n\n\nclass P(unittest.TestCase):\n    @unittest.skip('no')\n    def test_it(self): pass\n"
        self.assertIsNone(self.outside_run(skipped))
        self.assertFalse(self.outside_run(skipped + "    def test_two(self): pass\n")["failed"])
        self.assertIsNone(self.outside_run("", "nosuchrunner tests"))

    def test_your_keys_are_not_handed_to_it(self):
        with mock.patch.dict(os.environ, AWS_SECRET_ACCESS_KEY="private"):
            test = self.outside_run("import os, unittest\n\n\nclass P(unittest.TestCase):\n    def test_it(self):\n"
                                    "        self.assertNotIn('AWS_SECRET_ACCESS_KEY', os.environ)\n        self.assertEqual(os.environ['BATON_WORKER'], '1')\n")
        self.assertFalse(test["failed"], test["output_tail"])

    def test_a_test_left_by_a_dead_baton_is_stopped(self):
        import subprocess
        left = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (left.kill(), left.wait()))
        state = {"check_process": {"state": "running", "pid": left.pid, "pid_started": runs.started_at(left.pid)}}
        self.assertTrue(jobs.stop_reviewer(state))
        self.assertFalse(runs.started_at(left.pid))

    def test_names_in_codex_cant_run(self):
        cfg = config.load(self.project)
        for text, command, there in (
                ("tests/test_chats.py needs localhost", "python3 -m unittest discover -s tests -p test_chats.py", True),
                ("tests/test_chats.py", "python3 -m unittest tests.test_chats.Talking", True), ("tests/test_chats.py.", "pytest tests/test_chats.py::Talking -q", True),
                ("tests/test_chats.py", "python3 -m unittest tests.test_chatsize", False), ("tests/test_*_page.py", "pytest tests/test_app_page.py", True),
                ("the database (pytest tests/db)", "pytest tests/db/test_x.py", True), ("the database (pytest tests/db)", "pytest tests/dbx/test_x.py", False),
                ("`npm run test:e2e`, which needs a browser", "npm run test:e2e", True), ("npm test -- e2e", "npm test", False), ("tests/test_chats.py", "pytest", False),
                (None, "pytest tests/test_chats.py", False)):
            self.assertEqual(blocked.named(command, dict(cfg, codex_cant_run=text)), there, (text, command))

    def test_this_repos_own_list(self):
        cfg = config.load(ROOT)
        for name in ("chats", "review", "ollama_workers", "providers", "runs", "stop", "card_page", "blocked_tests"):
            self.assertTrue(blocked.named(f"python3 -m unittest discover -s tests -p test_{name}.py", cfg), name)
        for name in ("posttests", "routing_preferences", "ollama_protocol", "qwen_log"):
            self.assertFalse(blocked.named(f"python3 -m unittest discover -s tests -p test_{name}.py", cfg), name)
        listed = {Path(w.strip(".,")).name for w in cfg["codex_cant_run"].split() if w.startswith("tests/")}
        self.assertEqual([n for n in listed if not list((ROOT / "tests").glob(n))], [])

    def test_what_counts_as_only_tests(self):
        cfg, att = dict(config.load(self.project), codex_cant_run=None), {"not_run": [TEST], "tests": []}
        for reason, only in (("Sandbox permission to bind localhost for tests/test_chats.py", True), ("Sandbox permission to run ps.", True),
                             ("permission to create local sockets", True), ("full verification is blocked by the sandbox", True),
                             ("a running Postgres", False), ("an API key", False), ("sandbox permission to write outside the project", False),
                             ("localhost access, which the code needs", False), ("the sandbox stopped the tests, and the parser isn't written yet", False),
                             ("network access to install pytest", False), ("the tests could not run", False)):
            self.assertEqual(blocked.about_tests(self.job, cfg, att, reason), only, reason)

    def test_the_codex_prompt_says_so_and_the_others_keep_theirs(self):
        cfg = config.load(self.project)
        codex, claude = (prompts.worker(self.job, {"tool": tool}, cfg) for tool in ("codex", "claude"))
        self.assertIn("A test that only your sandbox stops isn't MISSING", codex)
        self.assertIn("Baton then runs the ones it may itself", codex)
        self.assertNotIn("your sandbox", claude)
        self.assertIn("Use both MISSING and NOT_RUN when a prerequisite blocks a requested test", claude)


if __name__ == "__main__":
    unittest.main()
