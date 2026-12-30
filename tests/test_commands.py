"""Your dictionary of commands: how names match, what's refused, what's saved, and who may ask. Every command is made up."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app_helpers import AppTest
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import commands  # noqa: E402
from baton.chats import No  # noqa: E402

SOUP = {"name": "Make soup", "command": "echo simmering", "folder": "~", "ready": ""}


class Dictionary(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patch = mock.patch.dict(os.environ, BATON_HOME=str(self.tmp / "baton"), HOME=str(self.tmp))
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, part, **change):
        with self.assertRaises(No) as said:
            commands.save(dict(SOUP, **change))
        self.assertIn(part, str(said.exception))

    def names(self):
        return [c["name"] for c in commands.load()]

    def test_a_name_matches_however_it_is_typed(self):
        for typed in ("make soup", "MAKE   SOUP", "  Make\tsoup. ", "ＭＡＫＥ soup"):
            self.assertEqual(commands.key(typed), "make soup", typed)
        self.assertEqual(commands.key("Cafe\u0301"), commands.key("café"))
        self.assertEqual(commands.key("soup.."), "soup.")  # one full stop only
        commands.save(SOUP)
        self.assertEqual(commands.find("make  SOUP.")["command"], "echo simmering")
        self.assertIsNone(commands.find("make stew"))

    def test_saved_privately_then_changed_and_deleted(self):
        self.assertEqual(commands.load(), [])
        commands.save(SOUP)
        commands.save(dict(SOUP, name="Stir", folder=str(self.tmp), ready="  stirred  "))
        self.assertEqual(stat.S_IMODE(commands.file().stat().st_mode), 0o600)
        self.assertEqual(json.loads(commands.file().read_text()),
                         {"version": 1, "commands": [SOUP, dict(SOUP, name="Stir", folder=str(self.tmp), ready="stirred")]})
        commands.save(dict(SOUP, was="make soup", name="Make Soup.", command="echo boiling\r\necho done\n"))
        self.assertEqual(self.names(), ["Make Soup.", "Stir"])
        self.assertEqual(commands.find("make soup")["command"], "echo boiling\necho done\n")
        commands.save(dict(SOUP, was="make soup", name="Make Soup.", command="  printf %s pantry\\ "))  # the last space is part of it
        self.assertEqual(commands.find("make soup")["command"], "  printf %s pantry\\ ")
        commands.delete("MAKE SOUP")
        self.assertEqual(self.names(), ["Stir"])
        with self.assertRaises(No):
            commands.delete("make soup")

    def test_two_commands_never_share_a_name(self):
        commands.save(SOUP)
        commands.save(dict(SOUP, name="Stir"))
        self.refused("already a command", name="make SOUP.")
        self.refused("already a command", was="Stir", name="Make  soup")
        self.refused("any more", was="Bake")
        self.assertEqual(self.names(), ["Make soup", "Stir"])

    def test_legacy_command_can_be_categorized_and_cleared(self):
        legacy = dict(SOUP, ready="simmering")
        commands.file().parent.mkdir()
        original = json.dumps({"version": 1, "commands": [legacy]})
        commands.file().write_text(original)
        self.assertEqual(commands.find("make soup"), legacy)
        self.assertEqual(commands.file().read_text(), original)

        edit = dict(legacy, was="make soup")
        for category in ("  Database   Migrations  ", "database-migrations"):
            commands.save(dict(edit, category=category))
            self.assertEqual(commands.load(), [dict(legacy, category="database-migrations")])
        commands.save(edit)
        self.assertEqual(commands.load(), [dict(legacy, category="database-migrations")])
        commands.save(dict(edit, category="Docker"))
        self.assertEqual(commands.load(), [dict(legacy, category="docker")])
        commands.save(dict(edit, category=" "))
        self.assertEqual(commands.load(), [legacy])
        self.assertEqual(json.loads(commands.file().read_text())["version"], 1)

    def test_what_is_missing_or_too_long_is_refused(self):
        for name in ("", "   ", ".", " . "):
            self.refused("Give the command a name", name=name)
        self.refused("Give the command to run", command=" \n ")
        self.refused("Give the folder", folder="")
        self.refused("full path", folder="recipes")
        self.refused("There's no folder", folder=str(self.tmp / "nowhere"))
        self.refused("There's no folder", folder="~/nowhere")
        (self.tmp / "a-file").write_text("")
        self.refused("There's no folder", folder="~/a-file")
        self.refused("80 characters", name="n" * 81)
        self.refused("20,000 characters", command="c" * 20_001)
        self.refused("100 characters", ready="r" * 101)
        self.refused("isn't text", command="echo \0")
        self.refused("isn't text", name=["soup"])
        self.refused("control characters", ready="a\nb")
        self.assertFalse(commands.file().exists())
        commands.save(dict(SOUP, name="n" * 80, command="c" * 20_000, ready="r" * 100))

    def test_a_damaged_file_is_said_and_never_written_over(self):
        commands.file().parent.mkdir()
        twice = json.dumps({"version": 1, "commands": [SOUP, dict(SOUP, name="MAKE SOUP.")]})
        nameless = json.dumps({"version": 1, "commands": [dict(SOUP, name=" . ")]})
        for damaged in (twice, nameless, "{","[]", '{"version": 2, "commands": []}', '{"version": 1, "commands": [{"name": "x"}]}', ""):
            commands.file().write_text(damaged)
            for ask in (commands.load, lambda: commands.save(SOUP), lambda: commands.delete("x")):
                with self.assertRaises(No) as said:
                    ask()
                self.assertIn("damaged", str(said.exception))
            self.assertEqual(commands.file().read_text(), damaged)


class FromThePage(AppTest):
    def setUp(self):
        super().setUp()
        self.open_app()

    def test_list_save_and_delete(self):
        folder = str(self.project.resolve())
        self.assertEqual(self.get("commands"), {"commands": [], "folder": folder})
        new = dict(SOUP, folder=folder)
        self.post("commands/save", project="/another/tab", was="", **new)  # not about the project the page shows
        self.assertEqual(self.get("commands")["commands"], [new])
        self.assertEqual(stat.S_IMODE((self.home / "commands.json").stat().st_mode), 0o600)
        self.assertNotIn("simmering", self.ask("GET", "/api/state")[2])
        self.assertIn("already a command", self.post("commands/save", 400, **new)["error"])
        self.assertIn("no folder", self.post("commands/save", 400, **dict(new, name="x", folder="/no/such/folder"))["error"])
        self.post("commands/delete", project="/another/tab", name="make soup.")
        self.assertEqual(self.get("commands")["commands"], [])
        (self.home / "commands.json").write_text("{")
        self.assertIn("damaged", self.get("commands", 400)["error"])

    def test_nobody_else_may_ask(self):
        body = dict(SOUP, project=str(self.project.resolve()))
        self.assertEqual(self.ask("GET", "/api/commands", secret=False)[0], 403)
        for path, sent in (("/api/commands/save", body), ("/api/commands/delete", {"name": "Make soup"})):
            self.assertEqual(self.ask("POST", path, sent, secret=False)[0], 403)
            self.assertEqual(self.ask("POST", path, sent, headers={"Origin": "http://evil.test"})[0], 403)
            self.assertEqual(self.ask("POST", path, sent, headers={"Host": "evil.test"})[0], 403)
        self.assertEqual(self.ask("GET", "/api/commands", headers={"Origin": "http://evil.test"})[0], 403)
        self.assertFalse((self.home / "commands.json").exists())


if __name__ == "__main__":
    unittest.main()
