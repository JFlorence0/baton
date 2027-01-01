import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from baton import config  # noqa: E402

BLOG = {"prefix": "s3://example-bucket/blog/",
        "public_address": "https://example-bucket.s3.us-east-2.amazonaws.com/blog/"}


class UploadSettings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def load(self, destinations):
        (self.project / ".baton.json").write_text(json.dumps({"upload_destinations": destinations}))
        return config.load(self.project)

    def refused(self, destinations, words):
        with self.subTest(destinations=destinations):
            with self.assertRaises(config.ConfigError) as caught:
                self.load(destinations)
            self.assertIn(words, str(caught.exception))
            self.assertEqual(len(str(caught.exception).splitlines()), 1)

    def test_empty_by_default(self):
        self.assertEqual(config.load(self.project)["upload_destinations"], [])
        (self.project / ".baton.json").write_text("{}")
        self.assertEqual(config.load(self.project)["upload_destinations"], [])

    def test_the_example_file_is_valid_and_explains_it(self):
        example = json.loads(config.EXAMPLE.read_text())
        self.assertEqual(example["upload_destinations"], [])
        self.assertIn("example-bucket", example["_upload_destinations_how"])

    def test_a_valid_setting(self):
        entries = [BLOG,
                   {"prefix": "s3://example-bucket/", "public_address": "https://cdn.example.com/"},
                   {"prefix": "s3://my.bucket-2/A_b/c.d-e/", "public_address": "https://cdn.example.com:8443/x/"}]
        self.assertEqual(self.load(entries)["upload_destinations"], entries)

    def test_the_example_file_cannot_give_a_project_destinations(self):
        example = json.loads(config.EXAMPLE.read_text())
        example["upload_destinations"] = [BLOG]
        changed = self.project / "example.json"
        changed.write_text(json.dumps(example))
        with mock.patch.object(config, "EXAMPLE", changed):
            self.assertEqual(config.load(self.project)["upload_destinations"], [])
            (self.project / ".baton.json").write_text("{}")
            self.assertEqual(config.load(self.project)["upload_destinations"], [])

    def test_wrong_shapes(self):
        for value in (None, {}, "s3://example-bucket/", BLOG):
            self.refused(value, "should be a list")
        self.refused(["s3://example-bucket/"], "should be an object")
        self.refused([{"public_address": BLOG["public_address"]}], "missing 'prefix'")
        self.refused([{"prefix": BLOG["prefix"]}], "missing 'public_address'")
        self.refused([dict(BLOG, acl="public-read")], "'acl' isn't a setting")
        self.refused([BLOG, dict(BLOG, public_address="https://cdn.example.com/")], "listed twice")

    def test_wrong_prefixes(self):
        cases = {
            "should be text like": (None, 5, "https://example-bucket/", "S3://example-bucket/", "example-bucket/"),
            "should end in '/'": ("s3://example-bucket", "s3://example-bucket/blog"),
            "isn't a bucket name": ("s3://", "s3:///blog/", "s3://ab/", "s3://Example/", "s3://under_score/",
                                    "s3://-bucket/", "s3://bucket-/", "s3://two..dots/", "s3://192.168.0.1/",
                                    "s3://" + "a" * 64 + "/", "s3://bucket\n/", "s3://xn--example/blog/",
                                    "s3://sthree-x/", "s3://amzn-s3-demo-x/", "s3://x-s3alias/", "s3://x--ol-s3/",
                                    "s3://x.mrap/", "s3://x--x-s3/", "s3://x--table-s3/"),
            "folder names use only": ("s3://bucket//", "s3://bucket/a//", "s3://bucket/.hidden/", "s3://bucket/-a/",
                                      "s3://bucket/../", "s3://bucket/a b/", "s3://bucket/*/", "s3://bucket/a\n/"),
        }
        for words, prefixes in cases.items():
            for prefix in prefixes:
                self.refused([dict(BLOG, prefix=prefix)], words)

    def test_wrong_public_addresses(self):
        cases = {
            "should be text like": (None, 5),
            "spaces or control characters": ("https://example.com/a b/", "https://example.com/\n",
                                             "https://exa\tmple.com/", "https://example.com/\x7f/"),
            "should start with 'https://'": ("http://example.com/", "s3://example-bucket/", "example.com/"),
            "query ('?') or a fragment": ("https://example.com/?a=1", "https://example.com/?",
                                          "https://example.com/#top/"),
            "isn't a valid address": ("https://[::1/", "https://example.com:port/"),
            "user name or password": ("https://me@example.com/", "https://me:secret@example.com/",
                                      "https://@example.com/"),
            "needs a host": ("https://", "https:///blog/", "https://:443/"),
            "host that isn't valid": ("https://%/", "https://exa%41mple.com/", "https://a..b/", "https://.com/",
                                      "https://a\\b/", "https://*.example.com/"),
            "should end in '/'": ("https://example.com", "https://example.com/blog"),
        }
        for words, addresses in cases.items():
            for address in addresses:
                self.refused([dict(BLOG, public_address=address)], words)
        # Which of the two messages this gets depends on the Python version.
        self.refused([dict(BLOG, public_address="https://[1.2.3.4]/")], "valid")

    def test_other_kinds_of_host(self):
        for host in ("localhost", "192.0.2.1:8443", "[2001:db8::1]", "[::1]:443", "xn--bcher-kva.example", "a.example."):
            entries = [dict(BLOG, public_address=f"https://{host}/")]
            self.assertEqual(self.load(entries)["upload_destinations"], entries)

    def test_cache_control(self):
        entries = [dict(BLOG, cache_control="public, max-age=86400")]
        self.assertEqual(self.load(entries)["upload_destinations"], entries)
        for value in ("", None, 5, "-x", "--acl", "public\nx", "public; x", "a" * 201):
            self.refused([dict(BLOG, cache_control=value)], "'cache_control' should be text")

    def test_the_longest_prefix_wins(self):
        root = {"prefix": "s3://example-bucket/", "public_address": "https://cdn.example.com/"}
        deep = {"prefix": "s3://example-bucket/blog/2027/", "public_address": "https://cdn.example.com/y/"}
        for entries in ([root, BLOG, deep], [deep, BLOG, root]):
            cfg = self.load(entries)
            self.assertEqual(config.upload_destination(cfg, "s3://example-bucket/blog/2027/x.webp"), deep)
            self.assertEqual(config.upload_destination(cfg, "s3://example-bucket/blog/x.webp"), BLOG)
            self.assertEqual(config.upload_destination(cfg, "s3://example-bucket/x.webp"), root)

    def test_no_match(self):
        cfg = self.load([BLOG])
        self.assertIsNone(config.upload_destination(cfg, "s3://example-bucket/blog-old/x.webp"))
        self.assertIsNone(config.upload_destination(cfg, "s3://other-bucket/blog/x.webp"))
        self.assertIsNone(config.upload_destination(self.load([]), "s3://example-bucket/blog/x.webp"))


if __name__ == "__main__":
    unittest.main()
