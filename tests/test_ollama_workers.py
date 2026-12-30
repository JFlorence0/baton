"""Worker CLI and run records with the real local subprocess and simulated HTTP."""
import json
import os
import sys
import unittest
from unittest import mock

from app_helpers import wait_for
from helpers import BatonTest, FAKES, ROOT
from picture_helpers import png
from test_ollama_protocol import MODEL, SHOW, end, frame, read, stream

sys.path.insert(0, str(ROOT))
from baton import balance, cleared, config, finding, limits, ollama_worker, proof, reader, runs

LOCAL = f"ollama:{MODEL} default"
GROK = "grok-4.7 medium"
TEST = "python3 -m unittest test_one"


def calls(*steps):
    return stream(frame(tool_calls=[read(args, i, name) for i, (name, args) in enumerate(steps)]),
                  end(prompt_eval_count=90, eval_count=8))


def done(text="All done."):
    return stream(frame(text), end(prompt_eval_count=100, prompt_eval_cached_count=30, eval_count=10))


def offline(case, *turns):
    """Substitute the socket fixture in worker invocations only, once per local attempt."""
    for i, turn in enumerate(turns):
        (case.fake / f"turn-{i}").write_text(json.dumps(turn))
    case.launcher = case.tmp / "offline.py"
    case.launcher.write_text(f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from baton import cli, tools
command = tools.worker_command
def fake(plan, *args, **kwargs):
    cmd = command(plan, *args, **kwargs)
    if plan['tool'] == 'ollama' and '--dry-run' not in sys.argv:
        script = min(Path({str(case.fake)!r}).glob('turn-[0-9]'))
        used = script.with_suffix('.used')
        script.rename(used)
        cmd[2:3] = [{str(FAKES / 'ollama.py')!r}, str(used)]
    return cmd
tools.worker_command = fake
sys.exit(cli.main())
""")


class Local(BatonTest):
    def setUp(self):
        super().setUp()
        self.route()
        offline(self)

    def route(self, first=LOCAL, backup="stop", **more):
        route = dict(use_for="Local work", first=first, backup=backup, cost=2, **more)
        self.set_config(routes={"local": route}, default_route="local", sensitive_route="local")
        return config.load(self.project)

    def job(self, *args, **kwargs):
        return self.baton("run", "--route", "local", "Read the recipe", *args, **kwargs)

    def test_names_slots_and_restrictions(self):
        cfg = self.route()
        for model in (MODEL, "my-team/Qwen_3.8:27b-Q4_K_M", "llama3.2", "library/model:v1.2.3"):
            self.assertEqual(config.plan(f"ollama:{model} default", cfg), dict(tool="ollama", model=model, effort="default"))
        for name in ("", "../escape", "https://x/y", "a:b:c", "a/:x", "a//b", ":tag", "x:", "x:-flag",
                     "--flag", "x\t", "\nx", "x\n", "hi\x00", "x;id", "a b", "a\\b", "a/../b"):
            with self.subTest(name=name), self.assertRaises(config.ConfigError):
                config.plan(f"ollama:{name} default", cfg)
        with self.assertRaises(config.ConfigError):
            config.plan(f"ollama:{MODEL} medium", cfg)
        for key in ("sorter", "review"):
            bad = dict(cfg)
            bad[key] = dict(cfg[key], **{"first" if key == "sorter" else "codex": LOCAL})
            with self.assertRaises(config.ConfigError):
                config.validate(bad)
        with self.assertRaisesRegex(config.ConfigError, "different tool"):
            self.route(LOCAL, GROK, third="ollama:other default")
        with self.assertRaisesRegex(config.ConfigError, "never switches"):
            self.route(GROK, "stop", third=LOCAL)

    def test_dry_run_and_balance_need_no_server_binary_or_cloud(self):
        cfg = self.route(LOCAL, GROK, balance="yes")
        code, out = self.job("--dry-run", env={"BATON_OLLAMA": "/does/not/exist"})
        self.assertEqual(code, 0, out)
        self.assertIn("ollama.py", out)
        self.assertIn(MODEL, out)
        self.assertIn("no subscription", out)
        self.assertFalse(self.calls() or self.runs())
        with mock.patch("baton.balance.reading", side_effect=AssertionError):
            self.assertEqual(balance.decide(cfg, "local", self.project)["start"], "first")
        for fn in (limits.detect, limits.asked_too_often, limits.reset_time):
            self.assertIsNone(fn("ollama", "429 Too Many Requests usage limit reached"))

    def test_route_name_wins_but_does_not_skip_refusals(self):
        cfg = self.route()
        self.set_config(routes=dict(cfg["routes"], other=dict(cfg["routes"]["local"], first=GROK)))
        offline(self, [SHOW, done()])
        code, out = self.baton("run", "--route", "other", "local: check recipe")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["attempts"][0]["tool"], "ollama")
        self.assertFalse(self.calls())
        self.scenario(codex=["judge:asks"])
        code, out = self.baton("run", "--route", "local", "deploy it")
        self.assertEqual(code, 3, out)
        self.assertEqual(len(self.runs()), 1)

    def test_local_backup_can_take_a_busy_cloud_plan_without_a_local_usage_check(self):
        cfg = self.route("sonnet medium", LOCAL, balance="yes")
        with mock.patch("baton.balance.reading", return_value={"windows": {"five_hour": (100, 9000)}, "reset": {}}) as reading:
            picked = balance.decide(cfg, "local", self.project, now=1000)
        self.assertEqual(picked["start"], "backup")
        self.assertEqual([c.args[0] for c in reading.call_args_list], ["claude"])

    def test_real_reader_edit_progress_proof_and_cleared_history(self):
        (self.project / "recipe").write_text("fresh peas")
        offline(self, [SHOW, calls(("search", {"pattern": "peas"}), ("read_file", {"path": "recipe"})),
                       calls(("save_progress", {"file": "tasks.md", "content": "TITLE: Fix one thing\n- [x] Change recipe\n- [x] Check it"}),
                             ("save_progress", {"file": "note.md", "content": "A private decision"}),
                             ("edit_file", {"path": "recipe", "old": "peas", "new": "beans"})), done("Private result")])
        code, out = self.job()
        self.assertEqual(code, 0, out)
        s = self.state()
        self.assertEqual(s["tasks"]["title"], "Fix one thing")
        self.assertNotIn("grok_note_dir", s)
        self.assertFalse(self.calls() or s["sessions"])
        [att] = s["attempts"]
        self.assertEqual((att["tool"], att["model_id"], att["files"]), ("ollama", MODEL, ["recipe"]))
        self.assertEqual(att["tokens"], {"input": 250, "cached": 30, "output": 26})
        self.assertEqual((self.project / "recipe").read_text(), "fresh beans")
        folder = self.runs()[0]
        self.assertIn("fresh peas", (folder / "attempt-1.stderr").read_text())
        self.assertIn("A private decision", (folder / "handoff.md").read_text())
        self.assertEqual(finding.before_first_edit(runs.Run(folder)), {"edited": True, "files": 1, "searches": 1})
        code, out = self.baton("show", s["id"])
        self.assertEqual(code, 0, out)
        self.assertIn("Ollama reported " + MODEL, out)
        self.assertIn("127.0.0.1:11434/api/chat", out)
        self.assertIn("3 completed stream", out)
        self.assertTrue(proof.reported_model(dict(att, model_id="wrong"), {})[1])
        with mock.patch.dict(os.environ, self.env()):
            cleared.clear_run(folder)
        safe = self.state()
        self.assertEqual(safe["attempts"][0]["tool"], "ollama")
        self.assertEqual(safe["attempts"][0]["tokens"], att["tokens"])
        self.assertNotIn("responses", safe["attempts"][0])
        for text in ("A private decision", "Private result", "fresh peas", "Fix one thing"):
            self.assertNotIn(text, json.dumps(safe))
        named = cleared._attempt(dict(att, model="owner/a:Q4_K_M", model_id="owner/a:Q4_K_M"))
        self.assertEqual(named["model_id"], "owner/a:Q4_K_M")
        invalid = cleared._attempt(dict(att, model="private note", model_id="secret text"))
        self.assertEqual((invalid["model"], invalid["model_id"]), ("?", None))
        self.assertIn("ollama " + MODEL, self.baton("show", s["id"])[1])
        self.assertIn("ollama", self.baton("stats")[1])

    def test_endpoint_and_model_errors_dont_try_any_other_plan(self):
        self.route(LOCAL, GROK, escalate="sonnet high")
        offline(self, ["disconnect"], [(404, "application/json", "{}")], [SHOW, stream(frame("partial"))])
        for reason in ("connection failed", "ollama list", "incomplete stream"):
            code, out = self.job()
            self.assertEqual(code, 1, out)
            self.assertIn(reason, out)
            self.assertIn("127.0.0.1:11434/api/chat", out)
            self.assertIn(MODEL, out)
            self.assertEqual(self.state()["status"], "error")
            self.assertFalse(self.state()["limits"] or self.calls())

    def test_planning_cannot_write_or_run_commands(self):
        offline(self, *([SHOW, calls((name, args))] for name, args in [
            ("edit_file", {"path": "x", "old": "", "new": "yes"}),
            ("save_progress", {"file": "note.md", "content": "x"}),
            ("run_command", {"command": TEST})]), [SHOW, done("A safe plan")])
        for _ in range(3):
            code, out = self.job("--plan-only")
            self.assertEqual(code, 1, out)
            self.assertIn("unexpected tool", out)
            self.assertFalse((self.project / "x").exists() or (self.runs()[-1] / "note.md").exists())
        self.assertEqual(self.job("--plan-only")[0], 0)
        self.assertIn("A safe plan", (self.runs()[-1] / "plan.md").read_text())

    def test_picture_is_rejected_or_visibly_handed_to_a_capable_backup(self):
        (self.project / "pic.png").write_bytes(png())
        code, out = self.job("--picture", "pic.png")
        self.assertIn("can't see pictures", out)
        self.assertFalse(self.runs())
        self.route(LOCAL, "sonnet medium")
        self.scenario(claude=["ok"])
        code, out = self.job("--picture", "pic.png")
        self.assertEqual(code, 0, out)
        self.assertIn("can't see pictures", out)
        self.assertEqual(self.state()["current"], "backup")
        self.assertTrue(self.calls("claude")[0]["pictures"])

    def test_cloud_limit_then_local_backup_or_third(self):
        offline(self, [SHOW, done()], [SHOW, done()])
        self.scenario(claude=["limit_midway", "limit"], codex=["limit"])
        for slot in ("backup", "third"):
            if slot == "backup":
                self.route("sonnet medium", LOCAL)
            else:
                self.route("sonnet medium", "gpt-6-luna medium", third=LOCAL)
            code, out = self.job("--no-balance")
            self.assertEqual(code, 0, out)
            s = self.state()
            self.assertEqual((s["current"], s["attempts"][-1]["tool"]), (slot, "ollama"))
            prompt = (self.runs()[-1] / f"attempt-{len(s['attempts'])}.prompt.txt").read_text()
            self.assertIn("TAKING OVER", prompt)
            self.assertIn("usage limit", prompt)
            if slot == "backup":
                self.assertIn(s["attempts"][0]["files"][0], prompt)

    def test_cloud_failed_checks_escalate_to_local(self):
        self.route("sonnet medium", "stop", escalate=LOCAL)
        self.scenario(claude=[{"do": "ok", "script": [], "answer": "CHECKS: fail"}] * 2)
        offline(self, [SHOW, done()])
        code, out = self.job()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["current"], "escalate")

    def test_decision_retry_and_changed_provider_rebuild_from_handoff(self):
        self.route(GROK)
        self.scenario(grok=["needs_decision", "ok"])
        offline(self, [SHOW, done("CHECKS: fail")], [SHOW, done("NEEDS_DECISION: Keep it?")])
        self.assertEqual(self.job()[0], 10)
        self.route()
        code, out = self.baton("continue", "Use mint")
        self.assertEqual(code, 10, out)
        self.assertEqual(self.state()["sessions"], {})
        for n in (2, 3):
            prompt = (self.runs()[0] / f"attempt-{n}.prompt.txt").read_text()
            self.assertIn("Use mint", prompt)
            self.assertIn("Read the recipe", prompt)
        self.route(GROK)
        code, out = self.baton("continue", "Yes")
        self.assertEqual(code, 0, out)
        last = self.calls("grok")[-1]
        self.assertNotIn("-r", last["argv"])
        self.assertIn("The user answered: Use mint", last["prompt"])
        self.assertIn("Keep it?", last["prompt"])

    def test_changed_tag_starts_fresh_with_the_answer(self):
        other = "library/model:Q8_0"
        reply = stream(dict(frame("Done"), model=other), dict(end(), model=other))
        offline(self, [SHOW, done("NEEDS_DECISION: Which fruit?")], [SHOW, reply])
        self.assertEqual(self.job()[0], 10)
        self.route(f"ollama:{other} default")
        code, out = self.baton("continue", "Pears")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["attempts"][-1]["model_id"], other)
        prompt = (self.runs()[0] / "attempt-2.prompt.txt").read_text()
        self.assertIn("Which fruit?", prompt)
        self.assertIn("Pears", prompt)

    def test_stop_then_continue_keeps_completed_edit(self):
        offline(self, [SHOW, calls(("edit_file", {"path": "one", "old": "", "new": "saved"})), "hang"], [SHOW, done()])
        with self.job(wait=False) as proc:
            wait_for(lambda: self.runs() and self.state()["attempts"] and self.state()["attempts"][0]["files"], what="edit")
            pid = self.state()["attempts"][0]["pid"]
            code, out = self.baton("stop")
            self.assertEqual(code, 0, out)
            proc.communicate(timeout=10)
        self.assertFalse(runs.started_at(pid))
        self.assertEqual(self.state()["status"], "stopped")
        self.assertEqual(self.state()["attempts"][0]["tokens"]["output"], 8)
        self.assertEqual(self.baton("continue")[0], 0)
        self.assertEqual((self.project / "one").read_text(), "saved")
        self.assertIn("edited one", (self.runs()[0] / "attempt-2.prompt.txt").read_text())
        self.assertFalse(self.state()["attempts"][-1]["files"])

    def test_denied_and_unavailable_commands_never_count_as_passed(self):
        self.set_config(claude_denied_tools=["Bash(python3 -m unittest *)"])
        offline(self, [SHOW, calls(*[("run_command", {"command": c}) for c in
                                    (TEST, "baton run nested", "pytest; touch bad", "git push", "echo hi > bad", "")]), done()])
        code, out = self.job()
        self.assertEqual(code, 0, out)
        self.assertIn("NOT run", out)
        [att] = self.state()["attempts"]
        self.assertTrue(all(t["blocked"] for t in att["tests"]))
        self.assertIn(TEST, att["not_run"])
        self.assertFalse(att["files"] or att["actions"] or (self.project / "bad").exists())
        root = reader.Project(self.project, self.home)
        with mock.patch.object(ollama_worker, "profile_for", side_effect=AssertionError):
            for rules in ({"allow": [], "deny": []}, {"allow": ["Bash"], "deny": ["Bash(python3:*)"]}):
                self.assertTrue(ollama_worker.run_command(root, rules, TEST)[2])
        with mock.patch.object(sys, "platform", "other"):
            self.assertTrue(ollama_worker.run_command(root, {"allow": ["Bash"], "deny": []}, TEST)[2])

    def test_edits_and_notes_are_confined(self):
        private = self.project / "private"
        private.mkdir()
        (self.project / "outside").symlink_to(self.tmp)
        (self.project / "existing").write_text("mine")
        os.link(self.project / "existing", self.project / "linked")
        root = reader.Project(self.project, private)
        _, dispatch = ollama_worker.tools(root, self.fake, {}, [], None, None)
        for path in ("../bad", str(self.tmp / "bad"), ".git/hooks/post-commit", ".env", ".baton.json",
                     "cred.pem", "private/bad", "outside/bad", "existing"):
            self.assertTrue(dispatch("edit_file", dict(path=path, old="", new="bad"))[1], path)
        self.assertTrue(dispatch("edit_file", dict(path="linked", old="mine", new="bad"))[1])
        self.assertTrue(dispatch("save_progress", dict(file="../bad", content="bad"))[1])
        self.assertFalse((self.tmp / "bad").exists())
        self.assertEqual((self.project / "existing").read_text(), "mine")

    def test_edits_do_not_overwrite_concurrent_changes_or_follow_a_replaced_parent(self):
        root = reader.Project(self.project, self.home)
        folder = self.project / "src"
        folder.mkdir()
        file = folder / "recipe"
        publish = ollama_worker.write

        def other_job(*args):
            other = folder / "new"
            other.write_text("another worker")
            other.replace(file)
            publish(*args)

        for old in ("", "another worker"):
            with mock.patch.object(ollama_worker, "write", other_job), self.assertRaises((reader.No, FileExistsError)):
                ollama_worker.edit(root, "src/recipe", old, "mine")
            self.assertEqual(file.read_text(), "another worker")
            self.assertEqual(list(folder.iterdir()), [file])

        def swap(*args):
            folder.rename(self.project / "moved")
            folder.symlink_to(self.tmp)
            publish(*args)

        with mock.patch.object(ollama_worker, "write", swap):
            ollama_worker.edit(root, "src/added", "", "bounded")
        self.assertFalse((self.tmp / "added").exists())
        self.assertEqual((self.project / "moved/added").read_text(), "bounded")

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox")
    def test_test_stopped_by_the_sandbox_is_not_run(self):
        (self.project / "test_one.py").write_text("""import unittest
class Test(unittest.TestCase):
    def test_write(self):
        open('forbidden', 'w').close()
""")
        offline(self, [SHOW, calls(("run_command", {"command": TEST})), done()])
        code, out = self.job()
        self.assertEqual(code, 0, out)
        [att] = self.state()["attempts"]
        self.assertIn("PermissionError", att["tests"][0]["output_tail"])
        self.assertEqual(att["not_run"], [TEST])
        self.assertFalse((self.project / "forbidden").exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS sandbox")
    def test_real_confined_failing_test_then_retry(self):
        (self.project / ".ENV.private.py").write_text("secret")
        (self.project / "test_one.py").write_text("""import os, unittest
class Test(unittest.TestCase):
    def test_sandbox(self):
        self.assertFalse(os.access('.', os.W_OK))
        self.assertFalse(os.access('.baton.json', os.R_OK))
        with self.assertRaises(PermissionError):
            open('.ENV.private.py').close()
        self.assertFalse(os.access('/dev/null', os.R_OK))
        self.assertNotIn('OPENAI_API_KEY', os.environ)
        with self.assertRaises(PermissionError):
            open('forbidden', 'w')
        with self.assertRaises(PermissionError):
            os.posix_spawn('/usr/bin/true', ['true'], {})
        self.assertEqual(os.environ['BATON_WORKER'], '1')
        self.fail('intentional failure')
""")
        check = ("run_command", {"command": TEST})
        fix = ("edit_file", {"path": "test_one.py", "old": "self.fail('intentional failure')", "new": "pass"})
        create = ("edit_file", {"path": "file", "old": "", "new": "text"})
        offline(self, [SHOW, calls(create, check), done()], [SHOW, calls(fix, check), done()])
        code, out = self.job()
        self.assertEqual(code, 0, (out, self.state()["attempts"][-1]["tests"]))
        self.assertEqual(len(self.state()["attempts"]), 2, self.state()["attempts"][0]["tests"])
        first, last = self.state()["attempts"]
        self.assertEqual(first["outcome"], "checks_failed")
        self.assertIn("intentional failure", first["tests"][0]["output_tail"])
        self.assertEqual(last["tests"][0]["found"]["passed"], 1)
        self.assertFalse(last["tests"][0]["before_edits"])
