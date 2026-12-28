"""Pictures in `baton app` chats: what's taken, who may see them, and what each chat model is given."""
import json
import stat
import sys
import unittest

from helpers import ROOT
from picture_helpers import SMALL, PictureTest, png

sys.path.insert(0, str(ROOT))
from baton import pictures  # noqa: E402


class WhatCounts(unittest.TestCase):
    def test_each_kind_is_known_by_its_bytes(self):
        for kind, data in SMALL.items():
            self.assertEqual(pictures.look(data), kind)

    def test_anything_else_is_refused_and_says_why(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        for data, says in ((b"", "empty"), (svg, "isn't a PNG"), (b"%PDF-1.7", "isn't a PNG"), (b"\x89PNG\r\n\x1a\n" + svg, "damaged"),
                           (b"GIF89a" + svg, "damaged"), (b"\xff\xd8\xff" + svg, "damaged"), (b"RIFF\x10\0\0\0WEBP" + svg, "damaged"),
                           (png(2001, 1), "2001 pixels"), (png(1, 2001), "2001 pixels"), (b"\x89PNG\r\n\x1a\n" + b"x" * pictures.BYTES, "too big")):
            with self.assertRaises(pictures.NotAPicture, msg=data[:20]) as no:
                pictures.look(data)
            self.assertIn(says, str(no.exception))
        for kind, data in SMALL.items():
            with self.assertRaises(pictures.NotAPicture, msg=kind):
                pictures.look(data[:len(data) - 5])
        self.assertEqual(pictures.look(png(2000, 1)), "png")


class Adding(PictureTest):
    def test_they_are_kept_privately_with_the_chat_under_batons_own_names(self):
        self.scenario(chat=["Red."])
        self.open_app()
        chat = self.show("What color?", SMALL.values())
        names = self.names(chat)
        self.assertEqual([n.split(".")[1] for n in names], list(SMALL))
        folder = self.home / "chats" / chat
        self.assertEqual({f.name: f.read_bytes() for f in folder.iterdir()}, dict(zip(names, SMALL.values())))
        for path, mode in ((folder, 0o700), *((f, 0o600) for f in folder.iterdir()), (self.home / "chats" / "waiting", 0o700)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)
        self.assertEqual(list((self.home / "chats" / "waiting").iterdir()), [])
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), [".baton.json", ".git"])
        status, headers, _ = self.ask("GET", f"/api/picture?chat={chat}&name={names[1]}")
        self.assertEqual((status, headers["Content-Type"], headers["X-Content-Type-Options"]), (200, pictures.media_type(names[1]), "nosniff"))

    def test_a_message_can_be_only_pictures(self):
        self.scenario(chat=["A red square."])
        self.open_app()
        chat = self.show("", [SMALL["png"]])
        self.assertEqual((self.get(f"chat?id={chat}")["title"], self.messages(chat, "chat")[0]["text"]), ("A picture", "A red square."))
        self.assertIn(self.names(chat)[0], self.calls("chat")[0]["prompt"])
        self.post("chat/send", 400, text="", direct=False)
        self.post("chat/send", 400, text="", direct=False, pictures=[])

    def test_the_upload_has_the_same_checks_and_a_limit_of_its_own(self):
        self.open_app()
        big = png() + b"\0" * 1_500_000  # over the 1 MB everything else gets
        self.upload(big)
        for headers in ({"Host": "evil.test"}, {"Origin": "http://evil.test"}, {"Origin": None}, {"Cookie": "x=y"}, {"Sec-Fetch-Site": "cross-site"}):
            self.upload(png(), 403, headers=headers)
        self.assertIn("isn't what this page sends", self.upload(png(), 400, headers={"Content-Type": "image/png"}))
        self.assertIn("too big", self.upload(b"", 400, headers={"Content-Length": str(pictures.BYTES + 1)}))
        self.assertIn("isn't a PNG", self.upload(b"<svg/>", 400))
        self.assertIn("another tab", self.upload(png(), 400, project="/elsewhere"))
        self.assertEqual(self.ask("POST", "/api/chat/send", {}, headers={"Content-Length": "1000001"})[0], 400)
        self.assertEqual(self.ask("GET", "/api/picture?chat=x&name=y", secret=False)[0], 403)

    def test_more_than_eight_or_the_same_one_twice_is_refused(self):
        self.open_app()
        tickets = [self.upload(png()) for _ in range(9)]
        self.assertIn("at most 8", self.post("chat/send", 400, text="x", pictures=tickets)["error"])
        for wrong in ([tickets[0]] * 2, ["nope"], [5], "abc", {"a": 1}):
            self.post("chat/send", 400, text="x", pictures=wrong)
        self.assertEqual(self.get("state")["chats"], [])  # nothing half-made is left

    def test_a_chat_only_reaches_its_own_pictures(self):
        self.scenario(chat=["Hi."])
        self.open_app()
        one, two = self.show("One", [png()]), self.show("Two", [png(9, 9)])
        [theirs] = self.names(one)
        self.get(f"picture?chat={two}&name={theirs}", 400)
        for name in ("../" + one + ".json", f"../{one}/{theirs}", "%2e%2e/x", ""):
            self.get(f"picture?chat={two}&name={name}", 400)
        ticket = self.upload(png(), chat=one)
        for to in (two, None):
            self.assertIn("isn't for this chat", self.post("chat/send", 400, chat=to, text="x", pictures=[ticket])["error"])
        self.post("chat/send", chat=one, text="x", pictures=[ticket])
        self.settled(one)
        self.post("chat/send", 400, chat=one, text="x", pictures=[ticket])  # and only once
        planner = str(self.other_project().resolve())
        self.post("project/add", path=planner)
        self.post("project", path=planner)
        self.get(f"picture?chat={one}&name={theirs}", 400)
        self.upload(png(), 400, chat=one, project=planner)


class TheModels(PictureTest):
    def test_each_model_gets_a_picture_once_per_session(self):
        for model in ("sonnet medium", "gpt-6.2-sol medium"):
            self.set_config(chat={"first": model, "backup": "haiku low"})
            self.scenario(chat=["Ok."])
            if not self.app:
                self.open_app()
            before = len(self.calls("chat"))
            chat = self.show("First", [SMALL["png"], SMALL["gif"]])
            self.say("Second", chat)
            self.show("Third", [SMALL["jpg"]], chat)
            first, second, third = self.calls("chat")[before:]
            names = self.names(chat)
            self.assertEqual([self.given(c) for c in (first, second, third)], [names[:2], [], names[2:]], model)
            self.assertEqual([p[2] for p in first["pictures"]], [len(SMALL["png"]), len(SMALL["gif"])])
            self.assertEqual(second["prompt"], "Second")
            for flag in ("--input-format", "--image"):
                self.assertNotIn(flag, second["argv"])
            self.assertTrue({"--resume", "resume"} & set(third["argv"]))

    def test_the_backup_gets_the_latest_eight_and_hears_which_were_left_out(self):
        self.scenario(chat=["One.", "limit", "Two.", "Three."])
        self.open_app()
        chat = self.show("First", [png(n + 1, 1) for n in range(6)])
        self.show("Second", [png(n + 1, 2) for n in range(4)], chat)
        names, got = self.names(chat), self.calls("chat")[2]
        self.assertIn("exec", got["argv"])
        self.assertEqual(self.given(got), names[2:])
        self.assertIn(f"left out, so you haven't seen them: {names[0]}, {names[1]}.", got["prompt"])
        self.assertIn(f"Older ones left out: {names[0]}, {names[1]}.", self.messages(chat, "note")[-1]["text"])
        self.say("Third", chat)
        self.assertEqual(self.given(self.calls("chat")[3]), [])

    def test_a_lost_session_gets_them_again(self):
        self.scenario(chat=["One.", "lost", "Two."])
        self.open_app()
        chat = self.show("First", [png()])
        self.say("Second", chat)
        self.assertEqual([self.given(c) for c in self.calls("chat")], [self.names(chat), [], self.names(chat)])

    def test_a_chat_model_that_cannot_see_is_skipped(self):
        folder = self.tmp / "user" / ".codex"
        folder.mkdir(parents=True)
        (folder / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol", "input_modalities": ["text"]}]}))
        self.set_config(chat={"first": "gpt-6.2-sol medium", "backup": "sonnet low"})
        self.scenario(chat=["Red."])
        self.open_app()
        chat = self.show("What color?", [png()])
        self.assertIn("gpt-6.2-sol medium can't see pictures, so sonnet low carries on", self.messages(chat, "note")[0]["text"])
        [call] = self.calls("chat")
        self.assertEqual(self.given(call), self.names(chat))

    def test_a_picture_whose_file_is_gone_is_said(self):
        self.scenario(chat=["One.", "lost", "Two."])
        self.open_app()
        chat = self.show("First", [png(), png(2, 2)])
        names = self.names(chat)
        (self.home / "chats" / chat / names[0]).unlink()
        self.say("Second", chat)
        self.assertEqual(self.given(self.calls("chat")[2]), names[1:])
        self.assertIn(f"files are gone, so you can't see them: {names[0]}.", self.calls("chat")[2]["prompt"])

    def test_restarting_the_app_keeps_sent_ones_and_drops_unsent_ones(self):
        self.scenario(chat=["One.", "Two."])
        self.open_app()
        chat = self.show("First", [png()])
        waiting = self.upload(png(), chat=chat)
        self.close_app()
        self.open_app()
        self.assertEqual(list((self.home / "chats" / "waiting").iterdir()), [])
        self.post("chat/send", 400, chat=chat, text="x", pictures=[waiting])
        [name] = self.names(chat)
        self.assertEqual(self.ask("GET", f"/api/picture?chat={chat}&name={name}")[0], 200)
        self.say("Second", chat)
        self.assertEqual(self.given(self.calls("chat")[1]), [])  # its session still has it


del PictureTest
if __name__ == "__main__":
    unittest.main()
