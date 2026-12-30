"""Saved command starts without an app server. A stand-in for npx prints its argv as JSON."""
import json
import os
import shlex
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import app, commands, keeper, runs, terminals  # noqa: E402
from baton.chats import No  # noqa: E402

CAPTURE = shlex.join([sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"])
SIMULATOR = CAPTURE + ' expo run:ios --no-install --device "$BATON_ARG_SIMULATOR"'


class Arguments(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, BATON_HOME=str(self.root / "home"), HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BATON_WORKER", None)
        self.page = app.App.__new__(app.App)  # just the normal request dispatch, no server or background work

    def save(self, name="Run simulator", command=SIMULATOR, **more):
        self.page.act("api/commands/save", dict(name=name, command=command, folder=str(self.root), **more))

    def start(self, name, **more):
        return self.page.act("api/terminals/start", dict(name=name, project="/another/project", **more))

    def again(self, terminal):
        return self.page.act("api/terminals/again", {"id": terminal})

    def captured(self, reply):
        terminal = reply["started"]
        wait_for(lambda: "again" in terminals._one(terminal).card()["can"], what="the capture to finish")
        return json.loads(terminals.output(terminal)["output"])

    def test_declarations_and_legacy_edits(self):
        for names in (None, "Simulator", {}, [None], [""], ["9name"], ["A=B"], ["X", "x"], ["é"], ["x" * 65],
                      [f"A{i}" for i in range(commands.ARGUMENT_MAX + 1)]):
            with self.subTest(names=names), self.assertRaises(No):
                self.save(arguments=names)
        self.save(arguments=["Simulator", "OS_2"], category="Local Builds")
        self.save(was="Run simulator")  # older editor
        entry, = commands.load()
        self.assertEqual((entry["category"], entry["arguments"]), ("local-builds", ["Simulator", "OS_2"]))
        self.save(was=entry["name"], arguments=[])
        self.assertNotIn("arguments", commands.load()[0])
        broken = json.dumps({"version": 1, "commands": [dict(entry, arguments=["A", "a"])]})
        commands.file().write_text(broken)
        with self.assertRaisesRegex(No, "damaged"):
            self.save("Other")
        self.assertEqual(commands.file().read_text(), broken)

    def test_exact_then_longest_eligible_word_boundary(self):
        self.save("Run", arguments=["What"])
        self.save(arguments=["Simulator"])
        self.save("Run simulator Duo", CAPTURE + " exact")
        self.save("Run simulator with", arguments=["Simulator", "Scheme"])
        self.save("Straße", arguments=["Place"])
        self.assertEqual(self.captured(self.start("  RUN   SIMULATOR   duo. ")), ["exact"])
        self.assertEqual(commands.invocation("Run simulator Duo 2")[1], {"Simulator": "Duo 2"})
        self.assertEqual(commands.invocation("Run simulators Duo")[1], {"What": "simulators Duo"})
        self.assertEqual(commands.invocation("STRASSE  Ｐaris   Center.")[1], {"Place": "Ｐaris   Center."})
        self.assertEqual(self.start("Runner Duo"), {"undefined": "Runner Duo"})
        self.assertEqual(self.start("Run simulator with iPhone Duo Debug"),
                         {"name": "Run simulator with", "required": ["Simulator", "Scheme"]})
        self.assertEqual(self.start("run simulator."), {"name": "Run simulator", "required": ["Simulator"]})

    def test_simulator_and_shell_characters_are_one_literal_value(self):
        self.save(arguments=["Simulator"])
        literal = "Duo\" ; touch escaped; $(touch escaped) `touch escaped` $HOME * & | ' \\"
        for device in ("iPhone Duo", "iPhone 18 Pro", "iPhone   Duo.", literal):
            reply = self.start("  ＲＵＮ   SIMulator   " + device)
            self.assertEqual(self.captured(reply), ["expo", "run:ios", "--no-install", "--device", device])
            self.assertFalse((self.root / "escaped").exists())
            t = terminals._one(reply["started"])
            self.assertEqual((t.name, t.command), ("Run simulator", SIMULATOR))
            self.assertEqual(stat.S_IMODE((t.folder / "about.json").stat().st_mode), 0o600)
            self.assertNotIn(device, json.dumps(terminals.listed()))
            self.assertNotIn(device, commands.file().read_text())
        self.assertNotIn("BATON_ARG_SIMULATOR", keeper.environment())
        self.assertEqual(len(terminals.listed()["terminals"]), 1)

    def test_missing_invalid_and_extra_input_never_starts(self):
        self.save(arguments=["Simulator"])
        for values in ({}, {"Simulator": " \t"}):
            self.assertEqual(self.start("Run simulator", values=values), {"name": "Run simulator", "required": ["Simulator"]})
        for values in (None, [], "text", {"Simulator": 5}, {"Simulator": "a\0b"}, {"Simulator": "\ud800"},
                       {"Simulator": "x" * (commands.VALUE_MAX + 1)}, {"Simulator": "ok", "PATH": "oops"}):
            with self.subTest(values=values), self.assertRaises(No):
                self.start("Run simulator", values=values)
        for field in ("command", "folder", "env", "arguments", "reuse", "id"):
            with self.assertRaisesRegex(No, "by its name"):
                self.start("Run simulator Duo", **{field: "text"})
        with mock.patch.dict(os.environ, BATON_WORKER="1"), self.assertRaisesRegex(No, "worker"):
            self.start("Run simulator Duo")
        self.assertEqual(terminals.listed()["terminals"], [])

    def test_running_card_uses_only_the_saved_name(self):
        self.save(arguments=["Simulator"])
        folder = runs.home() / "terminals" / runs.new_id()
        folder.mkdir(parents=True)
        runs.save_private(folder / "about.json", dict(commands.load()[0], began=time.time(), values={"Simulator": "Old"}))
        for reply in (self.start("Run simulator New"), self.start("RUN SIMULATOR.", values={"Simulator": "Other"}),
                      self.again(folder.name)):
            self.assertEqual(reply, {"running": folder.name})

    def test_run_again_uses_current_definition_and_only_compatible_values(self):
        self.save("Run", arguments=["What"])
        self.save(command=CAPTURE + " legacy")
        legacy = self.start("run simulator.")
        self.assertEqual(self.captured(legacy), ["legacy"])
        self.save(was="Run simulator", arguments=["Simulator"])
        self.assertEqual(self.again(legacy["started"])["required"], ["Simulator"])
        typed = self.start("Run simulator iPhone Duo")
        self.assertEqual(self.captured(typed)[-1], "iPhone Duo")
        self.save(command=CAPTURE + ' changed "$BATON_ARG_SIMULATOR"', was="Run simulator", arguments=["simulator"])
        rerun = self.again(typed["started"])
        self.assertEqual(self.captured(rerun), ["changed", "iPhone Duo"])
        self.save(command=CAPTURE + ' "$BATON_ARG_SCHEME" "$BATON_ARG_SIMULATOR"', was="Run simulator",
                  arguments=["Simulator", "Scheme"])
        self.assertEqual(self.again(rerun["started"]), {"name": "Run simulator", "required": ["Simulator", "Scheme"]})
        self.assertEqual(terminals.listed()["terminals"][0]["id"], rerun["started"])
        picked = self.start("Run simulator", values={"Scheme": "Debug", "Simulator": " iPhone  18 "})
        self.assertEqual(self.captured(picked), ["Debug", " iPhone  18 "])
        self.save(was="Run simulator", arguments=["Simulator"])
        last = self.again(picked["started"])
        self.assertEqual(self.captured(last)[-1], " iPhone  18 ")
        commands.delete("Run simulator")
        self.assertEqual(self.again(last["started"]), {"undefined": "Run simulator"})
