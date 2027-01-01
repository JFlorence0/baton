import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import LOCAL, LOCAL_MODEL, OTHER_MODEL, ROOT
from test_ollama_chat import ChatPage, QUESTION
import test_ollama_protocol as protocol
from test_pilot import PilotTest

from baton import benchmark, config

ALIAS = "ollama:local default"
OVERRIDE = f"ollama:{OTHER_MODEL} default"


class LocalModelTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BATON_LOCAL_MODEL", None)

    def load(self, own=None):
        if own is not None:
            (self.project / ".baton.json").write_text(json.dumps(own))
        return config.load(self.project)

    def test_repository_routes_follow_the_shipped_model(self):
        cfg = config.load(ROOT)
        bulk = cfg["routes"]["bulk"]
        self.assertEqual(cfg["simple_chat"], LOCAL)
        self.assertEqual(bulk["first"], LOCAL)
        self.assertEqual(bulk["backup"], "gpt-6-luna medium")
        self.assertEqual(bulk["escalate"], "opus high")

    def test_benchmark_command_uses_override(self):
        os.environ.update(BATON_LOCAL_MODEL=OTHER_MODEL, BATON_HOME=str(self.project / "history"))
        cfg = self.load()
        with mock.patch.object(benchmark, "execute", wraps=benchmark.execute) as execute:
            report = benchmark.compare(cfg, [["cited", 1]], repeats=1)
        self.assertEqual(report["model"], OTHER_MODEL)
        self.assertTrue(all(row["completed"] for row in report["observations"]))
        self.assertEqual(execute.call_count, 2)
        for call in execute.call_args_list:
            command = call.args[0]
            self.assertEqual(command[5], OTHER_MODEL)
            self.assertEqual(json.loads(command[4]), config.local_settings(cfg, OTHER_MODEL))

    def test_defaults(self):
        cfg = self.load()
        self.assertEqual(config.local_model(cfg),
                         {"name": LOCAL_MODEL, "context": 32768, "thinking": "low", "timeout": 180})
        self.assertEqual(config.local_plan(cfg), f"ollama:{LOCAL_MODEL} default")
        self.assertEqual(config.local_settings(cfg, LOCAL_MODEL), {"context": 32768, "thinking": "low", "timeout": 180})
        self.assertEqual(config.plan(ALIAS, cfg), {"tool": "ollama", "model": LOCAL_MODEL, "effort": "default"})

    def test_project_replaces_only_the_keys_it_names(self):
        cfg = self.load({"local_model": {"context": 16384}})
        self.assertEqual(config.local_model(cfg),
                         {"name": LOCAL_MODEL, "context": 16384, "thinking": "low", "timeout": 180})

    def test_environment_beats_both_files_for_the_name_only(self):
        os.environ["BATON_LOCAL_MODEL"] = "other:7b"
        self.assertEqual(config.local_model(self.load())["name"], "other:7b")
        cfg = self.load({"local_model": {"name": "project:1b", "timeout": 60}, "simple_chat": ALIAS})
        self.assertEqual(config.local_model(cfg),
                         {"name": "other:7b", "context": 32768, "thinking": "low", "timeout": 60})
        self.assertEqual(cfg["simple_chat"], "ollama:other:7b default")

    def test_empty_environment_value_is_unset(self):
        os.environ["BATON_LOCAL_MODEL"] = ""
        self.assertEqual(config.local_model(self.load())["name"], LOCAL_MODEL)

    def test_invalid_environment_value_names_the_variable(self):
        for value in ("local", "two words", "a..b", "a" * 129, " "):
            with self.subTest(value=value):
                os.environ["BATON_LOCAL_MODEL"] = value
                with self.assertRaisesRegex(config.ConfigError, "BATON_LOCAL_MODEL"):
                    self.load()

    def test_bad_settings_are_refused(self):
        bad = {"name": ("local", "two words", "a..b", "a" * 129, "", None, 5),
               "context": (8191, 1048577, 32768.0, "32768", True, None),
               "timeout": (0, 901, 1.5, "60", True, None),
               "thinking": ("Low", "very low", "", 1, 0, [])}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(config.ConfigError, f"local_model '{key}'"):
                        self.load({"local_model": {key: value}, "simple_chat": ALIAS})

    def test_unknown_keys_and_non_objects_are_refused(self):
        with self.assertRaisesRegex(config.ConfigError, "'temperature' isn't a setting"):
            self.load({"local_model": {"temperature": 1}})
        for value in (None, "other:7b", []):
            with self.subTest(value=value):
                with self.assertRaisesRegex(config.ConfigError, "'local_model' should be an object"):
                    self.load({"local_model": value})

    def test_the_limits_and_each_kind_of_thinking_are_accepted(self):
        for own in ({"context": 8192, "timeout": 1}, {"context": 1048576, "timeout": 900},
                    {"thinking": None}, {"thinking": True}, {"thinking": False}, {"thinking": "high"}):
            with self.subTest(own=own):
                local = config.local_model(self.load({"local_model": own}))
                self.assertEqual({key: local[key] for key in own}, own)

    def test_alias_becomes_the_real_name_in_every_slot(self):
        route = {"use_for": "anything", "cost": 1}
        cfg = self.load({"local_model": {"name": "other:7b"}, "default_route": "small", "sensitive_route": "hard",
                         "routes": {"hard": dict(route, first=ALIAS, backup="sonnet low", escalate=ALIAS),
                                    "small": dict(route, first="sonnet low", backup=ALIAS),
                                    "bulk": dict(route, first="sonnet low", backup="haiku low", third=ALIAS)},
                         "chat": {"first": ALIAS, "backup": ALIAS},
                         "simple_chat": ALIAS})
        real = "ollama:other:7b default"
        routes = cfg["routes"]
        for got in (routes["hard"]["first"], routes["hard"]["escalate"], routes["small"]["backup"],
                    routes["bulk"]["third"], cfg["chat"]["first"], cfg["chat"]["backup"], cfg["simple_chat"]):
            self.assertEqual(got, real)

    def test_alias_with_extra_spaces_is_rewritten_too(self):
        cfg = self.load({"simple_chat": "  ollama:local   default "})
        self.assertEqual(cfg["simple_chat"], f"ollama:{LOCAL_MODEL} default")

    def test_a_non_object_in_the_shipped_file_is_a_config_error(self):
        shipped = json.loads(config.EXAMPLE.read_text())
        example = self.project / "example.json"
        pairs = [["name", "other:7b"], ["context", 8192], ["thinking", None], ["timeout", 60]]
        for value in (42, pairs):
            for own, env in ((None, ""), ({}, ""), (None, "other:7b")):
                with self.subTest(value=value, own=own, env=env):
                    example.write_text(json.dumps(dict(shipped, local_model=value)))
                    (self.project / ".baton.json").unlink(missing_ok=True)
                    os.environ["BATON_LOCAL_MODEL"] = env
                    with mock.patch.object(config, "EXAMPLE", example):
                        with self.assertRaisesRegex(config.ConfigError, "'local_model' should be an object"):
                            self.load(own)

    def test_another_tag_gets_no_thinking(self):
        cfg = self.load()
        self.assertEqual(config.local_settings(cfg, "other:7b"), {"context": 32768, "thinking": None, "timeout": 180})


class LocalTrial(PilotTest):
    def test_trial_job_uses_override(self):
        os.environ["BATON_LOCAL_MODEL"] = OTHER_MODEL
        self.graded()
        with mock.patch.object(protocol, "MODEL", OTHER_MODEL):
            self.assertEqual(self.job(), 0)
        attempt, = self.state()["attempts"]
        self.assertEqual((attempt["model"], attempt["model_id"]), (OTHER_MODEL, OTHER_MODEL))
        self.assertEqual(attempt["trial"]["model"], OVERRIDE)


class LocalQuestion(ChatPage):
    settings = {"simple_chat": ALIAS}

    def env(self):
        return dict(super().env(), BATON_LOCAL_MODEL=OTHER_MODEL)

    def test_standalone_question_uses_override(self):
        with mock.patch.object(protocol, "MODEL", OTHER_MODEL):
            trace = self.simulate(protocol.stream(protocol.frame("A projection algorithm."), protocol.end()))
        answer = self.ended(self.say(QUESTION))[-1]
        self.assertEqual(answer["model"], OVERRIDE)
        show, request = self.requests(trace)
        self.assertEqual((show["model"], request["model"]), (OTHER_MODEL, OTHER_MODEL))


if __name__ == "__main__":
    unittest.main()
