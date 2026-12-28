"""When baton's own code changes under the running app. These run a copy of the code, so the copy can be changed."""
import json
import shutil
import unittest

from app_helpers import AppTest, free_port, wait_for
from helpers import ROOT
from test_background import FAKES


class UpdateTest(AppTest):
    def setUp(self):
        super().setUp()
        self.fixed = free_port()
        self.copy = self.tmp / "code"
        shutil.copytree(ROOT / "baton", self.copy / "baton", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "docs" / "logo", self.copy / "docs" / "logo")
        shutil.copytree(ROOT / "bin", self.copy / "bin")
        shutil.copy(ROOT / "baton.example.json", self.copy)
        self.launcher = self.copy / "bin" / "baton"

    def change(self, name="card.py", text="\n# changed\n"):
        with open(self.copy / "baton" / name, "a") as f:
            f.write(text)

    def update(self):
        return self.get("state")["update"]

    def about(self):
        try:
            return json.loads((self.home / "app" / "lock").read_text())
        except ValueError:
            return {}  # it's being written

    def came_back(self, old):
        def new():
            try:
                return self.get("state")["code"] != old
            except OSError:
                return False
        wait_for(new, 25, "the new code")


class Restarting(UpdateTest):
    def test_a_change_is_said_and_only_you_restart_it(self):
        self.open_app()
        old, pid = self.get("state")["code"], self.app.pid
        self.assertIsNone(self.update())
        self.post("restart", 400)
        text = (self.copy / "baton" / "card.py").read_text()
        self.change()
        self.assertEqual(self.update(), {"asked": False, "waiting": None, "why": None, "job": False})
        (self.copy / "baton" / "card.py").write_text(text)
        self.assertIsNone(self.update())  # undone, so there's nothing new
        self.change()
        self.assertEqual(self.get("state")["code"], old)
        wait_for(self.opened.exists, what="the browser")
        self.post("restart")
        self.came_back(old)
        self.assertEqual((self.app.poll(), self.about()["pid"]), (None, pid))  # the same process carried on, with the same sign-in
        self.assertIsNone(self.update())
        self.assertEqual(len(self.opened.read_text().split()), 1)  # no second page
        code, out = self.baton("app", env=self.app_env())
        self.assertIn("already running", out)

    def test_jobs_go_on_through_a_restart_and_report_after_it(self):
        self.scenario(claude=[{"do": "ok", "seconds": 6}])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        chat = self.post("chat/send", text="feature: add a timer", direct=True)["chat"]
        wait_for(self.runs, what="the run")
        old, run = self.get("state")["code"], self.state()
        self.change()
        self.post("restart")
        self.came_back(old)
        self.assertEqual((self.saved(run["id"])["status"], self.saved(run["id"])["pid"]), ("running", run["pid"]))
        [report] = wait_for(lambda: [m for m in self.get(f"chat?id={chat}")["messages"] if m["kind"] == "report"], 30, "the report")
        self.assertEqual(report["status"], "done")

    def test_code_that_does_not_start_is_not_used_and_says_why(self):
        self.open_app()
        old, good = self.get("state")["code"], (self.copy / "baton" / "card.py").read_text()
        for name, broken, why in (("card.py", "\ndef half(:\n", "SyntaxError in card.py, line"), ("card.py", "\nimport not_there_at_all\n", "No module named 'not_there_at_all'"),
                                  ("reader.py", "\nif True\n", "SyntaxError in reader.py")):
            whole = (self.copy / "baton" / name).read_text()
            self.change(name, broken)
            self.post("restart")
            self.assertIn(why, wait_for(lambda: (self.update() or {}).get("why"), 25, "its reason"))
            self.assertEqual((self.get("state")["code"], self.update()["asked"], self.app.poll()), (old, False, None))
            (self.copy / "baton" / name).write_text(whole)
        self.change()  # mended: the old reason is gone, and it works
        self.assertIsNone(self.update()["why"])
        self.post("restart")
        self.came_back(old)
        self.assertNotEqual(good, (self.copy / "baton" / "card.py").read_text())


class Waiting(UpdateTest):
    def test_it_waits_for_a_reply_and_nothing_is_lost(self):
        self.scenario(chat=["hangs"])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        old = self.get("state")["code"]
        chat = self.post("chat/send", text="Hello?")["chat"]
        wait_for(lambda: self.calls("chat"), what="the chat model")
        self.change()
        self.post("restart")
        self.assertEqual(self.update()["waiting"], "the chat has answered")
        self.assertFalse(wait_quietly(lambda: self.get("state")["code"] != old, 3))
        self.post("chat/stop", chat=chat)
        self.came_back(old)
        said = [m.get("text") for m in self.get(f"chat?id={chat}")["messages"]]
        self.assertEqual(said, ["Hello?", "You stopped the answer."])

    def test_it_waits_for_a_job_that_is_being_started(self):
        self.scenario(codex=["slow"], claude=["slow"])  # the sorter
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        old = self.get("state")["code"]
        self.post("chat/send", text="add a timer", direct=True)
        self.change()
        self.post("restart")
        self.assertEqual(self.update()["waiting"], "the job has started")
        self.assertFalse(wait_quietly(lambda: self.get("state")["code"] != old, 3))
        job = self.get("state")["chats"][0]["jobs"][0]["id"]
        self.post("job/stop", job=job)
        self.came_back(old)

    def test_a_job_in_batons_own_folder_is_pointed_out(self):
        (self.copy / ".baton.json").write_text((self.project / ".baton.json").read_text())
        self.scenario(claude=["hangs"])
        self.start_outside(cwd=self.copy)
        self.open_app()
        self.change()
        self.assertTrue(self.update()["job"])

    def test_launchd_notices_nothing(self):
        env = dict(self.app_env(), BATON_LAUNCHCTL=str(FAKES / "launchctl"))
        (self.tmp / "user").mkdir()
        code, out = self.baton("app", "--background", "on", env=env)
        try:
            self.assertEqual(code, 0, out)
            self.signed_in(f"http://127.0.0.1:{self.fixed}/")
            old, pid = self.get("state")["code"], self.about()["pid"]
            self.change("starter.py")
            self.post("restart")
            self.came_back(old)
            self.assertEqual((self.about()["pid"], len((self.fake / "launchd" / "started").read_text().split())), (pid, 1))
            self.assertEqual((self.home / "app" / "start.py").read_text(), (self.copy / "baton" / "starter.py").read_text())
        finally:
            self.baton("app", "--background", "off", env=env)


def wait_quietly(check, seconds):
    try:
        return wait_for(check, seconds)
    except AssertionError:
        return False


if __name__ == "__main__":
    unittest.main()
