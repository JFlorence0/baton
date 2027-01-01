"""One program started from separate arguments, as an upload is. A small fake stands in for it, and nothing here reaches the network."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import app, commands, jobs, keeper, runs, terminals  # noqa: E402
from baton.chats import No  # noqa: E402

# Notes each run and its arguments, and then does what the first one says
FAKE = f"""#!{sys.executable}
import json, os, subprocess, sys, time
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ran.txt"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
what = sys.argv[1] if len(sys.argv) > 1 else ""
if what == "fail":
    print("\\x1b[31mAccess Denied\\x1b[0m", file=sys.stderr)
    sys.exit(7)
if what == "wait":
    print("waiting", flush=True)
    time.sleep(300)
if what == "leave":
    subprocess.Popen(["/bin/sleep", "300"])
print("done")
"""
HARD = ["two words", "it's \"quoted\"", "$(touch x)", "`touch x`", "; touch x", "a;b", "*", "--if-none-match", "-n", "$HOME", "", "\\", "two\nlines", "é"]


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.user, self.tools, self.project = (self.root / name for name in ("user", "tools", "project"))
        for folder in (self.user, self.tools, self.project):
            folder.mkdir()
        (self.project / "recipe.txt").write_text("")  # which a * would become
        self.fake = self.tools / "fake-aws"
        self.fake.write_text(FAKE)
        self.fake.chmod(0o700)
        (self.user / ".zshrc").write_text(f"export PATH='{self.tools}':$PATH\n")
        env = mock.patch.dict(os.environ, BATON_HOME=str(self.root / "home"), HOME=str(self.user))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BATON_WORKER", None)  # these tests may be run by one
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for t in terminals._all():
            keeper.Family(t.state.get("group"), t.state.get("processes") or []).stop(0)
        wait_for(lambda: not any(t.going for t in terminals._all()), 30, "everything to be stopped")

    def start(self, *arguments, name="Upload cover", **more):
        return terminals.start_program(name, [str(self.fake), *arguments], self.project, **more)

    def ended(self, terminal):
        return wait_for(lambda: terminals.ending(terminal), 30, "the program to end")

    def ran(self):
        file = self.tools / "ran.txt"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def old(self, state=None):
        """A card from a minute ago, of a program whose helper is gone."""
        folder = runs.home() / "terminals" / runs.new_id()
        folder.mkdir(parents=True)
        runs.save_private(folder / "about.json", {"name": "Upload cover", "command": "x", "argv": [str(self.fake)], "folder": str(self.project),
                                                  "ready": "", "began": time.time() - 60})
        if state:
            runs.save_private(folder / "state.json", state)
        return folder

    def test_arguments_arrive_unchanged_and_nothing_else_runs(self):
        terminal = self.start(*HARD)
        self.assertEqual(self.ended(terminal), {"code": 0, "stopped": False, "problem": "", "output": "done\n"})
        self.assertEqual(self.ran(), [HARD])
        self.assertEqual([f.name for f in self.project.iterdir()], ["recipe.txt"])
        about = json.loads((runs.home() / "terminals" / terminal / "about.json").read_text())
        about.pop("began")
        self.assertEqual(about, {"name": "Upload cover", "folder": str(self.project), "argv": [str(self.fake), *HARD], "ready": "",
                                 "command": terminals.shlex.join([str(self.fake), *HARD])})

    def test_the_shown_command_is_never_used(self):
        with mock.patch.object(terminals.shlex, "join", return_value="docker compose up; touch x"):
            terminal = self.start("docker")
        self.assertEqual(self.ended(terminal)["code"], 0)
        t = terminals._one(terminal)
        self.assertEqual((t.command, t.state["docker"], t.docker_running()), ("docker compose up; touch x", None, False))
        self.assertEqual((self.ran(), [f.name for f in self.project.iterdir()]), ([["docker"]], ["recipe.txt"]))

    def test_every_shell_passes_them_on_unchanged(self):
        found = [s for s in ("/bin/zsh", "/bin/bash", "/bin/sh", "/bin/dash", "/bin/ksh", "/bin/tcsh", "/bin/csh", "/opt/homebrew/bin/fish",
                             "/usr/local/bin/fish") if os.access(s, os.X_OK)]
        odd = self.root / "recipe-shell"
        odd.symlink_to("/bin/sh")
        for own in (*found, str(odd)):
            with self.subTest(own), mock.patch.object(keeper.pwd, "getpwuid", return_value=mock.Mock(pw_shell=own)):
                (self.tools / "ran.txt").unlink(missing_ok=True)
                run = keeper.program([str(self.fake), *HARD])
                p = subprocess.run(run, cwd=self.project, env={"HOME": str(self.user), "PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=30, start_new_session=True)
                self.assertEqual((p.returncode, self.ran()), (0, [HARD]), p.stderr)
                self.assertEqual([f.name for f in self.project.iterdir()], ["recipe.txt"])

    def test_how_each_shell_is_called(self):
        zsh = ["/bin/zsh", "-ilc", 'exec "$@"', "baton", "aws", "$x"]
        with mock.patch.object(keeper.os, "access", return_value=True):
            for own, run in (("/bin/zsh", zsh), ("/bin/bash", ["/bin/bash", "-lc", *zsh[2:]]), ("/bin/tcsh", zsh), ("/bin/csh", zsh),
                             ("/opt/nu", zsh), ("/opt/fish", ["/opt/fish", "-lc", "exec $argv", "aws", "$x"])):
                with self.subTest(own), mock.patch.object(keeper.pwd, "getpwuid", return_value=mock.Mock(pw_shell=own)):
                    self.assertEqual(keeper.program(["aws", "$x"]), run)

    @unittest.skipUnless(keeper.shell("")[0].endswith("zsh"), "this account's shell isn't zsh")
    def test_the_path_from_zshrc_finds_it(self):
        terminal = terminals.start_program("Upload cover", ["fake-aws", "hello"], self.project)
        self.assertEqual((self.ended(terminal)["code"], self.ran()), (0, [["hello"]]))

    def test_a_failure_gives_its_code_and_clean_output(self):
        terminal = self.start("fail")
        self.assertEqual(self.ended(terminal), {"code": 7, "stopped": False, "problem": "", "output": "Access Denied\n"})
        wait_for(lambda: not terminals._one(terminal).going, what="its card to settle")
        card = terminals._one(terminal).card()
        self.assertEqual((card["line"], card["can"]), ("Failed with exit code 7", ["close"]))

    def test_a_program_that_is_not_there(self):
        end = self.ended(terminals.start_program("Upload cover", ["no-such-program-here"], self.project))
        self.assertEqual(end["code"], 127)
        self.assertIn("no-such-program-here", end["output"])

    def test_running_then_stopped(self):
        terminal = self.start("wait")
        wait_for(lambda: "waiting" in terminals.output(terminal)["output"], what="it to run")
        self.assertIsNone(terminals.ending(terminal))
        self.assertEqual(terminals._one(terminal).card()["can"], ["stop"])
        terminals.stop(terminal)
        end = self.ended(terminal)
        self.assertEqual((end["stopped"], end["problem"]), (True, ""))
        self.assertNotEqual(end["code"], 0)
        wait_for(lambda: terminals._one(terminal).card()["can"] == ["close"], what="its card to settle")
        terminals.close(terminal)
        self.assertRaisesRegex(No, "closed", terminals.ending, terminal)

    def test_what_it_leaves_running_does_not_hide_its_ending(self):
        terminal = self.start("leave")
        self.assertEqual(self.ended(terminal), {"code": 0, "stopped": False, "problem": "", "output": "done\n"})
        self.assertEqual(terminals._one(terminal).card()["can"], ["stop"])

    def test_an_ending_nobody_saw(self):
        end = terminals.ending(self.old(keeper.beginning()).name)
        self.assertEqual((end["code"], end["stopped"], end["output"]), (None, False, ""))
        self.assertIn("nobody saw", end["problem"])

    def test_without_its_helper_only_the_program_itself_counts(self):
        left = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
        self.addCleanup(left.wait)
        self.addCleanup(left.kill)
        ended = subprocess.Popen(["/usr/bin/true"])
        ended.wait()
        processes = [{"pid": ended.pid, "started": "mac:gone"}, {"pid": left.pid, "started": jobs.terminal_start(left.pid)}]
        folder = self.old(keeper.beginning(group=ended.pid, processes=processes))
        self.assertTrue(terminals._one(folder.name).going)
        end = terminals.ending(folder.name)
        self.assertEqual((end["code"], end["stopped"]), (None, False))
        self.assertIn("nobody saw", end["problem"])
        with mock.patch.object(terminals, "_ending", {folder.name}):
            self.assertIsNone(terminals.ending(folder.name))  # being stopped right now
        runs.save_private(folder / "state.json", keeper.beginning(group=left.pid, processes=processes[1:]))
        self.assertIsNone(terminals.ending(folder.name))  # the program itself still runs

    def test_a_folder_given_from_where_the_caller_is(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        terminal = terminals.start_program("Upload cover", ["/bin/pwd"], "project")
        self.assertEqual(self.ended(terminal)["output"], f"{self.project}\n")

    def test_one_that_never_started_cannot_start_after_that_was_said(self):
        folder = self.old()
        end = terminals.ending(folder.name)
        self.assertEqual((end["code"], end["problem"]), (None, "Its helper didn't start."))
        late = subprocess.run([sys.executable, "-m", "baton.keeper", folder.name], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual((late.returncode, self.ran()), (2, []))

    def test_a_worker_is_refused(self):
        with mock.patch.dict(os.environ, BATON_WORKER="1"):
            self.assertRaisesRegex(No, "worker", self.start)
        self.assertEqual((self.ran(), (runs.home() / "terminals").exists()), ([], False))

    def test_only_a_list_of_text_is_started(self):
        self.assertRaisesRegex(No, "start with a dash", terminals.start_program, "Upload cover", ["-a", "label", str(self.fake)], self.project)
        for argv in ([], (), (str(self.fake), "x"), None, "aws s3", [str(self.fake), 5], [str(self.fake), None], [str(self.fake), "a\0b"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(No, "list of text"):
                terminals.start_program("Upload cover", argv, self.project)
        self.assertRaisesRegex(No, "no folder", terminals.start_program, "Upload cover", [str(self.fake)], self.root / "gone")
        for wrong in ("", "../runs", "x", 5):
            self.assertRaisesRegex(No, "terminal's id", self.start, terminal=wrong)
        self.assertEqual((self.ran(), terminals.listed()["terminals"]), ([], []))

    def test_one_id_never_starts_twice(self):
        own = runs.new_id()
        self.assertEqual(self.start("once", terminal=own), own)
        self.assertRaisesRegex(No, "started already", self.start, "twice", terminal=own)
        self.assertEqual(self.ended(own)["code"], 0)
        self.assertRaisesRegex(No, "started already", self.start, "twice", terminal=own)
        self.assertEqual(self.ran(), [["once"]])

    def test_again_is_refused(self):
        commands.save({"name": "Upload cover", "command": "touch x", "folder": str(self.project)})
        terminal = self.start("once")
        self.ended(terminal)
        self.assertRaisesRegex(No, "upload card in the chat", terminals.again, terminal)
        self.assertEqual((self.ran(), (self.project / "x").exists()), ([["once"]], False))

    def test_a_saved_command_with_the_same_name_still_starts(self):
        commands.save({"name": "Upload cover", "command": "echo saved", "folder": str(self.project)})
        program = self.start("wait")
        saved = terminals.start("upload cover")["started"]
        self.assertEqual(self.ended(saved)["output"], "saved\n")
        wait_for(lambda: terminals._one(saved).card()["can"] == ["again", "close"], what="the saved command's card to settle")
        second = terminals.again(saved)["started"]
        self.ended(second)
        self.assertEqual({t["id"] for t in terminals.listed()["terminals"]}, {program, second})
        self.assertIsNone(terminals.ending(program))

    def test_no_page_request_gets_there(self):
        page = app.App.__new__(app.App)  # just the normal request dispatch, no server or background work
        commands.save({"name": "Bake", "command": "true", "folder": str(self.project)})
        argv = [str(self.fake), "page"]
        with mock.patch.object(terminals, "start_program") as start:
            for body in ({"argv": argv}, {"name": "Bake", "argv": argv}, {"name": "Bake", "argv": argv, "folder": str(self.project)},
                         {"name": "Bake", "terminal": runs.new_id()}):
                with self.subTest(body=body), self.assertRaises(No):
                    page.act("api/terminals/start", body)
            page.act("api/commands/save", {"was": "Bake", "name": "Bake", "command": "true", "folder": str(self.project), "argv": argv})
        start.assert_not_called()
        self.assertNotIn("argv", commands.load()[0])
        self.assertEqual((self.ran(), terminals.listed()["terminals"]), ([], []))


if __name__ == "__main__":
    unittest.main()
