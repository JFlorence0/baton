"""Baton in the background on a Mac, with a pretend launchd (fakes/launchctl) and a throwaway home folder."""
import json
import os
import plistlib
import signal
import socket
import stat
import subprocess
import sys
import time
import unittest

from app_helpers import AppTest, free_port, wait_for
from helpers import FAKES, ROOT

sys.path.insert(0, str(ROOT))
from baton import background, starter  # noqa: E402


class BackgroundTest(AppTest):
    def setUp(self):
        super().setUp()
        self.fixed = free_port()
        self.agent = self.tmp / "user" / "Library" / "LaunchAgents" / "com.baton.app.plist"
        (self.tmp / "user").mkdir()
        self.launchd = self.fake / "launchd"

    def tearDown(self):
        if (self.launchd / "loaded").exists():
            (self.launchd / "stop").touch()
            wait_for(lambda: not (self.launchd / "loaded").exists(), 30, "the pretend launchd to end")
        super().tearDown()  # stops the jobs too

    def app_env(self):
        return dict(super().app_env(), BATON_LAUNCHCTL=str(FAKES / "launchctl"), BATON_LOOK_AGAIN="1")

    def switch(self, what, want=0):
        code, out = self.baton("app", "--background", what, env=self.app_env())
        self.assertEqual(code, want, out)
        return out

    def turn_on(self):
        out = self.switch("on")
        self.signed_in(f"http://127.0.0.1:{self.fixed}/")
        return out

    def about(self):
        try:
            return json.loads((self.home / "app" / "lock").read_text())
        except ValueError:
            return {}  # it's being written

    def calls_to_launchd(self):
        return [json.loads(x)[0] for x in (self.launchd / "calls").read_text().splitlines()] if self.launchd.exists() else []

    def started(self):
        return [int(x) for x in (self.launchd / "started").read_text().split()]

    def hanging(self):
        self.scenario(claude=["hangs"])
        run_id = self.start_outside()
        wait_for(lambda: (self.fake / "hanging").exists(), what="the worker")
        return run_id


class OnAndOff(BackgroundTest):
    def test_nothing_turns_it_on_by_itself(self):
        self.open_app()
        self.assertEqual(self.get("state")["login"], {"on": False, "here": False, "trouble": None})
        self.assertIn("is off", self.switch("status"))
        self.assertFalse(self.agent.exists())
        self.assertNotIn("bootstrap", self.calls_to_launchd())

    def test_on_starts_it_with_your_path_and_no_api_key_and_off_leaves_nothing(self):
        self.open_app()  # so that this project is the selected one
        self.close_app()
        self.opened.unlink()
        out = self.turn_on()
        self.assertIn("workers can read and write", out)
        self.assertEqual(stat.S_IMODE(self.agent.stat().st_mode), 0o600)
        agent = plistlib.loads(self.agent.read_bytes())
        self.assertEqual((agent["RunAtLoad"], agent["KeepAlive"], agent["AbandonProcessGroup"]), (True, {"SuccessfulExit": False}, True))
        self.assertTrue(agent["EnvironmentVariables"]["PATH"].split(":")[0] in os.environ["PATH"])
        self.assertNotIn("sk-test", self.agent.read_text())
        self.assertFalse([k for k in agent["EnvironmentVariables"] if "KEY" in k or "TOKEN" in k])
        self.assertTrue(self.about()["background"])
        self.assertEqual(self.get("state")["login"], {"on": True, "here": True, "trouble": None})
        self.assertFalse(self.opened.exists())  # it opens no page by itself
        self.assertEqual([p.name for p in self.project.iterdir() if "check" in p.name], [])  # it tidied up after its look
        out = self.switch("status")
        for name in ("claude", "codex", "grok"):
            self.assertIn(str(FAKES / name), out)
        self.assertRegex(out, r"git: +/\S+/git")
        self.switch("off")
        self.assertEqual((self.agent.exists(), (self.home / "app" / "start.py").exists(), (self.launchd / "loaded").exists()), (False, False, False))
        self.assertIn("Not running now", self.switch("status"))
        self.assertIn("off already", self.switch("off"))

    def test_a_worker_gets_your_plan_logins_there(self):
        self.scenario(claude=["ok"])
        self.turn_on()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        chat = self.post("chat/send", text="feature: add a timer", direct=True)["chat"]
        wait_for(lambda: any(m["kind"] == "report" for m in self.get(f"chat?id={chat}")["messages"]), 30, "the report")
        self.assertEqual((self.state()["status"], self.calls("claude")[0]["api_keys_seen"]), ("done", []))

    def test_a_refusal_by_macos_is_said_and_nothing_stays(self):
        self.launchd.mkdir()
        (self.launchd / "refuse").touch()
        self.assertIn("Bootstrap failed: 5", self.switch("on", 1))
        self.assertFalse(self.agent.exists())

    def test_the_switch_in_the_page_hands_over_when_the_terminal_one_ends(self):
        self.open_app()
        terminal = self.about()["pid"]
        self.post("background", on=True)
        self.assertEqual(self.get("state")["login"], {"on": True, "here": False, "trouble": None})
        wait_for(lambda: (self.launchd / "started").exists(), what="launchd")
        time.sleep(1)
        self.assertEqual(self.about()["pid"], terminal)  # never two at once: it waits
        self.close_app()
        wait_for(lambda: self.about().get("background") and "port" in self.about(), what="the background one")
        self.assertEqual(self.get("state")["login"]["here"], True)  # with the same cookie
        self.post("background", on=False)
        self.assertEqual(self.get("state")["login"], {"on": False, "here": True, "trouble": None})  # the page isn't cut off
        self.assertFalse(self.agent.exists())
        self.post("background", on=True)
        self.assertTrue(self.agent.exists())
        self.post("background", 400, on="yes")


class KeepingItRunning(BackgroundTest):
    def test_a_second_launch_only_opens_the_running_one(self):
        self.turn_on()
        pid = self.about()["pid"]
        code, out = self.baton("app", env=self.app_env())
        self.assertEqual((code, self.about()["pid"], len(self.started())), (0, pid, 1), out)
        self.assertIn(f"127.0.0.1:{self.fixed}/?code=", self.opened.read_text())

    def test_baton_app_wakes_it_when_it_was_stopped(self):
        self.turn_on()
        os.kill(self.about()["pid"], signal.SIGTERM)  # a clean end, so launchd leaves it
        wait_for(lambda: "Not running" in self.switch("status"), what="it to stop")
        code, out = self.baton("app", env=self.app_env())
        self.assertEqual((code, len(self.started())), (0, 2), out)
        self.assertTrue(self.about()["background"])
        self.assertEqual(self.tries(), 200)

    def test_it_comes_back_after_a_crash_and_jobs_never_notice(self):
        run_id = self.hanging()
        self.turn_on()
        self.scenario(claude=["hangs"])
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        chat = self.post("chat/send", text="feature: add a clock", direct=True)["chat"]
        mine = next(m["job"] for m in self.get(f"chat?id={chat}")["messages"] if m["kind"] == "job")
        wait_for(lambda: (self.home / "runs" / mine / "events.jsonl").exists(), what="its own job")
        crashed = self.about()["pid"]
        os.kill(crashed, signal.SIGKILL)
        wait_for(lambda: self.about().get("pid") != crashed and "port" in self.about(), what="it to come back")
        self.assertEqual(self.tries(), 200)
        self.switch("off")  # launchd itself stops it
        for job in (run_id, mine):
            self.assertEqual(self.saved(job)["status"], "running")
            os.kill(self.saved(job)["pid"], 0)
            os.kill(self.saved(job)["attempts"][-1]["pid"], 0)

    def test_a_taken_port_is_waited_for_and_said(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.fixed))
            s.listen()
            self.assertIn(f"always uses port {self.fixed}", self.switch("on", 1))
            code, out = self.baton("app", env=self.app_env())
            self.assertEqual(code, 1)
            self.assertIn("always uses port", out)
            self.assertFalse(self.opened.exists())
        wait_for(lambda: "port" in self.about(), what="the port")
        self.assertEqual(len(self.started()), 1)


class WhatMacosAllows(BackgroundTest):
    def test_a_folder_it_may_not_read_is_said_where_you_look_and_it_stops_trying(self):
        """Started for real by the pretend launchd, with baton in a folder that can't be read."""
        code = self.tmp / "locked" / "baton-code"
        (code / "bin").mkdir(parents=True)
        (code / "bin" / "baton").write_text("")
        self.turn_on()
        self.switch("off")
        start = self.home / "app" / "start.py"
        start.write_text((ROOT / "baton" / "starter.py").read_text())
        (self.tmp / "locked").chmod(0)
        try:
            p = subprocess.run([sys.executable, str(start), str(code / "bin" / "baton")], capture_output=True, text=True)
        finally:
            (self.tmp / "locked").chmod(0o700)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))  # 0: launchd doesn't try again
        self.assertEqual(json.loads((self.home / "app" / "trouble.json").read_text())["folder"], str(code))
        self.assertIn("can't start: [Errno 13]", (self.home / "app" / "log.txt").read_text())

    def test_macos_own_block_names_the_setting(self):
        words = background.how_to_allow(os.path.expanduser("~/Desktop/Dev/baton"))
        for part in ("Privacy & Security > Files and Folders", "turn on Desktop Folder", background.program()):
            self.assertIn(part, words)

    def test_a_project_it_cannot_write_in_is_said_on_the_page(self):
        self.project.chmod(0o500)
        try:
            self.open_app()  # so that it's the selected project
            self.close_app()
            self.assertIn("can't write in", self.switch("on", 1))
            self.signed_in(f"http://127.0.0.1:{self.fixed}/")
            self.assertIn("can't write in", self.get("state")["blocked"])
        finally:
            self.project.chmod(0o700)
        wait_for(lambda: self.get("state")["blocked"] is None, 20, "it to look again")

    def test_the_log_stays_small_and_private(self):
        self.turn_on()
        log = self.home / "app" / "log.txt"
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        with open(log, "a") as f:
            f.write("a line of words\n" * 100_000)
        wait_for(lambda: log.stat().st_size < starter.LOG_MOST, 20, "it to be cut")
        self.assertLess(log.stat().st_size, starter.LOG_KEPT + 100)
        os.kill(self.about()["pid"], signal.SIGTERM)
        wait_for(lambda: "the page is closed" in log.read_text(), what="its last words")  # still appended, with no hole
        self.assertNotIn("\0", log.read_text())


if __name__ == "__main__":
    unittest.main()
