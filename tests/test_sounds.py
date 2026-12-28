"""The sounds and notifications of `baton app`, with a pretend player: what makes one, what doesn't, and the settings."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from app_helpers import wait_for
from helpers import ROOT, BatonTest
from test_chats import ChatTest, request

sys.path.insert(0, str(ROOT))
from baton import chats, runs, sounds, watch  # noqa: E402

NEEDS = ("needs_decision", "error", "not_finished", "checks_failed", "out_of_plans", "limit_stopped")


class Listening(BatonTest):
    """The part that notices, on made-up run folders and a clock the test moves."""
    def setUp(self):
        super().setUp()
        patched = mock.patch.dict(os.environ, {"BATON_HOME": str(self.home)})
        patched.start()
        self.addCleanup(patched.stop)
        ended = subprocess.Popen(["true"])
        ended.wait()
        self.nobody = ended.pid
        self.now, self.played, self.chosen = time.time(), [], dict(sounds.DEFAULTS)
        self.watch = watch.Watch()
        self.chats = chats.Chats(self.watch)
        self.listen()

    def listen(self):
        """What starting the app does."""
        self.bell = sounds.Bell(self.watch, self.chats, lambda: self.chosen, play=lambda *a: self.played.append(a), clock=lambda: self.now)

    def job(self, name, status="running", project="/work/bread", **more):
        folder = self.home / "runs" / name
        folder.mkdir(parents=True, exist_ok=True)
        state = dict({"id": name, "project": project, "task": f"task {name}", "route": "feature", "reason": "", "status": status, "pid": os.getpid(),
                      "attempts": [], "created": time.time(), "updated": runs.now()}, **more)
        (folder / "state.json").write_text(json.dumps(state))

    def background(self, name, code=None, log=""):
        """What `baton run --background` leaves when it ends before making a run."""
        folder = self.home / "jobs"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.log").write_text(log)
        (folder / f"{name}.who").write_text(json.dumps({"pid": self.nobody, "started": "x", "project": "/work/bread"}))
        if code is not None:
            (folder / f"{name}.exit").write_text(str(code))

    def chat(self, title, *names, starting=()):
        chat = {"id": f"c-{title}", "project": "/work/bread", "title": title, "created": 1, "updated": 1, "count": 0, "messages": [],
                "sessions": {}, "reported": {}, "busy": None, "first_back": 0}
        self.chats.all[chat["id"]] = chat
        for n in names:
            self.chats.add(chat, "job", job=n, task=f"task {n}", touches=[], flags=[], starting=n in starting)
        return chat

    def hear(self, seconds=5):
        """The sounds made in the next few seconds."""
        self.played.clear()
        for _ in range(seconds):
            self.bell.tick()
            self.now += 1
        return [name for name, _ in self.played]

    def test_each_way_a_job_ends_has_its_sound(self):
        for status, want in [("done", "Glass")] + [(s, "Funk") for s in NEEDS]:
            self.job(status)
            self.assertEqual(self.hear(), [], status)
            self.job(status, status)
            self.assertEqual(self.hear(), [want], status)
            self.assertEqual(self.hear(), [], status)  # once
        self.assertEqual(self.bell.news[0]["title"], "Job finished")
        self.assertEqual(set(NEEDS + ("done",)) - set(sounds.TITLES), set())

    def test_a_crash_needs_me_and_a_job_just_saving_its_end_does_not(self):
        self.job("a")
        self.job("b")
        self.hear()
        self.job("a", pid=self.nobody)
        self.assertEqual(self.hear(), ["Funk"])
        self.job("b", pid=self.nobody)
        self.bell.tick()
        self.job("b", "done", pid=self.nobody)
        self.assertEqual(self.hear(), ["Glass"])

    def test_a_job_that_never_started_needs_me_wherever_it_came_from(self):
        for name, code, title in (("r", 3, "A job was refused"), ("h", 5, "A job didn't start"), ("f", 2, "A job didn't start"), ("k", None, "A job didn't start")):
            self.background(name, code, "baton says why")
            self.assertEqual(self.hear(), ["Funk"], name)
            item = self.bell.news[-1]
            self.assertEqual((item["title"], item["job"], item["project"]), (title, None, "/work/bread"))
            self.assertEqual(item["body"], "baton says why\nStarted outside the app in bread")
        self.assertEqual(self.hear(), [])

    def test_what_makes_no_sound(self):
        self.job("stopped")
        self.job("ctrl-c")
        self.job("killed")
        self.job("dismissed")
        self.job("handed over", current="first")
        self.hear()
        self.job("stopped", "stopped")
        self.job("ctrl-c", "interrupted")
        (self.home / "runs" / "killed" / "stop").write_text("now")  # `baton stop` had to end it by force, and is about to save that
        self.job("killed", pid=self.nobody)
        self.job("dismissed", "error", dismissed=runs.now())
        self.job("handed over", current="backup")
        self.background("dry-run", 0)
        self.background("stopped-while-starting", 130)
        self.assertEqual((self.hear(), self.bell.news), ([], []))

    def test_a_job_the_page_is_moving_on_makes_no_sound_until_it_ends(self):
        self.job("a")
        self.hear()
        self.chats.moving.add("a")
        self.job("a", "error")
        self.assertEqual(self.hear(), [])
        self.job("a")
        self.chats.moving.clear()
        self.assertEqual(self.hear(), [])
        self.job("a", "done")
        self.assertEqual(self.hear(), ["Glass"])

    def test_dismissing_an_old_job_is_silent_and_one_that_ends_again_is_not(self):
        self.job("a", "needs_decision", updated="2026-01-02T03:04:05")
        self.listen()
        self.job("a", "needs_decision", updated="2026-01-02T03:04:05", dismissed=runs.now())
        self.assertEqual(self.hear(), [])
        self.job("a", "needs_decision", attempts=[{}])  # answered and asked again between two looks
        self.assertEqual(self.hear(), ["Funk"])

    def test_several_at_once_make_one_sound_and_needs_me_wins(self):
        for name in "abcd":
            self.job(name)
        self.hear()
        self.job("a", "done")
        self.bell.tick()
        self.now += 2
        self.job("b", "error")
        self.job("c", "done")
        self.assertEqual(self.hear(), ["Funk"])
        self.assertEqual(len(self.bell.news), 3)  # each still has its notification
        self.job("d", "done")
        self.assertEqual(self.hear(), ["Glass"])

    def test_what_ended_before_the_app_started_is_silent_and_what_ends_after_is_not(self):
        self.job("before", "done")
        self.job("crashed before", pid=self.nobody)
        self.job("on")
        self.background("refused before", 3)
        self.listen()
        self.assertEqual(self.hear(), [])
        self.job("turned up", "error", updated="2026-01-02T03:04:05")
        self.assertEqual(self.hear(), [])
        self.job("on", "done")
        self.assertEqual(self.hear(), ["Glass"])
        self.job("quick", "done")  # started and ended between two looks
        self.assertEqual(self.hear(), ["Glass"])
        self.listen()
        self.assertEqual(self.hear(), [])

    def test_off_is_silent_but_still_news(self):
        self.job("a")
        self.hear()
        self.chosen["on"] = False
        self.job("a", "done")
        self.assertEqual((self.hear(), self.bell.chime, len(self.bell.news)), ([], None, 1))

    def test_a_notification_says_its_chat_and_what_is_left(self):
        self.chat("Bread timer", "a", "b", "c", "d", starting=("d",))
        for name in "abc":
            self.job(name)
        self.job("x", project="/work/planner")
        self.hear()

        def body(name, status, **more):
            self.job(name, status, **more)
            self.hear()
            self.assertEqual(self.bell.news[-1]["job"], name)
            return self.bell.news[-1]["body"]
        self.assertEqual(body("a", "done"), "task a\nChat “Bread timer” in bread\n3 jobs still running in this chat")  # d is still choosing its route
        self.job("d")
        self.job("d", "stopped")
        self.assertEqual(body("b", "error"), "task b\nChat “Bread timer” in bread\n1 job still running in this chat")
        self.assertEqual(body("c", "done"), "task c\nChat “Bread timer” in bread\nNo other jobs in this chat are running")  # b still needs me
        self.job("c")
        self.job("b", "error", dismissed=runs.now())
        self.hear()
        self.assertEqual(body("c", "done", attempts=[{}]), "task c\nChat “Bread timer” in bread\nAll jobs in this chat are finished")
        self.assertEqual(body("x", "done", project="/work/planner"), "task x\nStarted outside the app in planner")
        numbers = [e["n"] for e in self.bell.news]
        self.assertEqual(numbers, sorted(set(numbers)))

    def test_a_refused_job_from_a_chat_names_the_chat(self):
        chat = self.chat("Photos", "r", starting=("r",))
        self.background("r", 3, "baton → refused: photos.")
        self.chats.tick()  # which takes the job out of the chat and puts the refusal in
        self.assertEqual(self.hear(), ["Funk"])
        item = self.bell.news[-1]
        self.assertEqual((item["title"], item["chat"], item["job"]), ("A job was refused", chat["id"], None))
        self.assertEqual(item["body"], "task r\nChat “Photos” in bread\nNo other jobs in this chat are running")


class Playing(unittest.TestCase):
    def test_a_missing_player_or_an_unknown_name_is_only_silence(self):
        with mock.patch.dict(os.environ, {"BATON_PLAYER": "/nowhere/afplay"}):
            sounds.play("Glass", 50)
        with mock.patch.object(sounds.subprocess, "Popen") as started, mock.patch.dict(os.environ, {"BATON_PLAYER": "/bin/echo"}):
            for name in ("../../etc/hosts", "/tmp/x.aiff", "glass", ""):
                sounds.play(name, 50)
            started.assert_not_called()

    def test_only_a_mac_plays_it_from_the_server(self):
        with mock.patch.dict(os.environ), mock.patch.object(sounds.sys, "platform", "linux"):
            os.environ.pop("BATON_PLAYER", None)
            self.assertIsNone(sounds.player())

    def test_damaged_settings_fall_back_to_the_defaults(self):
        self.assertEqual(sounds.settings(None), sounds.DEFAULTS)
        self.assertEqual(sounds.settings({"on": "no", "volume": 900, "done": "/tmp/x", "needs": "Ping"}), dict(sounds.DEFAULTS, needs="Ping"))
        self.assertEqual(sounds.settings({"volume": True, "done": ["Ping"]}), sounds.DEFAULTS)


class InTheApp(ChatTest):
    """The same, through the real server, real background runs of pretend workers, and a pretend player."""
    def heard(self):
        return [line.split("/")[-1].replace(".aiff", "") for line in self.played.read_text().splitlines()] if self.played.exists() else []

    def sound(self, count=1):
        return wait_for(lambda: len(self.heard()) >= count and self.heard(), what=f"{count} sounds")

    def quiet(self):
        time.sleep(4.5)
        return self.heard()

    def test_jobs_from_elsewhere_and_other_projects_are_heard(self):
        self.scenario(claude=["ok", "needs_decision"])
        planner = self.other_project()
        self.open_app()
        first = self.start_outside(cwd=planner)
        self.assertEqual(self.sound(), ["Glass"])
        self.assertEqual(self.played.read_text(), "-v 0.7 /System/Library/Sounds/Glass.aiff\n")
        second = self.start_outside()
        self.assertEqual(self.sound(2), ["Glass", "Funk"])
        news = wait_for(lambda: len(self.get("state")["news"]) == 2 and self.get("state")["news"], what="the news")
        self.assertEqual([(e["job"], e["title"], e["project"]) for e in news],
                         [(first, "Job finished", str(planner.resolve())), (second, "A job is waiting for you", str(self.project.resolve()))])

    def test_a_reply_is_heard_unless_it_starts_a_job(self):
        self.scenario(chat=["Hello.", "On it.\n" + request("add a timer"), "hangs", "error"], codex=["sort:feature"], claude=[{"do": "ok", "seconds": 4}])
        self.open_app()
        chat = self.say("Hi")
        self.assertEqual(self.sound(), ["Glass"])
        [item] = wait_for(lambda: self.get("state")["news"], what="the news")
        self.assertEqual((item["title"], item["body"], item["chat"], item["job"]), ("The chat replied", "Chat “Hi” in project", chat, None))
        self.say("Add a timer", chat)
        wait_for(self.workers, what="the worker")
        self.assertEqual(self.heard(), ["Glass"])
        self.sound(2)
        self.assertIn("All jobs in this chat are finished", wait_for(lambda: self.get("state")["news"][1:], what="the news")[0]["body"])
        self.say("Think", chat, settle=False)
        wait_for(lambda: (self.fake / "answering").exists(), what="the model")
        self.post("chat/stop", chat=chat)
        self.assertEqual(self.quiet(), ["Glass", "Glass"])  # you stopped that one
        self.say("Again", chat)
        self.assertEqual(self.sound(3)[-1], "Funk")

    def test_a_reply_whose_job_has_to_wait_needs_me(self):
        self.scenario(chat=["Two.\n" + request("one", "src/") + request("two", "src/a").join(("\n", ""))], codex=["sort:feature"], claude=["hangs"])
        self.open_app()
        self.say("Do both")
        self.assertEqual(self.sound(), ["Funk"])
        self.assertIn("1 job still running", wait_for(lambda: self.get("state")["news"], what="the news")[0]["body"])

    def test_a_refused_job_is_heard_once(self):
        self.scenario(chat=[request("publish the recipe photos")], codex=["judge:asks"])
        self.open_app()
        self.say("Publish the photos")
        self.assertEqual(self.sound(), ["Funk"])
        self.assertEqual(self.quiet(), ["Funk"])

    def test_stopping_and_handing_over_are_silent_and_the_end_is_not(self):
        self.scenario(claude=["hangs"], codex=[{"do": "ok", "seconds": 4}])
        self.open_app()
        chat = self.say("feature: add a timer", direct=True)
        job = self.messages(chat, "job")[0]["job"]
        wait_for(lambda: (self.fake / "hanging").exists(), what="the worker")
        self.post("job/stop", job=job)
        self.assertEqual(self.quiet(), [])
        self.post("job/handover", job=job)
        self.assertEqual(self.heard(), [])
        self.assertEqual(self.sound(), ["Glass"])

    def test_restarting_keeps_the_settings_and_plays_nothing_old(self):
        self.scenario(claude=["error", "hangs"])
        self.open_app()
        self.post("sounds", volume=25, needs="Submarine")
        for wrong in ({"done": "/tmp/x.aiff"}, {"done": "../Glass"}, {"needs": None}, {"volume": 101}, {"volume": "5"}, {"on": 1}):
            self.post("sounds", 400, **wrong)
        self.post("sounds/hear", 400, kind="/tmp/x.aiff")
        self.post("sounds/hear", kind="needs")
        wait_for(lambda: self.played.exists() and self.played.read_text(), what="the sound")
        self.assertEqual(self.played.read_text(), "-v 0.25 /System/Library/Sounds/Submarine.aiff\n")
        self.close_app()
        self.ended(self.start_outside())  # while it's closed
        going = self.start_outside()
        self.open_app()
        s = self.get("state")["sounds"]
        self.assertEqual({k: s[k] for k in sounds.DEFAULTS}, {"on": True, "volume": 25, "done": "Glass", "needs": "Submarine"})
        self.assertEqual((s["by"], self.quiet()), ("server", ["Submarine"]))
        self.baton("stop", going)
        self.assertEqual(self.quiet(), ["Submarine"])
        self.assertEqual(self.get("state")["news"], [])

    def test_a_job_does_not_notice_a_broken_player(self):
        self.player.unlink()
        self.scenario(claude=["ok"])
        self.open_app()
        run_id = self.start_outside()
        self.assertEqual(self.ended(run_id)["status"], "done")
        wait_for(lambda: self.get("state")["news"], what="the news")


del ChatTest
if __name__ == "__main__":
    unittest.main()
