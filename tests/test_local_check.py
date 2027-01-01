"""The check at startup: whether Ollama answers and has the configured model. It only advises, and never stops a run or the page."""
import io
import json
import os
import re
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock

from app_helpers import AppTest, free_port, wait_for
from browser import Browser
from helpers import LOCAL, LOCAL_MODEL, PROJECT_CONFIG, BatonTest
from test_dashboard import CHROME
from test_ollama_workers import offline

from baton import cli, config, ollama

PULL = f"ollama pull {LOCAL_MODEL}"
PROBLEM = "Ollama can't be reached. This is the test's own message."
SAID = f"baton: {PROBLEM}"
BULK = dict(PROJECT_CONFIG["routes"]["bulk"], first=LOCAL, backup="gpt-6-luna medium")
WITH_LOCAL = dict(PROJECT_CONFIG["routes"], bulk=BULK)


class Answers(unittest.TestCase):
    """ollama.problem over real HTTP, with a small server of the test's own on another port."""

    def setUp(self):
        for patch in (mock.patch.dict(os.environ), mock.patch.object(ollama, "PORT", free_port())):
            patch.start()
            self.addCleanup(patch.stop)
        del os.environ["BATON_LOCAL_CHECK"]  # the real check, which now asks only the port above
        self.asked = []

    def serve(self, status, body):
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                sent = self.rfile.read(int(self.headers["Content-Length"]))
                test.asked.append((self.path, json.loads(sent)))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", ollama.PORT), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(), server.server_close()))

    def test_reachable_and_installed_says_nothing_and_sends_no_prompt(self):
        self.serve(200, '{"capabilities": ["completion", "tools"]}')
        self.assertIsNone(ollama.problem(LOCAL_MODEL))
        self.assertEqual(self.asked, [("/api/show", {"model": LOCAL_MODEL})])

    def test_not_reachable_names_the_address_and_what_to_do(self):
        said = ollama.problem(LOCAL_MODEL)
        for words in ("can't be reached", f"http://127.0.0.1:{ollama.PORT}", "open the ollama app", "'ollama serve'", f"'{PULL}'"):
            self.assertIn(words.lower(), said.lower())
        self.assertNotIn("\n", said)

    def test_a_server_that_hangs_is_not_reachable_after_the_timeout(self):
        with mock.patch.object(ollama.http.client, "HTTPConnection") as connection:
            connection.return_value.getresponse.side_effect = TimeoutError
            self.assertIn("can't be reached", ollama.problem(LOCAL_MODEL))
        connection.assert_called_once_with(ollama.HOST, ollama.PORT, timeout=3)

    def test_not_installed_gives_the_exact_pull_command(self):
        self.serve(404, json.dumps({"error": f"model '{LOCAL_MODEL}' not found"}))
        said = ollama.problem(LOCAL_MODEL)
        self.assertIn(f"{LOCAL_MODEL} isn't installed", said)
        self.assertIn(f"'{PULL}'", said)
        self.assertNotIn("reached", said)
        self.assertEqual([path for path, _ in self.asked], ["/api/show"])  # nothing was downloaded

    def test_other_refusals_have_their_own_message_and_nothing_raises(self):
        self.assertIn("cloud model", ollama.problem("qwen4:cloud"))
        for status, body, words in ((200, '{"capabilities": ["completion"]}', "tools unsupported"),
                                    (500, '{"error": "out of order"}', "HTTP 500"),
                                    (404, "404 page not found", "not to /api/show"), (404, "{}", "not to /api/show"),
                                    (200, '{"remote_host": "https://example.invalid"}', "remote model"),
                                    (200, "not json", "doesn't understand"), (200, "[]", "doesn't understand")):
            with self.subTest(body=body), mock.patch.object(ollama, "PORT", free_port()):
                self.serve(status, body)
                said = ollama.problem(LOCAL_MODEL)
                self.assertIn(words, said)
                self.assertIn(LOCAL_MODEL, said)
                self.assertNotIn("ollama pull", said)


class WhichProjects(BatonTest):
    def uses(self, **changes):
        (self.project / ".baton.json").write_text(json.dumps(dict(PROJECT_CONFIG, **changes)))
        return config.uses_local(config.load(self.project))

    def test_any_place_a_local_plan_can_be(self):
        self.assertFalse(self.uses())
        routes = PROJECT_CONFIG["routes"]
        for slot in ("first", "backup", "third", "escalate"):
            with self.subTest(slot=slot):
                self.assertTrue(self.uses(routes=dict(routes, bulk=dict(routes["bulk"], **{slot: "ollama:local default"}))))
        for slot in ("first", "backup"):
            pair = {"first": "sonnet medium", "backup": "gpt-6.2-sol medium", slot: LOCAL}
            with self.subTest(chat=slot):
                self.assertTrue(self.uses(chat=pair))
        self.assertTrue(self.uses(simple_chat=LOCAL))
        self.assertTrue(self.uses(qwen_trial=dict(starts_at="2026-12-31T00:00:00Z", writing_paths=["docs/"], frontend_paths=[])))

    def test_without_local_plans_nothing_is_checked(self):
        cfg = config.load(self.project)
        with mock.patch.object(ollama, "problem") as problem, redirect_stderr(io.StringIO()) as said:
            cli.warn_local(cfg)
            problem.assert_not_called()
            problem.return_value = PROBLEM
            cli.warn_local(dict(cfg, simple_chat=LOCAL))
        problem.assert_called_once_with(LOCAL_MODEL)
        self.assertEqual(said.getvalue(), SAID + "\n")


class Running(BatonTest):
    def setUp(self):
        super().setUp()
        self.set_config(routes=WITH_LOCAL)
        (self.fake / "local_check").write_text(PROBLEM)

    def test_the_run_goes_on_to_a_hosted_model_after_the_warning(self):
        offline(self, ["disconnect"])
        self.scenario(codex=["ok"])
        code, out = self.baton("run", "--route", "bulk", "rename the recipe titles")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(SAID), 1, out)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["ollama", "codex"])  # still tried: the check changes no route

    def test_the_warning_comes_first_and_goes_to_stderr_only(self):
        self.scenario(codex=["ok", "ok"])
        p = self.baton("run", "small: add a servings label", wait=False)  # both streams in one, to see the order
        out = p.communicate(timeout=60)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertTrue(out.startswith(SAID), out)
        p = subprocess.run([sys.executable, str(self.launcher), "run", "small: add a servings label"], cwd=self.project,
                           env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stderr.count(SAID), 1, p.stderr)
        self.assertNotIn(PROBLEM, p.stdout)

    def test_continue_checks_too(self):
        self.scenario(codex=["error", "ok"])
        self.baton("run", "small: add a servings label")
        code, out = self.baton("continue")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(SAID), 1, out)

    def test_not_in_a_dry_run_or_without_local_plans(self):
        code, out = self.baton("run", "--dry-run", "small: add a servings label")
        self.assertEqual(code, 0, out)
        self.assertNotIn(PROBLEM, out)
        self.set_config(routes=PROJECT_CONFIG["routes"])
        self.scenario(codex=["ok"])
        code, out = self.baton("run", "small: add a servings label")
        self.assertEqual(code, 0, out)
        self.assertNotIn(PROBLEM, out)

    def test_in_the_background_only_the_started_process_says_it(self):
        self.scenario(codex=["ok"])
        code, out = self.baton("run", "--background", "small: add a servings label")
        self.assertEqual(code, 0, out)
        self.assertNotIn(PROBLEM, out)
        job = re.search(r"started (\S+) in", out).group(1)
        code, out = self.baton("wait", job)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(SAID), 1, out)


class OnThePage(AppTest):
    def setUp(self):
        super().setUp()
        self.set_config(routes=WITH_LOCAL)
        self.answer = self.fake / "local_check"

    def app_env(self):
        return dict(super().app_env(), BATON_LOCAL_AGAIN="0.2")

    def problem(self):
        return self.get("state")["local_problem"]

    def test_the_state_gains_the_problem_and_clears_it_once_solved(self):
        self.answer.write_text(PROBLEM)
        self.open_app()
        wait_for(lambda: self.problem() == PROBLEM, what="the problem")
        self.answer.write_text("Now something else is wrong.")
        wait_for(lambda: self.problem() == "Now something else is wrong.", what="the next problem")
        self.answer.unlink()
        wait_for(lambda: self.problem() is None, what="the problem to clear")
        app = self.app
        self.app = SimpleNamespace(poll=lambda: 0, stdout=app.stdout)  # closed here, to read all it printed
        app.terminate()
        out = app.communicate(timeout=15)[0]
        self.assertEqual(out.count(SAID), 1, out)  # not again at every look

    def test_it_looks_again_when_the_project_changes(self):
        other = self.other_project()
        (other / ".baton.json").write_text(json.dumps(PROJECT_CONFIG))  # without local plans
        self.answer.write_text(PROBLEM)
        self.open_app()
        wait_for(lambda: self.problem() == PROBLEM, what="the problem")
        for folder, want in ((other, None), (self.project, PROBLEM)):
            path = str(folder.resolve())
            self.post("project/add", path=path)
            self.post("project", path=path)
            wait_for(lambda: self.problem() == want, what=f"{folder.name}'s answer")

    def test_a_quick_switch_away_and_back_is_checked_too(self):
        other = str(self.other_project().resolve())
        self.answer.write_text(PROBLEM)
        self.open_app()
        wait_for(lambda: self.problem() == PROBLEM, what="the problem")
        self.answer.unlink()
        wait_for(lambda: self.problem() is None, what="the problem to clear")  # from here on only a switch makes it look
        self.post("project/add", path=other)
        self.answer.write_text(PROBLEM)
        self.post("project", path=other)
        self.post("project", path=str(self.project.resolve()))
        wait_for(lambda: self.problem() == PROBLEM, seconds=5, what="the check after switching back")

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
    def test_the_banner_shows_it_until_it_is_solved(self):
        self.answer.write_text(PROBLEM)
        self.open_app()
        page = Browser(CHROME, self.tmp / "chrome", self.link(), "")
        self.addCleanup(page.close)
        page.wait("document.getElementById('local').classList.contains('on')")
        self.assertEqual(page.js("document.getElementById('local-says').textContent"), PROBLEM)
        self.answer.unlink()
        page.wait("!document.getElementById('local').classList.contains('on')", 20)


if __name__ == "__main__":
    unittest.main()
