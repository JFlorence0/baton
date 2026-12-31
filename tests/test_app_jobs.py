"""What you can do to a job in `baton app`: answer, stop, retry, hand over and dismiss."""
import argparse
import os
import subprocess
import unittest
from unittest import mock

from app_helpers import wait_for
from browser import CHROME_FLAGS
from test_chats import ChatTest, request
from test_dashboard import CHROME, NASTY, NASTY_ANSWER
from test_onward import Pretend, job, parts
from baton import app, chats, cli, config, engine


class JobTargets(Pretend):
    """Run the app's launch path with a captured argv and stop before worker dispatch."""
    def test_normal_and_held_to_run(self):
        self.says("Ready.")
        self.chat["keep"] = False
        paths = ["docs/First steps.md", "docs/--reviewed.md"]
        self.chats.said(self.chat, request("Rewrite the guide", *paths) + "\n" + request("--reviewed", *paths), "model", None)
        self.assertEqual(len(self.sent), 1)
        [held] = self.kinds("held")
        self.chats.yours(self.chat["project"], self.chat["id"], held["id"], "held")
        self.assertEqual(len(self.sent), 2)
        for argv in self.sent:
            args = cli.parser().parse_args(argv)
            self.assertEqual(args.touches, paths)
            self.assertFalse(args.reviewed)
            self.assertEqual(cli.parser().parse_args(cli.run_argv(args)).touches, paths)
        self.assertEqual(args.task, "--reviewed")
        args.route, args.no_balance = "small", True
        with mock.patch.object(engine, "drive") as drive:
            cli.cmd_run(args, self.project, config.load(self.project))
        run = drive.call_args.args[0]
        run.save()
        self.assertEqual(self.state()["touches"], paths)

    def test_invalid_declarations_cannot_inject_options_or_disappear(self):
        for raw in ('"--reviewed"', '{}', '[1]', '["/outside"]', '["../bad"]', '["--route"]', '["docs/*"]', '['):
            with self.subTest(raw=raw), self.assertRaises(argparse.ArgumentTypeError):
                cli.touches(raw)
        self.says(request("Edit README.md", "--reviewed", "--route", "hard"))
        [argv] = self.sent
        args = cli.parser().parse_args(argv)
        self.assertIsNone(args.touches)
        self.assertIsNone(cli.parser().parse_args(cli.run_argv(args)).touches)
        self.assertFalse(args.reviewed or args.route)


class MarkPartDone(Pretend):
    def setUp(self):
        super().setUp()
        self.page = app.App.__new__(app.App)
        self.page.chats, self.page.watch = self.chats, self.watch
        self.page.settings = {"project": str(self.project.resolve()), "seen": {"since": 0, "jobs": {}}}

    def act(self, action, **body):
        return self.page.act("api/" + action, dict(project=self.page.project, **body))

    def test_dismissed_failure_can_complete_the_exact_part_and_unblock_its_dependents(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]))
        with mock.patch.object(chats.time, "time", side_effect=lambda: self.now):
            first = self.ends("a", "not_finished")
        with self.assertRaises(chats.No):
            self.act("job/mark-part-done", job=first)
        failed = self.ends("a", "checks_failed", tests=[{"command": "python3 -m unittest test_example", "failed": True, "before_edits": False,
                                                        "found": {"failed": 1, "names": ["test_example.test_one"]}}])
        self.assertEqual(self.started(), ["a", "a"])
        self.assertEqual(self.page.job({"id": failed})["card"]["job_part"], {"key": "1/p1", "done": False})
        self.act("job/dismiss", job=failed)
        before = self.page.job({"id": failed})
        state = self.home / "runs" / failed / "state.json"
        saved = state.read_bytes()
        self.assertTrue(before["dismissed"])
        self.assertEqual(before["card"]["tests"]["names"], ["test_example.test_one"])
        self.assertEqual(before["card"]["job_part"], {"key": "1/p1", "done": False})
        self.assertEqual(self.page.chat({"id": self.chat["id"]})["parts"]["parts"][0]["mark_done_jobs"], [failed])
        with self.assertRaises(chats.No):
            self.act("job/mark-part-done", job=first)
        for _ in range(2):
            self.act("job/mark-part-done", job=failed, chat="elsewhere", part="1/p3")
        after = self.page.job({"id": failed})
        self.assertEqual(after["card"].pop("job_part"), {"key": "1/p1", "done": True})
        before["card"].pop("job_part")
        self.assertEqual(after, before)
        self.assertEqual(state.read_bytes(), saved)
        self.assertEqual(self.shown()["a"], ("done", "ticked by you"))
        self.assertEqual(self.shown()["c"], ("open", ""))
        self.tick()
        self.assertEqual(self.started(), ["a", "a", "b"])
        self.act("chat/part", chat=self.chat["id"], part="1/p1", do="untick")
        self.assertEqual(self.shown()["a"], ("open", "unticked by you"))
        self.assertFalse(self.page.job({"id": failed})["card"]["job_part"]["done"])

    def test_rejects_ineligible_jobs_and_preserves_migration_confirmation(self):
        self.says(parts("schema", "a", "b") + job("schema") + job("a", after=["schema"], needs_migration=False)
                  + job("b", after=["a"]) + request("unlinked", "other/"))
        unlinked = self.ends("unlinked", "not_finished", provider_blocked=True)
        schema = self.ends("schema", migrations=[{"file": "db/2.sql", "command": "make migrate"}])
        self.begins("a")
        for invalid in (schema, unlinked, self.job_of("a")):
            self.assertIsNone(self.page.job({"id": invalid})["card"]["job_part"])
            with self.assertRaises(chats.No):
                self.act("job/mark-part-done", job=invalid)
        self.fails("a")
        failed = self.job_of("a")
        self.page.settings["project"] = str(self.tmp)
        with self.assertRaises(chats.No):
            self.act("job/mark-part-done", job=failed)
        self.page.settings["project"] = self.chat["project"]
        self.act("job/mark-part-done", job=failed)
        self.tick()
        [migration] = self.kinds("migration")
        self.assertFalse(migration.get("done"))
        self.assertEqual(self.why("b"), "waits until you've run the migration of “schema”")
        self.act("chat/migrated", chat=self.chat["id"], message=migration["id"])
        self.tick()
        self.assertEqual(self.started()[-1], "b")
        self.act("chat/part", chat=self.chat["id"], part="1/p2", do="remove")
        with self.assertRaises(chats.No):
            self.act("job/mark-part-done", job=failed)


class JobButtons(ChatTest):
    def started(self, task="feature: add a timer"):
        """A job sent straight from a chat: (its chat, its id)."""
        chat = self.say(task, direct=True)
        return chat, self.messages(chat, "job")[0]["job"]

    def hanging(self):
        return wait_for(lambda: (self.fake / "hanging").exists() and (self.fake / "hanging").read_text().split(), what="the worker")

    def gone(self, pids):
        for pid in pids:
            with self.assertRaises(OSError):
                os.kill(int(pid), 0)

    def test_an_answer_carries_on_in_the_same_session(self):
        self.scenario(claude=["needs_decision", "ok"], chat=["Good."])
        self.open_app()
        chat, job = self.started()
        [asked] = self.until(chat, "report")
        d = self.get(f"job?id={job}")
        self.assertEqual((asked["status"], d["can"]), ("needs_decision", ["answer", "stronger", "handover", "dismiss"]))
        self.assertIn("Which colour", d["question"])
        self.post("job/retry", 400, job=job)
        self.post("job/answer", 400, job=job, text="  ")
        self.post("job/answer", job=job, text="--blue; $(touch x)")
        self.assertEqual([r["status"] for r in self.until(chat, "report", 2)], ["needs_decision", "done"])
        call = self.calls("claude")[-1]
        self.assertIn("The user's decision: --blue; $(touch x)", call["prompt"])
        self.assertIn("--resume", call["argv"])
        self.assertEqual(self.messages(chat, "note")[0]["text"], "You answered “add a timer”: --blue; $(touch x)")
        self.assertIn("answer", [e["kind"] for e in self.get(f"job?id={job}")["events"]])
        self.say("Which colour is it?", chat)
        self.assertIn(f"--blue; $(touch x) (job {job})", self.calls("chat")[0]["prompt"])

    def test_stop_ends_the_worker_and_retry_picks_it_up(self):
        self.scenario(claude=["hangs", "ok"])
        self.open_app()
        chat, job = self.started()
        pids = self.hanging()
        self.post("job/stop", job=job)
        self.gone(pids)
        self.assertEqual(self.until(chat, "report")[0]["status"], "stopped")
        self.assertNotIn("dismiss", self.get(f"job?id={job}")["can"])
        self.post("job/stop", 400, job=job)
        self.post("job/retry", job=job)
        self.assertEqual(self.until(chat, "report", 2)[1]["status"], "done")
        self.assertIn("--resume", self.calls("claude")[1]["argv"])

    def test_handing_over_a_running_job_stops_its_worker_first(self):
        self.scenario(claude=["hangs"], codex=["ok"])
        self.open_app()
        chat, job = self.started()
        pids = self.hanging()
        self.assertEqual(self.get(f"job?id={job}")["next"], "gpt-6.2-sol medium")
        self.post("job/handover", job=job)
        self.gone(pids)
        self.assertEqual([r["status"] for r in self.until(chat, "report")], ["done"])  # stopping on the way isn't news
        self.assertEqual([a["model"] for a in self.saved(job)["attempts"]], ["sonnet", "gpt-6.2-sol"])
        self.assertIn("handed “add a timer” to gpt-6.2-sol medium", self.messages(chat, "note")[0]["text"])

    def test_a_job_still_choosing_its_route_can_be_stopped(self):
        self.scenario(codex=["slow"], claude=["slow"])
        self.open_app()
        chat = self.say("add a timer", direct=True)
        job = self.messages(chat, "job")[0]["job"]
        self.assertEqual(self.get("state")["chats"][0]["jobs"][0]["status"], "starting")
        self.post("job/stop", job=job)
        self.assertIn("Stopped before it started", self.until(chat, "note")[0]["text"])
        self.assertEqual((self.runs(), self.messages(chat, "job")), ([], []))

    def test_dismiss_and_a_pick_up_that_fails_says_why(self):
        self.scenario(claude=["error"])
        self.open_app()
        run_id = self.start_outside()  # a job from elsewhere has the same buttons, and no chat to report to
        self.ended(run_id)
        wait_for(lambda: self.get(f"job?id={run_id}")["status"] == "error", what="the error")
        good = (self.project / ".baton.json").read_text()
        self.set_config(default_route="nope")
        self.assertIn("default_route", self.post("job/retry", 400, job=run_id)["error"])
        (self.project / ".baton.json").write_text(good)
        self.post("job/dismiss", job=run_id)
        self.assertTrue(self.saved(run_id)["dismissed"])
        self.post("job/dismiss", 400, job=run_id)
        self.assertEqual(self.get("state")["projects"][0]["needs"], 0)

    def test_no_button_reaches_another_projects_job(self):
        self.scenario(claude=["hangs"])
        planner = self.other_project()
        run_id = self.start_outside(cwd=planner)
        self.hanging()
        self.open_app()
        self.post("project", path=str(self.project.resolve()))
        for what in ("stop", "answer", "retry", "handover", "dismiss"):
            self.assertIn("isn't in this project", self.post("job/" + what, 400, job=run_id, text="x")["error"], what)
        self.assertEqual(self.saved(run_id)["status"], "running")

    def test_the_dashboard_has_its_tab(self):
        self.scenario(claude=["ok"])
        self.open_app()
        self.until(self.started()[0], "report")
        status, headers, html = self.ask("GET", "/dashboard")
        self.assertEqual((status, headers["Content-Security-Policy"]), (200, "frame-ancestors 'self'"))
        self.assertIn("add a timer", html)


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class InABrowser(ChatTest):
    def seen(self, where):
        return subprocess.run([CHROME, *CHROME_FLAGS, f"--user-data-dir={self.tmp / 'chrome'}", "--virtual-time-budget=4000",
                               "--dump-dom", self.link(where)], capture_output=True, text=True, timeout=60).stdout

    def test_hostile_text_shows_as_text_in_a_chat_and_a_job(self):
        self.scenario(chat=[NASTY_ANSWER + "\n" + request(NASTY)], codex=["sort:feature"], claude=[{"do": "ok", "answer": NASTY_ANSWER}])
        self.open_app()
        chat = self.say(NASTY)
        [report] = self.until(chat, "report")
        for where in (f"chat/{chat}", f"job/{report['job']}"):
            page = self.seen(where)
            body = page[page.index("<body"):page.rindex("<script")]
            body = body.replace('<img src="/logo/baton-logo-light-slate.svg" alt="">', "", 1)  # the page's own
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body, where)
            self.assertIn("&lt;b onclick=", body, where)
            for made in ("<img", "<script", "<b onclick"):
                self.assertNotIn(made, body, where)

    def test_a_running_job_shows_a_live_dot_on_the_job_and_its_project(self):
        self.scenario(claude=["hangs"])
        self.start_outside("feature: add a timer")
        self.open_app()
        wait_for(lambda: any(p["running"] for p in self.get("state")["projects"]))
        self.assertEqual([p["running"] for p in self.get("state")["projects"]], [1])
        page = self.seen("")
        picker, jobs = page[page.index('id="pick-dots"'):], page[page.index('id="list"'):]
        for part in (picker[:picker.index("</button>")], jobs[:jobs.index('id="notify"')]):
            self.assertIn('class="dot live"', part)
            self.assertNotIn('class="dot asks"', part)


del ChatTest
if __name__ == "__main__":
    unittest.main()
