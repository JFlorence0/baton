"""`baton trial-replay`: past jobs against the trial's rules, without changing anything."""
import json
import os
import sys
from unittest import mock

from helpers import BatonTest, ROOT
from sidebar_helpers import Made

sys.path.insert(0, str(ROOT))
from baton import app, cli, config, replay, runs, trial

SETTINGS = {"starts_at": "2026-12-31T00:00:00Z", "writing_paths": ["notes/"], "frontend_paths": []}


class Replay(Made, BatonTest):
    def setUp(self):
        super().setUp()
        self.make_run("doc", "Shorten docs/a.md", route="docs", sorter_sensitive=False)
        self.make_run("page", "Tidy web/src/webcal/a.py", route="small", sorter_sensitive=False)
        self.make_run("note", "Shorten notes/a.md", route="docs", sorter_sensitive=False)
        self.make_run("login", "Change the login in docs/a.md", route="hidden-from-this-config", sorter_sensitive=False)
        self.make_run("hard", "Shorten docs/a.md", route="hard")
        self.make_run("binned", "Secret one in docs/a.md", binned=True, sorter_sensitive=False)
        self.make_run("cleared", "Secret two in docs/a.md", cleared=1, sorter_sensitive=False)

    def snapshot(self):
        """Contents, times and permissions of everything in Baton's home and the project."""
        return {str(p): (p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_ctime_ns, p.read_bytes() if p.is_file() else None)
                for root in (self.home, self.project) for p in [root, *root.rglob("*")]}

    def replay(self, *args, **env):
        code, out = self.baton("trial-replay", *args, env=env)
        return code, out

    def test_nothing_is_written(self):
        (self.home / "runs" / "damaged").mkdir()
        (self.home / "runs" / "damaged" / "state.json").write_text("{}")
        for path in (self.home, self.home / "runs", self.home / "runs" / "doc"):
            path.chmod(0o755)  # every other command makes these private
        (self.home / "runs" / "doc" / "state.json").chmod(0o644)
        settings = self.tmp / "settings.json"
        settings.write_text(json.dumps(SETTINGS))
        before = self.snapshot()
        for args, ends, said in (((), 0, "2 of 5 past jobs"), (("--list",), 0, "Jobs that would qualify"),
                                 (("--settings", str(settings), "--list"), 0, "1 of 5 past jobs"),
                                 (("--settings", str(self.tmp / "gone.json")), 2, "can't read")):
            code, out = self.replay(*args, BATON_JOB="job")
            self.assertEqual(code, ends, out)
            self.assertIn(said, out)
            self.assertEqual(self.snapshot(), before, args)
        self.assertEqual(self.calls(), [])

    def test_no_home_yet(self):
        code, out = self.replay(BATON_HOME=str(self.tmp / "nowhere"))
        self.assertEqual(code, 0, out)
        self.assertIn("0 of 0 past jobs", out)
        self.assertFalse((self.tmp / "nowhere").exists())

    def test_counts_by_type_reason_and_route(self):
        code, out = self.replay()
        self.assertEqual(code, 0, out)
        self.assertIn("2 of 5 past jobs would qualify", out)
        self.assertIn("2 more from deleted chats were left out", out)
        for line in ("docs 1", "small_code 1", "sensitive 1 " + trial.EXCLUSION_REASONS["sensitive"], "docs 1 of 2 not: outside_paths 1",
                     "blocked_work 1 " + trial.EXCLUSION_REASONS["blocked_work"], "hard 0 of 1 not: sensitive 1", "small 1 of 1"):
            self.assertIn(line, [" ".join(row.split()) for row in out.splitlines()])
        self.assertNotIn("Shorten", out)
        listed = self.replay("--list")[1]
        self.assertIn("Shorten docs/a.md", listed)
        for hidden in ("login", "Secret", "notes/a.md"):
            self.assertNotIn(hidden, listed)

    def test_preview_uses_selected_project_and_visible_chats_without_writing(self):
        other = (self.tmp / "other").resolve()
        other.mkdir()
        (other / ".baton.json").write_text("{}")
        self.make_run("other-doc", "Shorten docs/private-other.md", project=other, sorter_sensitive=False)
        self.make_run("disappearing", "Shorten docs/private-deleted.md", sorter_sensitive=False)
        self.make_chat("bin-me", "Delete this chat", jobs=["disappearing"])
        with mock.patch.dict(os.environ, self.env(), clear=True):
            page = app.App(self.project.resolve())
            self.addCleanup(page.chats.close)
            page.add({"path": str(other)})
            # The deleted chat can be hidden before its jobs receive binned markers.
            with page.chats.lock:
                page.chats.bin["bin-me"] = page.chats.all.pop("bin-me")
            before = self.snapshot()
            result = page.eligible_jobs({"project": str(self.project.resolve())})
            replayed = replay.count()
            expected = [j["id"] for j in replayed["allowed"]
                        if j["project"] == str(self.project.resolve()) and j["id"] != "disappearing"]
            self.assertEqual(set(j["id"] for j in result["jobs"]), set(expected))
            self.assertEqual({j["id"]: j["targets"] for j in result["jobs"]},
                             {"doc": ["docs/a.md"], "page": ["web/src/webcal/a.py"]})
            self.assertEqual(result["total"], 5)
            self.assertTrue(result["example"])
            self.assertEqual({r["code"] for r in result["reasons"]}, {"outside_paths", "blocked_work", "sensitive"})
            self.assertNotIn("docs/private", json.dumps(result))
            for key in ("project", "path"):
                with self.assertRaises(app.No):
                    page.eligible_jobs({key: str(other)})
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.calls(), [])
            page.choose({"path": str(other), "visit": True})
            self.assertEqual([j["id"] for j in page.eligible_jobs({})["jobs"]], ["other-doc"])
            with self.assertRaises(app.No):
                page.eligible_jobs({"project": result["project"]})

    def test_own_settings_and_a_file_that_overrides_them(self):
        self.set_config(qwen_trial=SETTINGS)
        _, out = self.replay("--list")
        self.assertIn("1 of 5 past jobs", out)
        self.assertIn("1 of 1 projects with their own", out)
        self.assertIn("Shorten notes/a.md", out)
        given = self.tmp / "given.json"
        for whole in (replay.EXAMPLE, {"routes": {}, "qwen_trial": replay.EXAMPLE}):
            given.write_text(json.dumps(whole))
            _, out = self.replay("--settings", str(given))
            self.assertIn("2 of 5 past jobs", out)
            self.assertIn("the file you gave", out)
        for wrong in ({"starts_at": "now"}, {"qwen_trial": None}, [], {"qwen_trial": dict(SETTINGS, code_paths=["/etc/"])}):
            given.write_text(json.dumps(wrong))
            code, out = self.replay("--settings", str(given))
            self.assertEqual(code, 2, out)
            self.assertTrue(out.startswith("baton: "), out)

    def test_a_missing_or_broken_project_still_counts(self):
        self.make_run("moved", "Shorten docs/b.md", project=str(self.tmp / "moved"), sorter_sensitive=False)
        broken = self.tmp / "broken"
        broken.mkdir()
        (broken / config.PROJECT_FILE).write_text("{")
        self.make_run("broken", "Shorten docs/b.md", project=str(broken), sorter_sensitive=False)
        with mock.patch.dict(os.environ, self.env(), clear=True):
            found = replay.count()
        self.assertEqual({job["id"] for job in found["allowed"]}, {"doc", "page", "moved", "broken"})
        self.assertEqual((found["total"], found["projects"], found["own"]), (7, 3, 0))

    def test_example_matches_readme(self):
        readme = (ROOT / "README.md").read_text().split("### SoKal opt-in", 1)[1]
        opt_in = json.loads(readme.split("```json\n", 1)[1].split("```", 1)[0])
        self.assertEqual(opt_in["qwen_trial"], replay.EXAMPLE)

    def test_example_is_valid_and_workers_cannot_run_it(self):
        config.validate_trial(dict(replay.shipped(), qwen_trial=replay.EXAMPLE))
        with mock.patch.dict(os.environ, dict(self.env(), BATON_WORKER="1"), clear=True), mock.patch.object(replay, "count") as count, \
                mock.patch("builtins.print"):
            self.assertEqual(cli.main(["trial-replay"]), 2)
        count.assert_not_called()
