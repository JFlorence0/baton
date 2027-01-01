"""Legacy S3 approval data has no effect on worker permissions or dispatch."""
import io
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from test_onward import Pretend, job, parts
from baton import app, cli, config, engine, prompts, runs, trial


TASK = "Upload img/cover.jpg to s3://example-bucket/public/"
OLD_SCOPE = {"files": ["img/cover.jpg"], "destination": "s3://example-bucket/public/"}


class UploadRules(Pretend):
    def test_old_run_keeps_worker_and_takeover_upload_restrictions(self):
        self.says(parts("picture") + job("picture"))
        number = self.run_as("picture", "running", approved_s3=OLD_SCOPE)
        run = runs.Run(self.home / "runs" / number)
        cfg = config.load(self.project)
        first, backup = (config.plan(cfg["routes"]["feature"][key], cfg) for key in ("first", "backup"))
        for text in (prompts.worker(run, first, cfg), prompts.takeover(run, backup, cfg, "First", "limit")):
            self.assertIn(prompts.EXTERNAL, text)
            self.assertNotIn("approved this S3 upload", text)
            self.assertNotIn(OLD_SCOPE["destination"], text)

    def test_cli_rejects_the_old_approval_option(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as rejected:
            cli.parser().parse_args(["run", "--reviewed", "--s3-approval=c1", TASK])
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("unrecognized arguments: --s3-approval=c1", stderr.getvalue())

    def test_saved_refusal_opens_and_reviewed_alone_dispatches_it(self):
        self.says("Ready.")
        self.chat["keep"] = False
        refused = self.chats.add(self.chat, "refused", task=TASK, flags=[], touches=[], text="Upload refused.",
                                 approved_s3=OLD_SCOPE, s3_refusal="m1")
        self.restart(tick=False)
        project = self.chat["project"]
        [card] = [m for m in self.chats.shown(project, self.chat["id"])["messages"] if m["kind"] == "refused"]
        self.assertEqual(card["text"], refused["text"])
        self.assertNotIn("approved_s3", card)
        self.assertNotIn("s3_refusal", card)
        self.assertNotIn("s3_offer", card)

        page = app.App.__new__(app.App)
        page.settings = {"project": project}
        page.chats = self.chats
        page.act("api/chat/override", {"project": project, "chat": self.chat["id"], "message": refused["id"]})
        self.assertEqual(self.sent, [["run", "--reviewed", "--", TASK]])

        parser = cli.parser()
        cfg = config.load(self.project)
        with redirect_stdout(io.StringIO()), mock.patch.object(engine, "start", return_value=0) as start:
            self.assertEqual(cli.cmd_run(parser.parse_args(["run", "--route", "small", TASK]), self.project, cfg), 3)
            start.assert_not_called()
            args = parser.parse_args(self.sent[0])
            args.route = "small"  # Avoid a model call while checking the real refusal gate.
            self.assertEqual(cli.cmd_run(args, self.project, cfg), 0)
        start.assert_called_once()
        self.assertNotIn("approved_s3", start.call_args.args[2])

    def test_queued_legacy_step_starts_with_its_usual_flags(self):
        self.says(parts("first", "picture") + job("first") + job("picture", after=["first"]))
        queued = self.step("picture")
        self.assertEqual(queued["state"], "waiting")
        queued["s3_refusal"] = "m1"
        self.chats.save(self.chat)
        self.restart()
        self.ends("first")
        self.assertEqual(self.started(), ["first", "picture"])
        self.assertEqual(self.sent[-1], ["run", "--keep-going", trial.touches_arg(["picture/"]), "--", "do picture"])
