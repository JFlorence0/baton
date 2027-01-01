"""Refusal card to worker prompt. All chat dispatches and workers are fakes."""
import json
import os
from unittest import mock

from test_onward import Pretend, block, job, parts
from baton import app, chats, cli, config, engine, prompts, runs, uploads


DEST = "s3://example-bucket/public/"
FILES = ["img/a.jpg", "img/b photo.png"]
TASK = f'Upload img/a.jpg and "img/b photo.png" to {DEST} and then deploy.'
SCOPE = {"files": FILES, "destination": DEST}
APPROVED = "explicitly approved this S3 upload"


class UploadApproval(Pretend):
    def setUp(self):
        super().setUp()
        self.cfg = config.load(self.project)
        self.page = app.App.__new__(app.App)
        self.page.settings = {"project": str(self.project.resolve())}
        self.page.chats = self.chats

    def refuse(self, keep=False, flags=()):
        if keep:
            self.says(parts("pictures", "later") + block("job", part="pictures", task=TASK, touches=["img/"])
                      + job("later", after=["pictures"]))
            self.turned_away("pictures", 3, "refused")
        else:
            self.says("Ready.")
            self.chat["keep"] = False
            self.chats.launch(self.chat, TASK, ["extra.jpg"], flags)
            self.chats.turned_away(self.chat, self.kinds("job")[0], 3, "refused: upload other.txt to s3://elsewhere/")
        self.refused = self.kinds("refused")[0]
        return next(m for m in self.chats.shown(self.chat["project"], "c1")["messages"] if m["kind"] == "refused")

    def override(self, **more):
        self.page.act("api/chat/override", dict(project=self.chat["project"], chat="c1", message=self.refused["id"], **more))

    def dispatch(self):
        # Use the same job number as jobs.spawn and round-trip through background forwarding.
        sent = self.kinds("job")[-1]
        args = cli.parser().parse_args(self.sent[-1])
        args.no_balance, args.route = True, "small"
        args = cli.parser().parse_args(cli.run_argv(args))
        with (mock.patch.dict(os.environ, BATON_RUN_ID=sent["job"]), mock.patch.object(engine, "drive") as drive,
              mock.patch.object(cli.router, "sort", side_effect=AssertionError("unexpected model call"))):
            cli.cmd_run(args, self.project.resolve(), self.cfg)
        run, _, prompt = drive.call_args.args
        run.save()
        return runs.Run(run.dir), prompt

    def test_selection_reaches_only_this_job_and_its_handoff(self):
        card = self.refuse()
        self.assertEqual(card["s3_offer"], SCOPE)
        self.assertNotIn("approved_s3", card)
        self.assertNotIn("--reviewed", self.sent[0])
        selected = dict(SCOPE, files=FILES[:1])
        self.override(approve_s3=selected)
        with self.assertRaises(chats.No):
            self.override(approve_s3=selected)
        run, first = self.dispatch()
        self.assertEqual(run.state["approved_s3"], selected)
        backup = config.plan(self.cfg["routes"]["small"]["backup"], self.cfg)
        second = prompts.takeover(run, backup, self.cfg, "First", "limit")
        for prompt in (first, second):
            self.assertIn(APPROVED, prompt)
            self.assertIn(json.dumps(selected), prompt)
            self.assertNotIn(prompts.EXTERNAL, prompt)
            for rule in ("Never deploy", "ACLs", "any other upload", "MISSING:", "credentials", "actual blocker"):
                self.assertIn(rule, prompt)
        self.assertIn("sandbox has no network", first)
        self.assertIn("Anything else is denied", second)
        run.state["plan_only"] = True
        self.assertNotIn(APPROVED, prompts.worker(run, backup, self.cfg))
        self.chats.launch(self.chat, TASK)
        self.assertIsNone(cli.parser().parse_args(self.sent[-1]).s3_approval)

    def test_only_named_files_and_destination_before_consuming_the_click(self):
        self.refuse()
        for bad in (True, "yes", {}, dict(SCOPE, files=[]), dict(SCOPE, files=["extra.jpg"]),
                    dict(SCOPE, files=["img/*"]), dict(SCOPE, destination="s3://elsewhere/"), dict(SCOPE, acl="public")):
            with self.subTest(bad=bad), self.assertRaises(chats.No):
                self.override(approve_s3=bad)
        self.assertNotIn("done", self.refused)
        self.assertEqual(len(self.sent), 1)
        self.override()
        self.assertIn("--reviewed", self.sent[-1])
        run, prompt = self.dispatch()
        self.assertNotIn("approved_s3", run.state)
        self.assertIn(prompts.EXTERNAL, prompt)
        self.assertNotIn(APPROVED, prompt)

    def test_chat_cannot_supply_approval_or_choose_another_job(self):
        for extra in ({"approve_s3": SCOPE}, {"s3_refusal": "m1"}, {"flags": ["--s3-approval=c1"]}):
            self.assertIsNone(chats.vetted(dict(task=TASK, **extra))[0])
        self.refuse()
        self.override(approve_s3=SCOPE)
        sent = self.kinds("job")[0]
        for project, number, task in ((self.tmp, sent["job"], TASK), (self.project, "other", TASK),
                                      (self.project, sent["job"], TASK + " More.")):
            with self.assertRaises(config.ConfigError):
                uploads.for_job("c1", project.resolve(), number, task)
        for change in ({"reviewed": False}, {"repair": "r1"}, {"plan_only": True}):
            args = cli.parser().parse_args(self.sent[-1])
            vars(args).update(change)
            with self.assertRaises(config.ConfigError):
                cli.cmd_run(args, self.project, self.cfg)

    def test_ordinary_refusal_switched_to_keep_going(self):
        self.refuse()
        self.onward.switch(self.chat, True)
        self.override(approve_s3=SCOPE)
        self.tick()
        self.assertTrue(cli.parser().parse_args(self.sent[-1]).keep_going)
        self.assertIn(APPROVED, self.dispatch()[1])

    def test_ordinary_approval_survives_a_hold_before_the_run(self):
        self.refuse()
        self.refused["flags"].append("--reviewed")  # a card saved by an older app
        self.override(approve_s3=SCOPE)
        self.chats.turned_away(self.chat, self.kinds("job")[0], 5, "balance hold")
        held = self.kinds("held")[0]
        with self.assertRaises(chats.No):
            self.chats.yours(self.chat["project"], "c1", held["id"], "held", approve_s3=SCOPE)
        self.chats.yours(self.chat["project"], "c1", held["id"], "held")
        self.assertEqual(self.sent[-1].count("--reviewed"), 1)
        self.assertIn(APPROVED, self.dispatch()[1])

    def test_keep_going_balance_hold_restart_and_next_part(self):
        self.refuse(keep=True)
        self.override(approve_s3=SCOPE)
        self.restart()
        self.turned_away("pictures", 5, "balance hold")
        self.assertIn("--no-balance", self.sent[-1])
        self.assertIn(APPROVED, self.dispatch()[1])
        self.ends("pictures")
        later = cli.parser().parse_args(self.sent[-1])
        self.assertEqual(later.task, "do later")
        self.assertFalse(later.s3_approval or later.reviewed)

    def test_keep_going_repair_does_not_inherit(self):
        self.refuse(keep=True)
        self.override(approve_s3=SCOPE)
        self.tick()
        self.assertIn(APPROVED, self.dispatch()[1])
        failed = self.ends("pictures", "not_finished")
        repair = cli.parser().parse_args(self.sent[-1])
        self.assertEqual(repair.repair, failed)
        self.assertIsNone(repair.s3_approval)
        run, prompt = self.dispatch()
        self.assertNotIn("approved_s3", run.state)
        self.assertIn("ended with the earlier job", prompt)
        self.assertIn(prompts.EXTERNAL, prompt)
        self.assertNotIn(APPROVED, prompt)

    def test_keep_going_without_approval(self):
        self.refuse(keep=True)
        self.override()
        self.tick()
        self.assertIn("--reviewed", self.sent[-1])
        self.assertIn(prompts.EXTERNAL, self.dispatch()[1])

    def test_missing_network_is_reported_without_a_new_unapproved_attempt(self):
        self.refuse(keep=True)
        self.override(approve_s3=SCOPE)
        self.tick()
        run, prompt = self.dispatch()
        run.live = None
        blocked = dict(outcome="missing", detail="network unavailable", missing=["network unavailable"])
        with (mock.patch.object(engine.workers, "attempt", return_value=blocked),
              mock.patch.object(engine.trial, "start_shadow"), mock.patch.object(engine, "finish") as finish):
            engine.drive_on(run, self.cfg, prompt, False, mock.Mock(), mock.Mock())
        _, status, message = finish.call_args.args
        self.assertIn("Baton allowed", message)
        self.assertIn("network unavailable", message)
        self.ends("pictures", status, approved_s3=SCOPE, message=message, missing=blocked["missing"])
        self.assertEqual(self.states()["pictures"], "failed")
        self.assertEqual(len(self.sent), 2)

    def test_no_offer_for_planner_held_or_ambiguous_task(self):
        self.assertFalse(self.refuse(flags=["--plan-only"]).get("s3_offer"))
        with self.assertRaises(chats.No):
            self.override(approve_s3=SCOPE)
        self.override()
        self.assertNotIn(APPROVED, self.dispatch()[1])
        for task in ("deploy", "Upload to S3", f"Upload ../a.jpg to {DEST}", f"Upload img/* to {DEST}",
                     f"Upload img/a.jpg to {DEST}key,other.jpg", f"Upload img/a.jpg to {DEST}../other/",
                     f"Upload img/a.jpg to {DEST}*", f"Upload img/a.jpg to {DEST}?acl=public-read",
                     TASK + " Or s3://other/", "Upload img/a.jpg to a public bucket"):
            self.assertIsNone(uploads.offer(dict(kind="refused", task=task, flags=[])))
        self.assertIsNone(uploads.offer(dict(kind="held", task=TASK, flags=[])))

    def test_single_object_cannot_approve_a_second_source(self):
        key = DEST + "cover.jpg"
        message = dict(kind="refused", flags=[], task=f'Upload img/a.jpg to {key}. Leave "img/b photo.png" alone.')
        self.assertTrue(uploads.valid(message, dict(destination=key, files=FILES[:1])))
        self.assertFalse(uploads.valid(message, dict(destination=key, files=FILES)))
        self.assertFalse(uploads.valid(message, dict(destination=key, files=["cover.jpg"])))
