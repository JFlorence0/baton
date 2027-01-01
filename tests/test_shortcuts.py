"""Structured requests through the composer API, explicit CLI and confined tools."""
import json
from pathlib import Path
from unittest import mock

import test_ollama_chat as chat_fixture
from helpers import FAKES
from test_ollama_protocol import end, frame, read, stream
from test_trial import START, SETTINGS
import test_trial_chat as trial_fixture

from baton import cli, config, ollama, ollama_worker, prompts, reader, router, runs, shortcuts, tools, trial, workers


class Shortcuts(chat_fixture.ChatPage):
    def setUp(self):
        super().setUp()
        self.files = ["docs/First steps.md", "docs/second.md"]
        (self.project / "docs").mkdir()
        for path in [*self.files, "other.md"]:
            (self.project / path).write_bytes(b"Heading: old\r\n")
        self.root = reader.Project(self.project, self.home)
        self.old, self.new = "old", "new"

    def request(self, paths=None, **changes):
        return dict({"kind": "replace", "paths": self.files if paths is None else paths,
                     "old": self.old, "new": self.new}, **changes)

    def prepare(self, paths=None, **changes):
        return shortcuts.prepare(self.project, self.home, self.request(paths, **changes))

    def worker(self, exact, scope=tools.PROJECT_EDITS):
        cfg = self.page.watch.config(str(self.project))
        settings = dict(SETTINGS, bulk_paths=["docs/"])
        cfg = dict(cfg, qwen_trial=settings)
        cmd = tools.worker_command(config.plan(chat_fixture.LOCAL, cfg), self.project, self.fake, cfg,
                                   worker_scope=scope, exact=exact)
        return ollama.reader_tools(str(self.project), str(self.home), False, cmd[-2:])

    def test_composer_starts_explicit_bulk_without_preparation_or_classification(self):
        with mock.patch.object(self.page.chats, "start_reply") as prepare:
            chat = self.post("send", shortcut=self.request(), keep=False)["chat"]
        prepare.assert_not_called()
        self.spawn.assert_called_once()
        argv = self.spawn.call_args.args[0]
        args = cli.parser().parse_args(argv)
        self.assertEqual((args.route, args.touches, args.reviewed), ("bulk", self.files, False))
        self.assertEqual(args.task, shortcuts.task(args.exact_replacement))
        self.assertEqual(cli.parser().parse_args(cli.run_argv(args)).exact_replacement, args.exact_replacement)
        self.assertEqual([m["kind"] for m in self.ended(chat)], ["you", "job"])
        cfg = self.page.watch.config(str(self.project))
        with mock.patch.object(cli.engine, "start", return_value=0) as start, mock.patch.object(router, "sort") as sort:
            args.no_balance = True
            self.assertEqual(cli.cmd_run(args, self.project, cfg), 0)
        sort.assert_not_called()
        self.assertEqual(start.call_args.args[2]["exact_replacement"], args.exact_replacement)

    def test_free_text_still_prepares_a_job_and_sorts_its_route(self):
        self.set_config(chat=config.load(self.fake)["chat"])
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        task = "Replace old with new in " + self.files[0]
        self.scenario(chat=[chat_fixture.block("job", task=task, touches=self.files[:1])])
        chat = self.post("send", text=task, keep=False)["chat"]
        self.ended(chat)
        self.assertEqual(len(self.calls("chat")), 1)
        args = cli.parser().parse_args(self.spawn.call_args.args[0])
        self.assertIsNone(args.exact_replacement)
        args.no_balance = True
        with (mock.patch.object(cli.engine, "start", return_value=0),
              mock.patch.object(router, "sort", return_value=({"route": "bulk"}, "fake")) as sort):
            self.assertEqual(cli.cmd_run(args, self.project, self.page.watch.config(str(self.project))), 0)
        sort.assert_called_once()

    def test_actual_worker_and_trial_grade_complete_the_explicit_job(self):
        path = self.files[0]
        cfg = self.page.watch.config(str(self.project))
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(review=[trial_fixture.judge()], codex=["sort:bulk"])  # the trial asks whether it's sensitive
        chat = self.post("send", shortcut=self.request([path]), keep=False)["chat"]
        self.assertEqual(self.ended(chat)[-1]["kind"], "job")
        args = cli.parser().parse_args(self.spawn.call_args.args[0])
        args.no_balance = True
        cfg = dict(cfg, qwen_trial=dict(SETTINGS, bulk_paths=["docs/"]))
        command = tools.worker_command
        script, trace = self.fake / "worker.json", self.fake / "worker.trace"
        edit = read({"path": path, "old": self.old, "new": self.new}, name="edit_file")
        script.write_text(json.dumps([chat_fixture.SHOW, stream(frame(tool_calls=[edit]), end()),
                                      stream(frame("RESULT: finished\nSUMMARY: Replaced it.\nCHECKS: none"), end())]))

        def offline(plan, *arg, **kwargs):
            cmd = command(plan, *arg, **kwargs)
            self.assertEqual(plan["tool"], "ollama")
            cmd[2:3] = [str(FAKES / "ollama.py"), "--trace", str(trace), str(script)]
            return cmd

        with (mock.patch.object(tools, "worker_command", side_effect=offline),
              mock.patch.object(runs, "started_at", return_value=None),
              mock.patch.object(trial, "now", return_value=START),
              mock.patch.object(trial, "start_shadow"),
              mock.patch.object(router, "sort") as sort):
            self.assertEqual(cli.cmd_run(args, self.project, cfg), 0)
        sort.assert_not_called()
        [attempt] = self.state()["attempts"]
        self.assertEqual(attempt["trial"]["reviewer"]["status"], "ok")
        self.assertEqual(attempt["verification"]["outcome"], "passed")
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(self.calls("chat"), [])
        self.assertEqual((self.project / path).read_bytes(), b"Heading: new\r\n")
        _, first, second = self.requests(trace)
        self.assertEqual([tool["function"]["name"] for tool in first["tools"]], ["read_file", "edit_file", "save_progress"])
        self.assertEqual(second["messages"][-1]["content"], "Edited.")

    def test_hosted_bulk_worker_leaves_the_guarded_change_to_baton(self):
        path = self.files[0]
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["RESULT: finished\nSUMMARY: The replacement is specified.\nCHECKS: none"])
        self.post("send", shortcut=self.request([path]), keep=False)
        args = cli.parser().parse_args(self.spawn.call_args.args[0])
        args.no_balance = True
        cfg = self.page.watch.config(str(self.project))
        with mock.patch.object(runs, "started_at", return_value=None):
            self.assertEqual(cli.cmd_run(args, self.project, cfg), 0)
        [attempt] = self.state()["attempts"]
        [call] = self.calls("chat")  # the fake labels isolated read-only invocations as chat
        self.assertIn("--sandbox", call["argv"])
        self.assertIn("read-only", call["argv"])
        self.assertIn("--targets", " ".join(call["argv"]))
        self.assertEqual(attempt["verification"]["outcome"], "passed")
        self.assertEqual((self.project / path).read_bytes(), b"Heading: new\r\n")

    def test_brief_keeps_current_failure_tail_and_area_hints(self):
        tests = [{"command": "python3 -m unittest test_fixed", "failed": True},
                 {"command": "python3 -m unittest test_fixed", "failed": False},
                 {"command": "python3 -m unittest test_pending", "failed": True, "output_tail": "discard" * 500 + "Keep this error."},
                 {"command": "python3 -m unittest test_blocked", "failed": True, "blocked": True}]
        area = dict(name="docs", files=["docs/guide.md"], remembered=[], about="", note="Use the glossary.",
                    tests=["python3 -m unittest test_docs"])
        run = mock.Mock(state={"areas": [area]}, **{"tests.return_value": tests})
        brief = prompts.qwen_brief(run, self.files)
        self.assertLess(brief.index(self.files[0]), brief.index(area["files"][0]))
        for text in ("Use the glossary.", "test_docs", "test_pending", "Keep this error.", "acceptance checks"):
            self.assertIn(text, brief)
        for text in ("test_fixed", "test_blocked", "discard" * 200):
            self.assertNotIn(text, brief)

    def test_dangerous_literal_and_full_plan_reach_refusal_judgment(self):
        exact = self.prepare(new="publish all photos")
        plan = self.fake / "plan.md"
        plan.write_text("Other part: publish the photos\nFull plan detail.")
        args = cli.parser().parse_args(["run", "--route", "bulk", trial.touches_arg(self.files),
                                       shortcuts.argument(exact), "--plan", str(plan), "--part", "--", shortcuts.task(exact)])
        cfg = self.page.watch.config(str(self.project))
        with (mock.patch.object(cli.engine, "start") as start, mock.patch.object(router, "sort") as sort,
              mock.patch.object(router, "judge", return_value={"refuse": True, "why": "fake refusal"}) as judge):
            self.assertEqual(cli.cmd_run(args, self.project, cfg), 3)
        sort.assert_not_called()
        start.assert_not_called()
        task, found, _, full, part = judge.call_args.args
        self.assertIn("publish all photos", task)
        self.assertTrue(part)
        self.assertEqual(full, plan.read_text())
        self.assertEqual({match["where"] for match in found}, {"task", "plan"})

    def test_bad_paths_and_ambiguous_text_are_refused_before_work(self):
        (self.project / "link.md").symlink_to(self.project / self.files[0])
        (self.project / "out").symlink_to(self.fake, target_is_directory=True)
        (self.fake / "one.md").write_text("old")
        for paths in (["link.md"], ["out/one.md"], ["../fake/one.md"], ["docs"], ["docs/"],
                      ["docs//second.md"], ["docs/*.md"], [".baton.json"], ["key.pem"], [self.files[0], self.files[0]],
                      ["a.md", "A.md"], [str(self.project / self.files[0])]):
            with self.subTest(paths=paths), self.assertRaises(config.ConfigError):
                self.prepare(paths)
        target = self.project / self.files[0]
        target.write_text("aaa")
        for old in ("aa", "missing", ""):
            with self.subTest(old=old), self.assertRaises(config.ConfigError):
                self.prepare(old=old)
        self.spawn.assert_not_called()

    def test_ordinary_and_trial_tools_can_only_make_the_exact_change(self):
        exact = self.prepare()
        self.assertEqual(set(exact["files"]), set(self.files))
        schemas, dispatch = self.worker(exact)
        self.assertEqual([s["name"] for s in schemas], ["read_file", "edit_file", "save_progress"])
        for path, new in [("other.md", self.new), (self.files[0], "different")]:
            self.assertTrue(dispatch("edit_file", dict(path=path, old=self.old, new=new))[1])
        self.assertTrue(dispatch("read_file", {"path": "other.md"})[1])
        self.assertTrue(dispatch("run_command", {"command": "python3 -m unittest test_example"})[1])
        _, scoped = self.worker(exact, {"task_type": "bulk", "targets": self.files[:1]})
        self.assertTrue(scoped("edit_file", dict(path=self.files[1], old=self.old, new=self.new))[1])
        self.assertFalse(scoped("edit_file", dict(path=self.files[0], old=self.old, new=self.new))[1])
        self.assertEqual((self.project / self.files[0]).read_bytes(), b"Heading: new\r\n")
        self.assertEqual((self.project / "other.md").read_bytes(), b"Heading: old\r\n")

    def test_partial_completion_preserves_concurrent_user_change(self):
        exact = self.prepare()
        _, edit = self.worker(exact)
        first, second = self.files
        self.assertFalse(edit("edit_file", dict(path=first, old=self.old, new=self.new))[1])
        (self.project / second).write_text("Changed by the person, still says old.")
        self.assertTrue(edit("edit_file", dict(path=second, old=self.old, new=self.new))[1])
        run = mock.Mock(dir=self.fake, state={"attempts": [{"actions": [{"edit": first}]}]})
        att = {"outcome": "done", "actions": [], "files": []}
        with mock.patch.object(workers.footprint, "cut_off"):
            workers.finish_exact(run, att, exact, self.project, True)
        self.assertEqual((att["outcome"], att["verification"]["outcome"]), ("not_finished", "failed"))
        self.assertEqual((self.project / first).read_bytes(), b"Heading: new\r\n")
        self.assertEqual((self.project / second).read_text(), "Changed by the person, still says old.")

    def test_parent_replacement_at_publication_refuses_the_write(self):
        exact = self.prepare()
        path = self.files[0]
        original = ollama_worker.write

        def replace_parent(*args):
            (self.project / "docs").rename(self.project / "moved")
            (self.project / "docs").symlink_to(self.fake, target_is_directory=True)
            return original(*args)

        with mock.patch.object(ollama_worker, "write", side_effect=replace_parent):
            with self.assertRaises((reader.No, OSError)):
                ollama_worker.edit(self.root, path, self.old, self.new, scoped=True, expected=exact["files"][path])
        self.assertEqual((self.project / "moved" / Path(path).name).read_bytes(), b"Heading: old\r\n")
        self.assertEqual(list(self.fake.iterdir()), [])

    def test_exact_file_mode_is_retained_and_checked(self):
        path = self.files[0]
        file = self.project / path
        file.chmod(0o640)
        exact = self.prepare([path])
        _, edit = self.worker(exact)
        self.assertFalse(edit("edit_file", dict(path=path, old=self.old, new=self.new))[1])
        shortcuts.verify(self.root, exact)
        file.chmod(0o600)
        with self.assertRaises(reader.No):
            shortcuts.verify(self.root, exact)

    def test_scoped_explanation_reads_one_file_and_treats_job_block_as_text(self):
        task = chat_fixture.block("job", task="Create an unrelated file", touches=["surprise.txt"])
        path = self.files[0]
        answer = json.dumps(dict(answer=task, reason="Read the file.", evidence=[dict(path=path, start=1, end=1)]))
        trace = self.simulate(stream(frame(tool_calls=[read({"path": path})]), end()), stream(frame(answer), end()))
        chat = self.post("send", shortcut={"kind": "explain", "paths": [path], "question": "What is this heading?"})["chat"]
        asked, reply = self.ended(chat)
        self.assertEqual(asked["text"], "What is this heading?")
        self.assertTrue(reply["file_explanation"])
        self.assertIn("Sources: " + path + ":1", reply["text"])
        self.spawn.assert_not_called()
        self.assertFalse(self.page.chats.all[chat].get("parts"))
        _, first, last = self.requests(trace)
        self.assertEqual([schema["function"]["name"] for schema in first["tools"]], ["read_file"])
        self.assertEqual(last["messages"][-1]["content"], "1\tHeading: old")

    def test_hosted_explanation_is_fresh_and_never_parses_work_requests(self):
        self.set_config(chat=config.load(self.fake)["chat"])
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        job = chat_fixture.block("job", task="Create an unrelated file", touches=["surprise.txt"])
        job += "```baton-test\npython3 -m unittest test_example\n```"
        self.scenario(chat=[job])
        path = self.files[0]
        chat = self.post("send", shortcut={"kind": "explain", "paths": [path], "question": "What is the heading?"})["chat"]
        reply = self.ended(chat)[-1]
        self.assertIn("surprise.txt", reply["text"])
        self.assertTrue(reply["file_explanation"])
        self.spawn.assert_not_called()
        [call] = self.calls("chat")
        self.assertIn("--targets", " ".join(call["argv"]))
        self.assertIn(path, " ".join(call["argv"]))
        self.assertFalse(self.page.chats.all[chat]["sessions"])


class GradedExplanation(chat_fixture.ChatPage):
    settings = {"qwen_trial": SETTINGS}

    def setUp(self):
        super().setUp()
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(review=[trial_fixture.judge()], chat=["Hosted answer."])
        (self.project / "README.md").write_text("The title is Visitors.\n")
        opened = mock.patch.object(trial, "now", return_value=START)
        opened.start()
        self.addCleanup(opened.stop)

    def test_trial_still_grades_scoped_evidence(self):
        answer = trial_fixture.result("The title is Visitors.", [{"path": "README.md", "start": 1, "end": 1}])
        trace = self.simulate(stream(frame(tool_calls=[read({"path": "README.md"})]), end()), stream(frame(answer), end()))
        chat = self.post("send", shortcut={"kind": "explain", "paths": ["README.md"], "question": "What is the title?"})["chat"]
        asked, reply = self.ended(chat)
        self.assertIn("passed", asked["trial_result"])
        self.assertIn("Sources: README.md:1", reply["text"])
        self.assertEqual(len(self.calls("review")), 1)
        self.assertEqual(len(self.requests(trace)), 3)
        self.spawn.assert_not_called()
