"""The file and S3 checks, with temporary folders (HOME too) and fake programs. No network and no real aws."""
import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from picture_helpers import SMALL, png

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from baton import cli, config, pictures, s3  # noqa: E402

PREFIX = "s3://example-bucket/blog/"
PUBLIC = "https://example-bucket.s3.us-east-2.amazonaws.com/blog/"
CFG = {"upload_destinations": [{"prefix": PREFIX, "public_address": PUBLIC}]}

# Notes its arguments, then does what mode.json beside it says next
FAKE = f"""#!{sys.executable}
import base64, json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.basename(__file__)
with open(os.path.join(here, name + ".ran"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.path.join(here, name + ".does")) as f:
    does = json.load(f)
step = does.pop(0) if len(does) > 1 else does[0]
if len(does) >= 1:
    with open(os.path.join(here, name + ".does"), "w") as f:
        json.dump(does, f)
sys.stdout.buffer.write(base64.b64decode(step.get("out", "")))
sys.stderr.write(step.get("err", ""))
sys.exit(step.get("code", 0))
"""


class Folders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home, self.project, self.tools = (self.root / name for name in ("user", "project", "tools"))
        self.downloads = self.home / "Downloads"
        for folder in (self.downloads, self.project, self.tools):
            folder.mkdir(parents=True)
        env = mock.patch.dict(os.environ, HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("BATON_AWS", None)
        os.environ.pop("BATON_CURL", None)

    def put(self, path, data=SMALL["png"]):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class Take(Folders):
    def refused(self, given, words):
        with self.subTest(given=given):
            with self.assertRaises(s3.Problem) as caught:
                s3.take(given, self.project)
            self.assertIn(words, str(caught.exception))

    def test_each_way_of_naming_a_file(self):
        inside = self.put(self.project / "art" / "a b.png")
        loaded = self.put(self.downloads / "sub" / "cover.webp", SMALL["webp"])
        got = s3.take("art/a b.png", self.project)
        self.assertEqual(got, {"path": str(inside), "file": str(inside), "name": "a b.png", "data": SMALL["png"],
                               "sha256": hashlib.sha256(SMALL["png"]).hexdigest(), "size": len(SMALL["png"]),
                               "width": 8, "height": 6, "type": "image/png"})
        self.assertEqual(s3.take(str(inside), self.project), got)
        for given in ("~/Downloads/sub/cover.webp", str(loaded)):
            got = s3.take(given, self.project)
            self.assertEqual((got["path"], got["file"], got["type"]), (str(loaded), "~/Downloads/sub/cover.webp", "image/webp"))

    def test_jpeg_counts_as_jpg_and_there_is_no_pixel_limit(self):
        for name in ("a.jpg", "a.JPEG"):
            self.put(self.project / name, SMALL["jpg"])
            self.assertEqual(s3.take(name, self.project)["type"], "image/jpeg")
        self.put(self.project / "wide.png", png(2500, 2))
        self.assertEqual(s3.take("wide.png", self.project)["width"], 2500)

    def test_refused_names(self):
        self.put(self.root / "outside.png")
        self.put(self.home / "elsewhere.png")
        self.refused("", "Name the file")
        self.refused(None, "Name the file")
        self.refused("../outside.png", "'..'")
        self.refused("~/Downloads/../elsewhere.png", "'..'")
        self.refused(str(self.root / "outside.png"), "isn't in this project")
        self.refused("~/elsewhere.png", "only ~/Downloads")
        self.refused("~someone/a.png", "no file")
        self.put(self.project / "~cover.png")
        self.assertEqual(s3.take("~cover.png", self.project)["name"], "~cover.png")
        self.refused("a\nb.png", "control characters")
        self.refused("a\x7f.png", "control characters")
        for c in "*?[]{}":
            self.put(self.project / f"a{c}.png")
            self.refused(f"a{c}.png", "without the characters")
        for name in (".secret.png", ".git/a.png", "id_rsa.png", "a.key"):
            self.put(self.project / name)
            self.refused(name, "hidden")
        self.refused("missing.png", "no file")

    def test_links_folders_and_other_things_are_refused(self):
        real = self.put(self.root / "real" / "a.png")
        (self.project / "link.png").symlink_to(real)
        (self.project / "middle").symlink_to(real.parent)
        (self.downloads / "deep").mkdir()
        (self.downloads / "deep" / "middle").symlink_to(real.parent)
        for given in ("link.png", "middle/a.png", "~/Downloads/deep/middle/a.png"):
            self.refused(given, "link")
        os.link(real, self.project / "hard.png")
        self.refused("hard.png", "hard link")
        (self.project / "folder.png").mkdir()
        self.refused("folder.png", "is a folder")
        self.refused(str(self.project), "is a folder")
        os.mkfifo(self.project / "pipe.png")
        self.refused("pipe.png", "ordinary file")

    def test_refused_contents(self):
        self.put(self.project / "a.gif", SMALL["gif"])
        self.put(self.project / "gif.png", SMALL["gif"])
        self.put(self.project / "lie.png", SMALL["jpg"])
        self.put(self.project / "noending", SMALL["png"])
        self.put(self.project / "text.png", b"not a picture")
        self.put(self.project / "empty.png", b"")
        self.refused("a.gif", "GIF")
        self.refused("gif.png", "GIF")
        self.refused("lie.png", "end in .jpg")
        self.refused("noending", "end in .png")
        self.refused("text.png", "isn't a PNG")
        self.refused("empty.png", "empty")

    def test_too_big(self):
        self.put(self.project / "a.png")
        with mock.patch.object(s3, "MOST", len(SMALL["png"])):
            s3.take("a.png", self.project)
        with mock.patch.object(s3, "MOST", len(SMALL["png"]) - 1):
            self.refused("a.png", "too big")
        self.assertEqual(s3.MOST, 25_000_000)

    def test_downloads_that_macos_keeps_closed_is_said_plainly(self):
        self.put(self.downloads / "a.png")
        real = os.stat

        def denied(path, *args, **kwargs):
            if path == "a.png":
                raise PermissionError(1, "Operation not permitted")
            return real(path, *args, **kwargs)

        with mock.patch.object(s3.os, "stat", denied):
            self.refused("~/Downloads/a.png", "macOS isn't letting Baton read your Downloads folder")


class Attached(Folders):
    """Pictures attached to a Claude Code chat, which it keeps in a shared temporary folder."""
    def setUp(self):
        super().setUp()
        self.shared = self.root / "tmp"
        patched = mock.patch.object(s3, "ATTACHED", self.shared)
        patched.start()
        self.addCleanup(patched.stop)
        self.name = "".join(c if c.isalnum() else "-" for c in str(self.project))
        self.chats = self.shared / f"claude-{os.getuid()}" / self.name

    def refused(self, path, attached=True):
        with self.subTest(path=path), self.assertRaises(s3.Problem):
            s3.take(str(path), self.project, attached=attached)

    def test_only_this_projects_chat_pictures_and_only_when_asked_for(self):
        good = self.put(self.chats / "session-1" / "images" / "1.png")
        self.assertEqual(s3.take(str(good), self.project, attached=True)["path"], str(good))
        self.refused(good, attached=False)
        for other in (self.chats / "session-1" / "tasks" / "1.png", self.chats / "images" / "1.png",
                      self.chats / "session-1" / "images" / "deep" / "1.png", self.shared / "1.png",
                      self.chats.with_name(self.name + "-other") / "session-1" / "images" / "1.png"):
            self.refused(self.put(other))
        self.refused(f"{self.chats}/session-1/images/../images/1.png")
        self.put(self.project / "a.png")
        self.assertEqual(s3.take("a.png", self.project, attached=True)["name"], "a.png")

    def test_links_and_folders_of_others_are_refused(self):
        good = self.put(self.chats / "session-1" / "images" / "1.png")
        good.with_name("2.png").symlink_to(good)
        self.refused(good.with_name("2.png"))
        (self.chats / "session-2").symlink_to(self.chats / "session-1")
        self.refused(self.chats / "session-2" / "images" / "1.png")
        with mock.patch.object(s3.os, "getuid", return_value=os.getuid() + 1):
            self.refused(good)
        real = self.chats.rename(self.shared / "moved")
        self.chats.symlink_to(real)
        self.refused(good)


class Destination(unittest.TestCase):
    def refused(self, to, words, type="image/png", name="a.png"):
        with self.subTest(to=to, name=name):
            with self.assertRaises(s3.Problem) as caught:
                s3.destination(CFG, to, name, type)
            self.assertIn(words, str(caught.exception))

    def test_addresses(self):
        self.assertEqual(s3.destination(CFG, PREFIX, "a.png", "image/png"),
                         {"bucket": "example-bucket", "key": "blog/a.png", "to": PREFIX + "a.png", "public": PUBLIC + "a.png",
                          "cache_control": None})
        cached = {"upload_destinations": [dict(CFG["upload_destinations"][0], cache_control="no-cache")]}
        self.assertEqual(s3.destination(cached, PREFIX, "a.png", "image/png")["cache_control"], "no-cache")
        self.assertEqual(s3.destination(CFG, PREFIX + "2027/x.jpeg", "a.jpg", "image/jpeg")["public"], PUBLIC + "2027/x.jpeg")

    def test_refusals(self):
        self.refused("https://example.com/a.png", "s3://")
        self.refused("s3://other/blog/a.png", "upload_destinations in .baton.json doesn't list it")
        self.refused("s3://example-bucket/a.png", "doesn't list it")
        for tail in ("../a.png", ".a.png", "-a.png", "a b.png", "x//a.png", "é.png", "a*.png", "a.png?x"):
            self.refused(PREFIX + tail, "only A-Z")
        self.refused(PREFIX, "only A-Z", name="my photo.png")
        self.refused(PREFIX + "a.jpg", "end in .png")
        self.refused(PREFIX + "a", "end in .png")


class Command(Folders):
    def test_exact_arguments(self):
        start = ["aws", "s3api", "put-object", "--bucket", "b", "--key", "blog/a.png", "--body", "/x y/a.png",
                 "--content-type", "image/png", "--no-cli-pager", "--no-cli-auto-prompt"]
        given = ("b", "blog/a.png", Path("/x y/a.png"), "image/png")
        self.assertEqual(s3.command(*given), start + ["--if-none-match", "*"])
        self.assertEqual(s3.command(*given, replace=True), start)
        self.assertEqual(s3.command(*given, cache_control="public, max-age=86400"),
                         start + ["--cache-control", "public, max-age=86400", "--if-none-match", "*"])
        with mock.patch.dict(os.environ, BATON_AWS="/fake/aws"):
            self.assertEqual(s3.command(*given)[:2], ["/fake/aws", "s3api"])

    def test_a_fake_aws_and_what_came_of_it(self):
        fake = self.tools / "aws"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        (self.tools / "aws.does").write_text(json.dumps([{"code": 254, "err":
            "\nAn error occurred (PreconditionFailed) when calling the PutObject operation: At least one of the pre-conditions you specified did not hold\n"}]))
        with mock.patch.dict(os.environ, BATON_AWS=str(fake)):
            argv = s3.command("b", "k.png", "/f.png", "image/png")
        done = subprocess.run(argv, capture_output=True, text=True)
        self.assertEqual(json.loads((self.tools / "aws.ran").read_text()), argv[1:])
        self.assertEqual(s3.outcome({"code": done.returncode, "stopped": False, "problem": "", "output": done.stderr}), "exists")


class Outcome(unittest.TestCase):
    def of(self, code=255, output="", stopped=False, problem=""):
        return s3.outcome({"code": code, "stopped": stopped, "problem": problem, "output": output})

    def test_sent_and_exists(self):
        self.assertEqual(self.of(0, '{"ETag": "x"}\n'), "sent")
        self.assertEqual(self.of(254, "An error occurred (PreconditionFailed) when calling the PutObject operation: no"), "exists")

    def test_failed_keeps_the_real_error(self):
        denied = "An error occurred (AccessDenied) when calling the PutObject operation: Access Denied"
        self.assertEqual(self.of(254, f"\n{denied}\n"), ("failed", denied))
        self.assertEqual(self.of(1, "PreconditionFailed.png: no such file")[0], "failed")
        many = self.of(1, "".join(f"line {i}\n" for i in range(40)))[1]
        self.assertEqual(many.split("\n"), [f"line {i}" for i in range(34, 40)])
        self.assertEqual(self.of(None, problem="Its helper didn't start."), ("failed", "Its helper didn't start."))
        self.assertIn("stopped", self.of(-15, stopped=True)[1])
        self.assertIn("code 2", self.of(2)[1])

    def test_an_old_aws_is_said_to_need_updating(self):
        text = self.of(252, "usage: aws [options]\n\nUnknown options: --if-none-match, *\n")[1]
        self.assertIn("Unknown options: --if-none-match", text)
        self.assertIn("needs updating", text)


class Same(Folders):
    def setUp(self):
        super().setUp()
        self.fake = self.tools / "curl"
        self.fake.write_text(FAKE)
        self.fake.chmod(0o700)
        os.environ["BATON_CURL"] = str(self.fake)
        self.pauses = []
        patched = mock.patch.object(s3, "pause", self.pauses.append)
        patched.start()
        self.addCleanup(patched.stop)

    def does(self, *steps):
        (self.tools / "curl.does").write_text(json.dumps(steps))

    def shows(self, data):
        return {"out": base64.b64encode(data).decode()}

    def ran(self):
        return [json.loads(line) for line in (self.tools / "curl.ran").read_text().splitlines()]

    def test_matching(self):
        data = bytes(range(256))
        self.does(self.shows(data))
        self.assertIsNone(s3.same(PUBLIC + "a.png", data))
        (argv,) = self.ran()
        self.assertEqual(argv[0], "-q")
        self.assertIn("--globoff", argv)
        for flag in ("--silent", "--show-error", "--fail"):
            self.assertIn(flag, argv)
        for flag, value in (("--proto", "=https"), ("--max-redirs", "0"), ("--max-filesize", "256"), ("--user-agent", "baton"), ("--url", PUBLIC + "a.png")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--max-time", argv)
        self.assertNotIn("--location", argv)
        self.assertNotIn("-L", argv)
        self.assertEqual(self.pauses, [])

    def test_a_later_try_can_match(self):
        self.does({"code": 22, "err": "curl: (22) 403"}, self.shows(b"old"), self.shows(b"new"))
        self.assertIsNone(s3.same(PUBLIC + "a.png", b"new"))
        self.assertEqual(self.pauses, [2, 4])

    def test_different(self):
        for step in (self.shows(b"abd"), {"code": 63, "err": "curl: (63) Maximum file size exceeded"}):
            self.does(step)
            self.assertIn("different file", s3.same(PUBLIC + "a.png", b"abc"))
        self.assertEqual(sum(self.pauses), 28)  # about 15 seconds each time
        self.assertEqual(len(self.ran()), 8)

    def test_slow_answers_end_the_tries_early(self):
        self.does({"code": 28, "err": "curl: (28) Operation timed out"})
        with mock.patch.object(s3.time, "monotonic", side_effect=[0, 10, 22]):  # the start, then before each later try
            self.assertIn("timed out", s3.same(PUBLIC + "a.png", b"abc"))
        self.assertEqual((len(self.ran()), self.pauses), (2, [2]))

    def test_a_fetch_that_hangs_or_pours_is_ended(self):
        loop = [sys.executable, "-c", "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 4096)"]
        code, body, _ = s3._fetch(loop, 10, 30)
        self.assertEqual(body, b"x" * 11)
        self.assertNotEqual(code, 0)
        self.assertIsNone(s3._fetch([sys.executable, "-c", "import time; time.sleep(30)"], 10, 0.2)[0])

    def test_missing_gives_curls_own_error(self):
        error = "curl: (22) The requested URL returned error: 404"
        self.does({"code": 22, "err": error + "\nbaton-status=404\n"})
        self.assertEqual(s3.same(PUBLIC + "a.png", b"abc"), error)

    def test_a_redirect_and_a_missing_curl(self):
        self.does({"err": "\nbaton-status=301\n"})
        self.assertIn("redirects", s3.same(PUBLIC + "a.png", b"abc", tries=1))
        os.environ["BATON_CURL"] = str(self.tools / "none")
        self.assertIn("can't be started", s3.same(PUBLIC + "a.png", b"abc"))


class Upload(Folders):
    """`baton upload`, from the command to what it prints."""
    def setUp(self):
        super().setUp()
        (self.project / ".baton.json").write_text(json.dumps(
            {"upload_destinations": [dict(CFG["upload_destinations"][0], cache_control="no-cache")]}))
        self.put(self.project / "a.png")
        for name in ("aws", "curl"):
            (self.tools / name).write_text(FAKE)
            (self.tools / name).chmod(0o700)
            os.environ[f"BATON_{name.upper()}"] = str(self.tools / name)
        os.environ["BATON_HOME"] = str(self.root / "baton-home")
        os.environ.pop("BATON_WORKER", None)
        os.environ.pop("BATON_JOB", None)
        patched = mock.patch.object(s3, "pause", lambda seconds: None)
        patched.start()
        self.addCleanup(patched.stop)
        self.does("curl", out=base64.b64encode(SMALL["png"]).decode())
        self.does("aws")

    def does(self, tool, **step):
        (self.tools / f"{tool}.does").write_text(json.dumps([step]))

    def ran(self, tool):
        log = self.tools / f"{tool}.ran"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def upload(self, *args):
        cfg, out = config.load(self.project), io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_upload(cli.parser().parse_args(["upload", *args]), self.project, cfg)
        return code, out.getvalue()

    def test_uploaded_and_live(self):
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 0, out)
        self.assertIn(f"Uploaded, and live: {PUBLIC}a.png", out)
        [argv] = self.ran("aws")
        self.assertEqual(argv[argv.index("--cache-control") + 1], "no-cache")
        self.assertEqual(argv[-2:], ["--if-none-match", "*"])

    def test_something_already_there(self):
        self.does("aws", code=254, err="An error occurred (PreconditionFailed) when calling the PutObject operation: no")
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 0, out)
        self.assertIn("Already there, the same picture, and live", out)
        self.does("curl", out=base64.b64encode(b"another").decode())
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 1, out)
        self.assertIn("never replaces a file", out)
        self.assertTrue(all("--if-none-match" in argv for argv in self.ran("aws")))

    def test_failures_are_never_called_live(self):
        self.does("curl", code=22, err="curl: (22) 403")
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 1, out)
        self.assertIn("it was sent, but", out)
        self.does("aws", code=254, err="An error occurred (AccessDenied) when calling the PutObject operation: Access Denied")
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 1, out)
        self.assertIn("AccessDenied", out)
        os.environ["BATON_AWS"] = str(self.tools / "none")
        code, out = self.upload("a.png", PREFIX)
        self.assertEqual(code, 1, out)
        self.assertIn("can't be started", out)
        self.assertNotIn("live:", out)

    def test_nothing_is_sent_for_a_dry_run_or_a_problem(self):
        self.assertEqual(self.upload("a.png", PREFIX, "--dry-run")[0], 0)
        for args in (("a.png", "s3://other/blog/"), ("gone.png", PREFIX), ("a.png", PREFIX + "a.jpg")):
            self.assertEqual(self.upload(*args)[0], 2, args)
        self.assertEqual(self.ran("aws") + self.ran("curl"), [])

    def test_a_worker_cant_upload(self):
        os.environ["BATON_WORKER"] = "1"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["upload", "a.png", PREFIX]), 2)
        self.assertIn("workers can't start baton", out.getvalue())
        self.assertEqual(self.ran("aws"), [])

    def test_an_aws_that_hangs_is_ended(self):
        with mock.patch.object(s3, "SEND_SECONDS", 0.2):
            ended = s3.send([sys.executable, "-c", "import time; time.sleep(30)"])
        self.assertEqual(s3.outcome(ended)[0], "failed")


class Find(unittest.TestCase):
    def find(self, task):
        return s3.find(task, Path("/nowhere"), CFG)

    def test_upload_only(self):
        one = [{"file": "~/Downloads/cover.webp", "to": PREFIX + "cover.webp"}]
        self.assertEqual(self.find(f"Upload ~/Downloads/cover.webp to {PREFIX}cover.webp"), (one, True))
        self.assertEqual(self.find(f"Please publish the picture `~/Downloads/cover.webp` to {PREFIX}cover.webp."), (one, True))
        self.assertEqual(self.find(f'put "~/Downloads/my photo.png" and art/b.jpg in {PREFIX}'),
                         ([{"file": "~/Downloads/my photo.png", "to": PREFIX}, {"file": "art/b.jpg", "to": PREFIX}], True))

    def test_mixed(self):
        files, only = self.find(f"Upload cover.png to {PREFIX} and then change the post to use it")
        self.assertEqual((files, only), ([{"file": "cover.png", "to": PREFIX}], False))

    def test_negated(self):
        for words in ("Don't upload", "Don’t publish", "Do not push", "Never put"):
            self.assertEqual(self.find(f"{words} cover.png to {PREFIX}"), ([], False), words)

    def test_questions_about_how_and_wildcards(self):
        for task in (f"Show me how to upload cover.png to {PREFIX}", f"How do I upload cover.png to {PREFIX}",
                     f"Upload cover.png to {PREFIX}*", f"Upload cover.png to **{PREFIX}***"):
            self.assertEqual(self.find(task), ([], False), task)
        for task in (f"Upload cover.png to **{PREFIX}**", f"Upload cover.png to *{PREFIX}*.",
                     f"Can you upload cover.png to {PREFIX}?"):
            self.assertEqual(self.find(task)[0], [{"file": "cover.png", "to": PREFIX}], task)

    def test_not_allowed_or_not_clear(self):
        for task in ("Upload cover.png to s3://other/blog/",
                     "Upload cover.png to s3://example-bucket/blog-old/",
                     f"Upload cover.png to {PREFIX} and s3://other/x/",
                     f"Upload cover.png to {PREFIX}a.png and {PREFIX}b.png",
                     f"Upload a.png b.png to {PREFIX}c.png",
                     f"Upload the cover to {PREFIX}",
                     f"Check cover.png against {PREFIX}",
                     f"Upload cover.png to {PREFIX}{{slug}}.png",
                     f"Put a link to {PREFIX}cover.png in the README",
                     "Upload cover.png"):
            self.assertEqual(self.find(task), ([], False), task)


class Inspect(unittest.TestCase):
    def test_limits_can_be_switched_off(self):
        data = png(2001, 2)
        with self.assertRaises(pictures.NotAPicture):
            pictures.inspect(data)
        self.assertEqual(pictures.inspect(data, side=None), ("png", (2001, 2)))
        with self.assertRaises(pictures.NotAPicture):
            pictures.inspect(data, most=10, side=None)
        self.assertEqual(pictures.inspect(data, most=None, side=None), ("png", (2001, 2)))


if __name__ == "__main__":
    unittest.main()
