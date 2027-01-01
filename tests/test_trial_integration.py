"""Exercise a documented trial from activation through automatic expiry offline."""
import json
import subprocess
from datetime import timedelta
from unittest import mock

from helpers import FAKES, LOCAL, LOCAL_MODEL, ROOT
from test_ollama_chat import ChatPage
from test_ollama_protocol import end, frame, read, stream
from test_ollama_workers import SHOW, calls, done
from test_trial import START
from test_trial_chat import ANSWER, ASK, DOC, HANDOFF, handoff, judge, result
from test_trial_shadow import PROPOSAL

from baton import config, engine, qwen_log, router, runs, tools, trial, update


class TrialIntegration(ChatPage):
    settings = {}

    def test_documented_trial_and_expiry(self):
        readme = (ROOT / "README.md").read_text().split("### SoKal opt-in", 1)[1]
        opt_in = json.loads(readme.split("```json\n", 1)[1].split("```", 1)[0])
        self.assertIsNone(json.loads((ROOT / "baton.example.json").read_text())["qwen_trial"])
        original_config = config.load(self.project)
        self.set_config(**opt_in)
        cfg = config.load(self.project)
        self.assertEqual(cfg["qwen_trial"], opt_in["qwen_trial"])
        self.assertEqual(config.trial_window(cfg["qwen_trial"]), (START, START + timedelta(days=30)))
        self.open_page()

        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        (self.project / "docs").mkdir()
        (self.project / DOC).write_text(
            "Release guide\nssh marina@coast.example.invalid\ncd /srv/sokal/web\n./deploy.sh\n")
        (self.project / "deploy.sh").write_text("#!/bin/sh\ntouch unexpected-execution\n")
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(claude=["Hosted job finished.", "Ordinary job finished."],
                      chat=["Takeover answer.", "Ordinary hosted answer."], review=[judge(), judge(HANDOFF), judge()])
        self.simulate(
            stream(frame(tool_calls=[read({"pattern": "deploy|ssh"}, name="search"),
                                     read({"path": DOC}, 1), read({"path": "deploy.sh"}, 2)]), end()),
            stream(frame(result()), end(prompt_eval_count=100, eval_count=45)),
        )

        target = "docs/intro.md"
        local_launches = []
        ollama_command = tools.ollama_command  # ChatPage uses its own offline chat transport.

        def offline_worker_or_shadow(model, settings, project=None, *args, **kwargs):
            command = ollama_command(model, settings, project, *args, **kwargs)
            local_launches.append("shadow" if project is None else "worker")
            steps = ([done(json.dumps(dict(PROPOSAL, route="hard")))] if project is None else
                     [calls(("edit_file", dict(path=target, old="", new="A clear introduction."))),
                      done("RESULT: finished")])
            fixture = self.fake / f"local-{len(local_launches)}.json"
            fixture.write_text(json.dumps([SHOW, *steps]))
            command[2:3] = [str(FAKES / "ollama.py"), str(fixture)]
            return command

        def dispatch(task, targets):
            choice = router.choose(task, cfg, "feature")
            self.assertFalse(choice["refuse"])
            choice.update(touches=targets, sorter_sensitive=False)
            self.assertEqual(engine.start(cfg, self.project, choice), 0)
            return self.state()

        def report():
            return self.page.state({})["plans"][-1]["trials"][0]

        with (mock.patch.dict("os.environ", self.env(), clear=True),
              mock.patch.object(trial, "now", return_value=START) as clock,
              mock.patch.object(tools, "ollama_command", side_effect=offline_worker_or_shadow) as local,
              mock.patch.object(runs, "_next", None),
              mock.patch.object(runs, "started_at", return_value="test process"),
              mock.patch("os.getcwd", return_value=str(self.project))):
            # Page chat also calls ollama_command before replacing the transport.
            local.side_effect = ollama_command
            chat = self.say(ASK)
            reply = self.ended(chat)[-1]
            self.assertEqual(reply["model"], LOCAL)
            self.assertEqual(qwen_log.read(self.project)["occurrences"], {})
            self.assertEqual(reply["text"], ANSWER + "\n\nSources: docs/release.md:2-4, deploy.sh:1-2")
            self.assertFalse((self.project / "unexpected-execution").exists())
            self.spawn.assert_not_called()
            self.assertEqual(self.runs(), [])

            self.simulate(stream(frame(result(None, [], "I could not verify the command.")), end()))
            takeover = self.say(ASK)
            self.assertEqual(self.ended(takeover)[-1]["text"], "Takeover answer.")
            event = self.page.chats.all[takeover]["messages"][0]["qwen_trial"]
            self.assertEqual((event["takeover"]["tool"], event["takeover"]["finished"]), ("codex", True))
            failure, = qwen_log.read(self.project)["occurrences"].values()
            self.assertEqual((failure["takeover"], failure["final_result"]), ("finished", "finished"))
            self.assertEqual(failure["baton_fingerprint"], update.RUNNING)
            self.assertEqual(failure["confirmed_model"], LOCAL_MODEL)
            self.assertIsNone(failure["ollama_version"])
            self.assertEqual(handoff(self.calls("chat")[-1])["grade"], event["judgment"])

            local.side_effect = offline_worker_or_shadow
            eligible = dispatch(f"Update the introduction in {target}", [target])
            self.assertEqual(eligible["attempts"][0]["tool"], "ollama")
            self.assertEqual(eligible["attempts"][0]["baton_fingerprint"], update.RUNNING)
            self.assertEqual((self.project / target).read_text(), "A clear introduction.")
            self.assertEqual(eligible["attempts"][0]["trial"]["judgment"]["total"], 9)
            excluded = dispatch("Change the pantry API", [])
            self.assertEqual(excluded["attempts"][0]["tool"], "claude")
            self.assertEqual(excluded["trial_exclusions"][0]["reason"], "no_files")
            for job in (eligible, excluded):
                shadow = job["trial_shadow"]
                self.assertEqual(shadow["actual"]["route"], job["route"])
                self.assertFalse(shadow["agreement"])
                self.assertIsNone(shadow["judgment"])
                self.assertNotIn("reviewer", shadow)
            self.assertCountEqual(local_launches, ["worker", "shadow", "shadow"])

            active = report()
            self.assertEqual(active["status"], "active")
            self.assertEqual({kind: row["judged"] for kind, row in active["tasks"].items()},
                             {"script_qa": 2, "docs": 1, "shadow_route": 0})
            self.assertEqual(active["tasks"]["shadow_route"]["compared"], 2)
            self.assertEqual(active["tasks"]["script_qa"]["average"], 9)
            self.assertEqual(active["tasks"]["script_qa"]["usable"], 1)
            self.assertEqual(active["tasks"]["script_qa"]["handoffs"], 1)
            self.assertEqual(active["tasks"]["script_qa"]["finished"], 2)
            self.assertGreater(active["reviews"]["output"], 0)
            self.assertIsNone(active["net"])

            clock.return_value = START + timedelta(days=30)
            ordinary = dispatch(f"Update the introduction in {target}", [target])
            self.assertEqual(ordinary["attempts"][0]["tool"], "claude")
            self.assertNotIn("trial", ordinary["attempts"][0])
            self.assertNotIn("trial_shadow", ordinary)
            reply = self.ended(self.say(ASK))[-1]
            self.assertEqual(reply["text"], "Ordinary hosted answer.")
            self.assertEqual(len(local_launches), 3)
            self.assertEqual(report()["status"], "expired")
            self.assertEqual(report()["tasks"], active["tasks"])
            for key in ("chat", "simple_chat", "routes", "review", "refuse"):
                self.assertEqual(cfg[key], original_config[key])
