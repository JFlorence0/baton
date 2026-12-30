"""Git card data from disposable repositories, and the signed-in GET route."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

from baton import app, gitcard


class GitCardTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / "orchard"
        self.project.mkdir()
        self.remote = self.root / "remote.git"
        env = mock.patch.dict(os.environ, HOME=str(self.root), XDG_CONFIG_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args, date="2025-01-01T12:00:00Z"):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        return subprocess.run(["git", "-c", "user.name=Gardener", "-c", "user.email=gardener@example.test",
                               *args], cwd=self.project, env=env, check=True, capture_output=True, text=True).stdout

    def commit(self, name, text):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", "--", name)
        self.git("commit", "-qm", name)

    def origin(self):
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))

    def read(self, folder=None):
        return gitcard.read(str(folder or self.project))

    def test_no_repository_and_no_commits(self):
        data = self.read()
        self.assertEqual(set(data), {"project", "at", "repo", "why", "branch", "uncommitted",
                                     "unpushed", "others", "pushed"})
        self.assertIs(data["repo"], False)
        self.assertIsNone(data["branch"]["commits"])
        self.assertIsNone(data["uncommitted"]["count"])
        self.assertTrue(data["why"])
        for key in ("unpushed", "others", "pushed"):
            self.assertTrue(data[key]["why"])

        self.git("init", "-qb", "main")
        (self.project / "seeds").write_text("apple")
        data = self.read()
        self.assertIs(data["repo"], True)
        self.assertEqual(data["branch"], {"name": "main", "detached": False, "commits": 0})
        self.assertEqual(data["uncommitted"], {"count": 1, "more": 0, "inner": False,
                                             "files": [{"path": "seeds", "how": "untracked"}]})
        self.assertIsNone(data["unpushed"]["count"])
        self.assertIn("remote is configured", data["unpushed"]["why"])
        self.assertIn("No push is on record", data["pushed"]["why"])

        self.origin()
        data = self.read()
        self.assertIsNone(data["unpushed"]["count"])
        self.assertIn("No remote branches", data["unpushed"]["why"])

    def test_counts_scope_and_every_git_file_unchanged_with_index_locked(self):
        self.git("init", "-qb", "trunk")
        self.commit("row/tree", "pear")
        self.origin()
        self.git("push", "-q", "origin", "trunk")
        self.git("remote", "set-head", "origin", "trunk")
        self.git("switch", "-qc", "graft")
        self.commit("row/graft", "plum")
        self.git("push", "-q", "origin", "graft")
        self.git("switch", "-q", "trunk")
        self.commit("path", "gravel")
        self.git("branch", "old")
        self.git("switch", "-qc", "grove", "graft")
        self.commit("row/new", "fig")
        self.commit("pump", "water")
        self.git("switch", "-qc", "harvest", "trunk")
        self.git("merge", "--squash", "graft")
        self.git("commit", "-qm", "Squash graft")
        self.commit("row/basket", "woven")
        self.git("push", "-q", "origin", "harvest", date="2025-01-02T12:00:00Z")
        self.commit("row/harvest", "ripe")
        (self.project / "row/tree").write_text("plum")
        self.git("add", "row/tree")
        (self.project / "row/tree").write_text("fig")
        (self.project / "row/basket").unlink()
        (self.project / "path").write_text("sand")
        for i in range(gitcard.FILES):
            (self.project / "row" / f"seed-{i:02}").write_text("apple")
        dotgit = self.project / ".git"
        (dotgit / "index.lock").write_text("held by another tool")

        def snapshot():
            return {p.relative_to(dotgit): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                    for p in dotgit.rglob("*") if p.is_file()}

        before = snapshot()
        data = self.read(self.project / "row")
        self.assertEqual(snapshot(), before)
        self.assertEqual(data["branch"], {"name": "harvest", "detached": False, "commits": 5})
        self.assertEqual(data["unpushed"], {"count": 1, "why": None})
        self.assertEqual(data["others"], {"main": "trunk", "why": None, "more": 0, "branches": [
            {"name": "graft", "commits": 1, "changed": 1},
            {"name": "grove", "commits": 3, "changed": 3},
        ]})
        self.assertEqual(data["pushed"], {"at": 1735819200, "what": "origin/harvest", "why": None})
        work = data["uncommitted"]
        self.assertEqual((work["count"], work["more"], work["inner"]), (gitcard.FILES + 2, 2, True))
        self.assertEqual(len(work["files"]), gitcard.FILES)
        self.assertIn({"path": "tree", "how": "modified"}, work["files"])
        self.assertIn({"path": "basket", "how": "deleted"}, work["files"])

    def test_excludes_both_main_tips_and_reads_push_from_linked_worktree(self):
        self.git("init", "-qb", "master")
        self.commit("tree", "pear")
        self.origin()
        self.commit("row", "one")
        self.git("push", "-q", "origin", "master")
        self.git("switch", "-qc", "next")
        self.commit("seed", "plum")
        self.git("switch", "-q", "master")
        self.git("reset", "-q", "--hard", "HEAD~")
        self.commit("shed", "wood")
        linked = self.root / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked), "origin/master")
        data = self.read(linked)
        self.assertEqual(data["branch"], {"name": None, "detached": True, "commits": 2})
        self.assertEqual(data["unpushed"]["count"], 0)
        self.assertEqual(data["others"], {"main": "master", "why": None, "more": 0, "branches": [
            {"name": "next", "commits": 1, "changed": 1},
        ]})
        self.assertEqual(data["pushed"]["what"], "origin/master")

    def test_any_remote_branch_can_cover_head_and_a_fetch_is_not_a_push(self):
        self.git("init", "-qb", "orchard")
        self.commit("tree", "pear")
        self.origin()
        self.git("push", "-q", "origin", "HEAD:grove")
        self.git("remote", "remove", "origin")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("fetch", "-q", "origin")

        data = self.read()
        self.assertEqual(data["unpushed"], {"count": 0, "why": None})
        self.assertIsNone(data["pushed"]["at"])
        self.assertIn("No push is on record", data["pushed"]["why"])
        self.assertIsNone(data["others"]["main"])
        self.assertTrue(data["others"]["why"])

    def test_branch_overflow_and_unknown_changed_count(self):
        self.git("init", "-qb", "main")
        self.commit("tree", "pear")
        self.git("switch", "-q", "--orphan", "different")
        self.commit("elsewhere", "plum")
        for i in range(gitcard.BRANCHES):
            self.git("branch", f"other-{i:02}")
        self.git("switch", "-q", "main")
        data = self.read()["others"]
        self.assertEqual(data["more"], 1)
        self.assertEqual(len(data["branches"]), gitcard.BRANCHES)
        self.assertEqual(data["branches"][0], {"name": "different", "commits": 1, "changed": None})
        self.assertTrue(data["why"])

    def test_last_push_in_reftable_ignores_newer_non_push(self):
        try:
            self.git("init", "-qb", "main", "--ref-format=reftable")
        except subprocess.CalledProcessError as error:
            if "unknown option" in error.stderr:
                self.skipTest("This Git cannot create reftable repositories.")
            raise
        self.commit("tree", "pear")
        self.origin()
        self.git("push", "-q", "origin", "main")
        self.commit("seed", "plum")
        self.git("push", "-q", "origin", "HEAD:grove", date="2025-01-02T12:00:00Z")
        self.git("update-ref", "-m", "fetch: fast-forward", "refs/remotes/origin/main", "HEAD",
                 date="2025-01-03T12:00:00Z")
        self.assertEqual(self.read()["pushed"], {"at": 1735819200, "what": "origin/grove", "why": None})

    def test_one_lookup_at_a_time_and_refresh_slows_after_a_slow_read(self):
        cache = gitcard.Cache()
        project = str(self.project)
        with mock.patch.object(gitcard, "read", return_value={"project": project}) as read:
            with mock.patch.object(gitcard.time, "monotonic", side_effect=[10, 20, 25, 30, 35, 69, 70, 71]):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(cache.get, [project] * 4))
                self.assertEqual(read.call_count, 1)
                cache.get(project)
                self.assertEqual(read.call_count, 1)
                cache.get(project)
                self.assertEqual(read.call_count, 2)

    def test_route_serves_only_the_current_project_to_a_signed_in_request(self):
        selected = SimpleNamespace(project=str(self.project), git_cards=gitcard.Cache())
        host = "127.0.0.1:8377"

        def get(query, headers):
            handler = app.Handler.__new__(app.Handler)
            handler.server = SimpleNamespace(app=selected, host=host, cookie="baton-test")
            handler.path = "/api/git" + ("?" + urlencode(query) if query else "")
            handler.headers = Message()
            for key, value in headers.items():
                handler.headers[key] = value
            handler.wfile = io.BytesIO()
            handler.request_version = handler.protocol_version = "HTTP/1.1"
            with mock.patch.object(handler, "log_request"), mock.patch.object(app.signin, "fits", return_value=True):
                handler.do_GET()
            head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
            return int(head.split()[1]), body

        query = {"project": selected.project}
        signed = {"Host": host, "Cookie": "baton-test=example"}
        with mock.patch.object(selected.git_cards, "get", wraps=selected.git_cards.get) as lookup:
            self.assertEqual(get(query, {"Host": host})[0], 403)
            self.assertEqual(get(query, dict(signed, Origin="http://orchard.example"))[0], 403)
            self.assertEqual(get(query, dict(signed, Host="orchard.example"))[0], 403)
            self.assertEqual(get({"project": str(self.root)}, signed)[0], 400)
            self.assertEqual(get({}, signed)[0], 400)
            lookup.assert_not_called()
            status, body = get(query, signed)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["project"], selected.project)
            lookup.assert_called_once_with(selected.project)
