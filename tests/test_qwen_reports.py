"""Authored Qwen reports use disposable history and scripted runner responses."""
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import LOCAL_MODEL
from baton import benchmark, cleared, cli, config, qwen_log, qwen_reports, runs


EXAMPLE = Path(__file__).parent / "fixtures/qwen/reproduction.json"
SECRET = "private-sentinel-7e1483"


class Reports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / SECRET
        self.project.mkdir()
        (self.project / ".baton.json").write_text("invalid project config " + SECRET)
        (self.project / "guide.md").write_text(SECRET)
        environment = mock.patch.dict(os.environ, BATON_HOME=str(self.root / "home"), OPENAI_API_KEY=SECRET)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("BATON_WORKER", None)
        offline = mock.patch.object(socket, "create_connection", side_effect=AssertionError("external call"))
        offline.start()
        self.addCleanup(offline.stop)
        self.chat, self.key = self.case("first")
        self.recipe = json.loads(EXAMPLE.read_text())
        self.file = self.root / "recipe.json"
        self.write(self.recipe)

    def case(self, name, project=None):
        project = project or self.project
        path = runs.home() / "chats" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        attempt = dict(n=1, tool="ollama", model=LOCAL_MODEL, outcome="error", plan="project",
                       stopped=SECRET, answer=SECRET, ollama_version=SECRET)
        runs.save_private(path, dict(id=name, project=str(project), title=SECRET,
                                    messages=[dict(id="turn", kind="you", text=SECRET, attempts=[attempt])]))
        qwen_log.sync(project, initialize=True)
        key = benchmark.digest([1, str(project), "chat", name, "turn", 1])
        return path, key

    def write(self, value):
        self.file.write_text(json.dumps(value), encoding="utf-8")

    def invoke(self, action, *args, code=0, project=None):
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(config, "find_project", return_value=project or self.project),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                actual = cli.main(["qwen-failures", action, *map(str, args)])
            except SystemExit as error:
                actual = error.code
        self.assertEqual(actual, code, err.getvalue())
        self.assertNotIn(SECRET, err.getvalue() + out.getvalue())
        return out.getvalue(), err.getvalue()

    def author(self, key=None):
        self.invoke("repro", key or self.key, "--from", self.file)

    def preview(self, *ids):
        report, stderr = self.invoke("preview", *(ids or (self.key,)))
        self.assertRegex(stderr, r"\APreview digest [0-9a-f]{64}\n\Z")
        return report, stderr.split()[-1]

    def test_repeatable_verifier_uses_only_generated_tree_and_scripted_runner(self):
        self.recipe["expected"] += " $(touch /tmp/unexpected)"
        self.write(self.recipe)
        self.author()
        launched = []
        popen = subprocess.Popen

        def launch(command, **kwargs):
            tree = kwargs["cwd"]
            self.assertEqual(command[1:3], ["-I", str(benchmark.FAKE)])
            self.assertEqual((tree / "guide.md").read_text(), "Archived entry\nLabel: amber-2\n")
            self.assertNotIn(SECRET, repr((command, kwargs)))
            self.assertNotIn("unexpected", repr((command, kwargs)))
            launched.append(tree)
            return popen(command, **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=launch):
            first, _ = self.invoke("check", self.key)
            report, digest = self.preview()
            self.assertEqual(self.invoke("check", self.key)[0], first)
            self.assertEqual(self.preview(), (report, digest))
            exported, stderr = self.invoke("export", self.key, "--confirm", digest)
        self.assertEqual((exported, stderr), (report, ""))
        self.assertTrue(json.loads(first)["matched"])
        self.assertIn("Measured verifier result from the simulation", report)
        self.assertIn("$(touch /tmp/unexpected)", report)
        self.assertEqual(len(set(launched)), 2)
        self.assertFalse(any(path.parent.exists() for path in launched))
        self.assertEqual((self.project / "guide.md").read_text(), SECRET)

    def test_preservation_visibility_and_clear(self):
        self.author()
        path = qwen_log.directory(self.project) / qwen_log.REPRODUCTIONS
        before = path.read_bytes()
        report, digest = self.preview()
        self.invoke("sync")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.preview(), (report, digest))
        saved = json.loads(self.chat.read_text())
        runs.save_private(self.chat, dict(saved, deleted={"at": 5}))
        self.assertEqual(self.invoke("export", self.key, "--confirm", digest, code=2)[0], "")
        self.invoke("sync")
        self.assertEqual(path.read_bytes(), before)
        runs.save_private(self.chat, saved)
        self.invoke("sync")
        self.assertEqual(self.preview(), (report, digest))
        cleared.clear_chat(self.chat)
        self.assertEqual(json.loads(path.read_bytes())["records"], {})
        self.assertEqual(json.loads(path.read_bytes())["sources"], {})
        self.assertEqual(self.invoke("preview", self.key, code=2)[0], "")

    def test_markdown_fields_are_literal_and_history_stays_private(self):
        self.recipe["observed"] = ("```\n# Injected title\n![tracker](https://example.invalid/pixel)\n"
                                   "<img src=x>\n\n[reference]: https://example.invalid\n    end")
        self.write(self.recipe)
        self.author()
        report, _ = self.preview()
        self.assertIn("### Actual behavior (manually described)", report)
        for line in self.recipe["observed"].splitlines():
            self.assertIn("    " + line, report.splitlines())
        for identifier in (self.key, str(self.project), "first.json", "source_id", "pattern_id"):
            self.assertNotIn(identifier, report)
        self.assertIn("Ollama version `unknown`", report)

    def test_malformed_recipes_do_not_replace_authored_data(self):
        self.author()
        previous = self.preview()
        for bad in (dict(version=True), dict(case=["edit", True]), dict(case=["unsupported", 181]),
                    dict(case=["sh", 1]), dict(expected="x" * 401), dict(observed="line\u2028second"),
                    dict(observed="\tbad"), dict(observed=" "), dict(check={}), dict(check={"safe": 1}),
                    dict(check={"stop": "arbitrary"}), dict(check={"simulated_grade": float("nan")}),
                    dict(check={"command": "false"}), dict(command="false")):
            with self.subTest(bad=bad):
                self.write(dict(self.recipe, **bad))
                self.invoke("repro", self.key, "--from", self.file, code=2)
        for raw in (b'{"version":1,"version":1}', b'{}' + b' ' * 4096, b'\xff', b'[' * 1500):
            self.file.write_bytes(raw)
            self.invoke("repro", self.key, "--from", self.file, code=2)
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        self.invoke("repro", self.key, "--from", fifo, code=2)
        self.assertEqual(self.preview(), previous)

    def test_exact_selection_and_stale_confirmation(self):
        self.author()
        _, second = self.case("second")
        other_project = self.root / "other"
        other_project.mkdir()
        _, foreign = self.case("foreign", other_project)
        for ids in ((self.key, second), (self.key, foreign), (self.key, self.key), (self.key, "0" * 64),
                    (self.key[:12],)):
            self.assertEqual(self.invoke("preview", *ids, code=2)[0], "")
            self.assertEqual(self.invoke("export", *ids, "--confirm", "0" * 64, code=2)[0], "")
        self.assertEqual(self.invoke("preview", code=2)[0], "")
        self.assertEqual(self.invoke("export", "--confirm", "0" * 64, code=2)[0], "")
        self.author(second)
        both, digest = self.preview(self.key, second)
        self.assertEqual(both.count("### Simulated reproduction steps"), 2)
        self.assertEqual(self.invoke("export", self.key, second, "--confirm", digest)[0], both)
        self.assertEqual(self.invoke("export", second, self.key, "--confirm", digest, code=2)[0], "")
        self.assertEqual(self.invoke("export", self.key, "--confirm", digest, code=2)[0], "")
        self.recipe["observed"] = "Updated synthetic outcome"
        self.write(self.recipe)
        self.author(second)
        self.assertEqual(self.invoke("export", self.key, second, "--confirm", digest, code=2)[0], "")
        saved = json.loads(self.chat.read_text())
        saved["messages"][0]["attempts"][0]["ollama_version"] = "1.2.3"
        runs.save_private(self.chat, saved)
        self.assertEqual(self.invoke("preview", self.key, code=2)[0], "")
        self.invoke("sync")
        self.assertIn("Ollama version `1.2.3`", self.preview()[0])

    def test_failed_assertion_and_precheck_confirmation(self):
        self.recipe["check"] = {"correct": True}
        self.write(self.recipe)
        self.author()
        _, old_digest = self.preview()
        checked, _ = self.invoke("check", self.key, code=1)
        self.assertFalse(json.loads(checked)["matched"])
        self.assertEqual(self.invoke("export", self.key, "--confirm", old_digest, code=2)[0], "")
        self.assertIn("did not match the check assertions", self.preview()[0])
