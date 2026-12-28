"""Pictures in jobs: which ones a job gets, and that every model that works on it has really seen them."""
import json
import unittest

from app_helpers import wait_for
from picture_helpers import SMALL, PictureTest, png


def request(task, pictures, *touches):
    return "Starting.\n```baton-job\n" + json.dumps({"task": task, "touches": list(touches), "pictures": pictures}) + "\n```\n"


class PictureJobs(PictureTest):
    def with_grok_first(self):
        self.set_config(routes={"feature": {"use_for": "features", "first": "grok-4.7 medium", "backup": "sonnet medium", "cost": 3}},
                        default_route="feature", sensitive_route="feature")

    def blind_codex(self, *models):
        folder = self.tmp / "user" / ".codex"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "models_cache.json").write_text(json.dumps({"models": [{"slug": m, "input_modalities": ["text"]} for m in models]}))

    def pictures_of(self, state):
        return sorted(f.name for f in (self.home / "runs" / state["id"] / "pictures").iterdir())

    def test_a_request_names_pictures_of_its_own_chat_only(self):
        self.scenario(chat=["Hi."])
        self.open_app()
        other = self.show("Look", [png()])
        [theirs] = self.names(other)
        chat = self.show("And these", [png(2, 2), png(3, 3)])
        mine = self.names(chat)
        self.scenario(chat=["", "", request("match this", [theirs]) + request("x", ["../" + mine[0]]) + request("y", mine[0]) + request("z", mine[1:], "src/")],
                      codex=["sort:feature"], claude=["ok"])
        self.say("Do it", chat)
        self.until(chat, "report")
        self.assertEqual(len([m for m in self.messages(chat, "note") if "isn't in this chat" in m["text"]]), 3)
        self.assertEqual(self.pictures_of(self.state()), mine[1:])
        self.assertEqual(self.given(self.calls("claude")[0]), mine[1:])
        [sorter] = self.calls("codex")
        self.assertEqual(sorter["pictures"], [])
        self.assertIn("1 picture is attached to this task", sorter["prompt"])

    def test_a_held_request_keeps_its_pictures(self):
        self.scenario(chat=["Hi."], codex=["sort:feature"], claude=["ok"])
        self.open_app()
        chat = self.show("Look", [png()])
        names = self.names(chat)
        self.scenario(chat=["", request("one", [], "a") + request("two", names, "a")], codex=["sort:feature"], claude=["ok"])
        self.say("Both", chat)
        [held] = self.messages(chat, "held")
        self.until(chat, "report")
        self.post("chat/start", chat=chat, message=held["id"])
        self.until(chat, "report", 2)
        self.assertEqual([self.given(c) for c in self.calls("claude")], [[], names])

    def test_straight_to_baton_with_only_a_picture(self):
        self.scenario(codex=["sort:feature"], claude=["ok"])
        self.open_app()
        chat = self.show("", [png()], direct=True)
        [job] = self.messages(chat, "job")
        self.until(chat, "report")
        self.assertEqual(self.state()["task"], "The task is in the attached picture.")
        self.assertEqual(self.given(self.calls("claude")[0]), self.names(chat))
        self.assertEqual(self.get(f"job?id={job['job']}")["pictures"], self.names(chat))
        self.assertEqual(self.ask("GET", f"/api/picture?job={job['job']}&name={self.names(chat)[0]}")[0], 200)
        self.get(f"picture?job={job['job']}&name=state.json", 400)

    def test_a_handoff_gives_the_next_model_the_same_pictures(self):
        self.scenario(claude=[{"do": "limit_midway", "seconds": 1}], codex=["ok"])
        self.open_app()
        chat = self.show("feature: match this", [png(), SMALL["webp"]], direct=True)
        names = self.names(chat)
        wait_for(lambda: self.calls("claude"), what="the first worker")
        for left in (self.home / "chats" / chat).iterdir():
            left.unlink()  # the run has its own copies, so it doesn't need the chat's
        self.until(chat, "report")
        [first], [second] = self.calls("claude"), self.calls("codex")
        self.assertEqual((self.given(first), self.given(second)), (names, names))
        where = self.home / "runs" / self.state()["id"] / "pictures"
        for part in (second["prompt"].split("TAKING OVER")):  # listed for the worker, and again in the handoff note
            self.assertIn(f"- {where / names[0]}", part)
        self.assertIn(f"- {where / names[1]}", (where.parent / "handoff.md").read_text())

    def test_a_retry_in_the_same_session_does_not_send_them_twice(self):
        self.scenario(claude=["checks_fail", "error", "ok"])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        job = self.messages(chat, "job")[0]["job"]
        self.until(chat, "report")
        self.post("job/retry", job=job)
        self.until(chat, "report", 2)
        self.assertEqual([self.given(c) for c in self.calls("claude")], [self.names(chat), [], []])
        self.assertEqual(self.state()["status"], "done")

    def test_a_stopped_job_picked_up_again_has_them_already(self):
        self.scenario(claude=["hangs", "ok"])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        job = self.messages(chat, "job")[0]["job"]
        wait_for(lambda: (self.fake / "hanging").exists(), what="the worker")
        self.post("job/stop", job=job)
        self.until(chat, "report")
        self.post("job/retry", job=job)
        self.until(chat, "report", 2)
        self.assertEqual([self.given(c) for c in self.calls("claude")], [self.names(chat), []])
        self.assertIn("--resume", self.calls("claude")[1]["argv"])

    def test_an_answer_can_bring_pictures(self):
        self.scenario(claude=["needs_decision", "ok"], chat=["Good."])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        job = self.messages(chat, "job")[0]["job"]
        self.until(chat, "report")
        first = self.names(chat)
        ticket = self.upload(png(5, 5), job=job)
        self.assertIn("isn't for this chat", self.post("chat/send", 400, chat=chat, text="x", pictures=[ticket])["error"])
        self.post("job/answer", 400, job=job, text="")
        self.post("job/answer", job=job, text="", pictures=[ticket])
        self.until(chat, "report", 2)
        both = self.names(chat)
        self.assertEqual((len(both), both[:1]), (2, first))
        call = self.calls("claude")[1]
        self.assertEqual(self.given(call), both[1:])
        self.assertIn("--resume", call["argv"])
        self.assertIn("The answer is in the attached pictures", call["prompt"])
        self.assertEqual(self.pictures_of(self.state()), sorted(both))
        self.say("Thanks", chat)
        self.assertEqual(self.given(self.calls("chat")[0]), both)

    def test_an_answer_to_a_job_from_outside_brings_them_too(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.open_app()
        run_id = self.start_outside()
        self.ended(run_id)
        self.post("job/answer", job=run_id, text="Like this", pictures=[self.upload(png(), job=run_id)])
        self.assertEqual(self.ended(run_id)["status"], "done")
        self.assertEqual(self.given(self.calls("claude")[1]), self.pictures_of(self.state()))
        self.assertEqual(list((self.home / "chats" / "waiting").iterdir()), [])

    def test_a_model_that_cannot_see_is_skipped_and_the_report_says_so(self):
        self.blind_codex("gpt-6.2-sol")
        self.scenario(claude=["ok"])
        self.open_app()
        chat = self.show("small: match this", [png()], direct=True)
        [report] = self.until(chat, "report")
        self.assertIn("gpt-6.2-sol can't see pictures, so it was skipped for this job", report["text"])
        self.assertEqual(([a["model"] for a in self.state()["attempts"]], self.calls("codex")), (["sonnet"], []))
        self.until(self.say("small: no picture", direct=True), "report")  # and only for a job that has some
        self.assertEqual(len(self.calls("codex")), 1)

    def test_a_backup_that_cannot_see_never_takes_over(self):
        self.blind_codex("gpt-6.2-sol")
        self.scenario(claude=["limit_midway"])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        [report] = self.until(chat, "report")
        self.assertEqual((report["status"], self.calls("codex")), ("limit_stopped", []))
        self.assertIn("gpt-6.2-sol can't see pictures", report["text"])
        self.assertNotIn("handover", self.get(f"job?id={report['job']}")["can"])

    def test_a_worker_that_says_it_cannot_see_hands_over_and_nothing_it_said_counts(self):
        self.scenario(claude=["cant_see"], codex=["ok"])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        [report] = self.until(chat, "report")
        self.assertEqual(report["status"], "done")
        self.assertIn("sonnet couldn't see this job's pictures", report["text"])
        self.assertEqual([a["outcome"] for a in self.state()["attempts"]], ["cant_see", "done"])
        self.assertIn("which couldn't see the pictures", self.get(f"job?id={report['job']}")["switched"])

    def test_when_nobody_can_see_it_stops_and_a_retry_starts_over(self):
        self.scenario(claude=["cant_see", "ok"], codex=["cant_see"])
        self.open_app()
        chat = self.show("feature: match this", [png()], direct=True)
        [report] = self.until(chat, "report")
        self.assertEqual(report["status"], "error")
        self.assertIn("no other model on this route can take it now", report["text"])
        self.scenario(claude=["ok"], codex=["ok"])
        self.post("job/retry", job=report["job"])
        self.until(chat, "report", 2)
        last = self.calls()[-1]
        self.assertEqual((self.state()["status"], self.given(last)), ("done", self.names(chat)))
        self.assertFalse({"--resume", "resume"} & set(last["argv"]))

    def test_grok_counts_only_when_it_opened_every_picture(self):
        self.with_grok_first()
        self.scenario(grok=["ok"], claude=["ok"])
        self.open_app()
        chat = self.show("feature: match this", [png(), png(2, 2)], direct=True)
        [report] = self.until(chat, "report")
        self.assertEqual((report["status"], self.state()["attempts"][0]["pictures_seen"], self.calls("claude")), ("done", self.names(chat), []))
        for step in ({"do": "ok", "opens": 1}, {"do": "ok", "opens": 1, "no_edit": True}):  # one edits too early, the other never looks
            self.scenario(grok=[step], claude=["ok"])
            chat = self.show("feature: match this", [png(), png(2, 2)], direct=True)
            [report] = self.until(chat, "report")
            self.assertEqual([a["outcome"] for a in self.state()["attempts"]], ["cant_see", "done"], step)
            self.assertIn(self.names(chat)[1], self.state()["attempts"][0]["detail"])
            self.assertEqual(self.given(self.calls("claude")[-1]), self.names(chat))

    def test_from_the_command_line_a_bad_picture_starts_nothing(self):
        fake = self.tmp / "fake.png"
        fake.write_bytes(b"<svg/>")
        for path in (fake, self.tmp / "nowhere.png"):
            code, out = self.baton("run", "--picture", str(path), "feature: x")
            self.assertEqual(code, 2, out)
        self.assertEqual((self.runs(), self.calls()), ([], []))

    def test_a_job_without_pictures_is_told_nothing_about_them(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.baton("run", "feature: add a timer")
        self.baton("continue", "blue")
        for call in self.calls("claude"):
            self.assertNotIn("--input-format", call["argv"])
            self.assertNotRegex(call["prompt"].lower(), "picture")
        self.assertFalse({"pictures", "blind"} & set(self.state()))
        self.assertNotIn("Pictures", (self.runs()[-1] / "handoff.md").read_text())


del PictureTest
if __name__ == "__main__":
    unittest.main()
