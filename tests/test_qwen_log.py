"""Private storage against temporary history and simulated local processes."""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from unittest import mock

from helpers import FAKES, LOCAL_MODEL, OTHER_MODEL, ROOT
from test_cleared import ClearedTest
from test_deleting import Opened
from test_ollama_chat import ChatPage, LOCAL, QUESTION
from test_ollama_protocol import end, frame, stream

from baton import benchmark, cleared, cli, deleting, qwen_failures, qwen_log as log, runs, update


class Log(Opened, ClearedTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.folder = log.directory(self.project)
        self.cases = self.folder / log.CASES
        self.markdown = self.folder / log.MARKDOWN

    def worker(self, name="private-job", outcome="error"):
        run = runs.Run(self.make_run(name, reviews=[]))
        a = run.state["attempts"][0]
        a.update(tool="ollama", model=LOCAL_MODEL, model_id=None, launched=True, outcome=outcome)
        run.state.update(status=outcome, attempts=[a])
        run.write_state()
        return run

    def chat_with(self, *jobs):
        turn = dict(id="private-turn", kind="you", text="private prompt", n=1, at=self.now,
                    attempts=[dict(n=1, tool="ollama", model=LOCAL_MODEL, outcome="error")])
        return self.make_chat("private-chat", deleted=None, steps=[], parts=None, messages=[turn], spent=list(jobs))

    def stored(self):
        return json.loads(self.cases.read_text())

    def command(self, action, code=0):
        args = cli.parser().parse_args(["qwen-failures", action])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(log.show(args, self.project), code)
        return out.getvalue()

    def test_boundary_history_permissions_and_unknown_versions(self):
        run = self.worker()
        chat = self.chat_with()
        history = {p: p.read_bytes() for p in (chat, run.dir / "state.json")}
        self.command("list")
        self.command("sync")
        log.capture(run.state)
        self.assertFalse(self.folder.exists())
        other = self.worker("other")
        other.state["project"] += "-elsewhere"
        other.write_state()
        fresh = self.worker("new", "done")
        log.launched(fresh.state["attempts"][0])
        fresh.write_state()
        log.capture(fresh.state)
        self.assertEqual(self.folder, self.home / "qwen" / benchmark.digest(str(self.project)))
        self.assertEqual(log.directory(self.project / "sub" / ".."), self.folder)
        for path in [self.folder.parent, self.folder, *self.folder.iterdir()]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
        data = self.stored()
        self.assertEqual(len(data["occurrences"]), 2)
        self.assertEqual(data["history"], "visible")
        self.assertIn("Ollama unknown", self.markdown.read_text())
        for action in ("init", "list", "sync"):
            self.assertEqual(self.command(action), self.markdown.read_text())
            self.assertEqual(self.stored(), data)
        for path, content in history.items():
            self.assertEqual(path.read_bytes(), content)
        for private in ("private-", "private prompt", str(self.project), "zzmarker"):
            self.assertNotIn(private, self.cases.read_text() + self.markdown.read_text())

    def test_launch_versions_and_takeover(self):
        r = self.worker()
        a = r.state["attempts"][0]
        log.launched(a)
        log.response(a, dict(model=a["model"], ollama_version="not safe", runner_version=True))
        self.assertIsNone(a["runner_version"])
        self.assertIsNone(a["ollama_version"])
        log.response(a, dict(model=a["model"], ollama_version="1.2.3", runner_version=3))
        a.update(verification=dict(version=2), handoff="private handoff")
        r.write_state()
        log.capture(r.state)
        row, = self.stored()["occurrences"].values()
        self.assertEqual(row["baton_fingerprint"], update.RUNNING)
        self.assertEqual((row["runner_version"], row["verifier_version"], row["ollama_version"]), (3, 2, "1.2.3"))
        self.assertTrue(row["handoff_requested"])
        self.assertFalse(row["takeover_launched"])
        stale = runs.Run(r.dir)
        r.state["attempts"].append(dict(n=2, tool="codex", launched=True, outcome="done"))
        r.state["status"] = "done"
        r.write_state()
        log.capture(stale.state)
        self.command("sync")
        current, = self.stored()["occurrences"].values()
        self.assertEqual(current["occurrence_id"], row["occurrence_id"])
        self.assertEqual(current["takeover"], "finished")
        self.assertEqual(self.stored()["patterns"][row["pattern_id"]]["count"], 1)

    def test_parallel_processes_reload_before_update(self):
        self.command("init")
        script = """
import sys
from baton import qwen_log as log, runs, benchmark
project, name = sys.argv[1:]
path = runs.home() / 'runs' / name
path.mkdir(parents=True)
runs.save_private(path / 'state.json', dict(id=name, project=project, status='error', route='bulk', task='',
    updated=1, attempts=[dict(tool='ollama', model=__LOCAL_MODEL__, launched=True, n=1, outcome='error')]))
with log.locked(project) as store:
    data = log.reconcile(store, project)
    records = store.records(log.REPRODUCTIONS)
    key = benchmark.digest([1, project, 'worker', name, None, 1])
    assert key in data['occurrences']
    records[key] = {'version': 1}
    store.save_records(log.REPRODUCTIONS, records)
""".replace("__LOCAL_MODEL__", repr(LOCAL_MODEL))
        (self.home / "runs").mkdir()
        writers = [subprocess.Popen([sys.executable, "-c", script, str(self.project), str(i)], cwd=ROOT)
                   for i in range(6)]
        self.assertEqual([p.wait(timeout=20) for p in writers], [0] * 6)
        data = self.stored()
        group, = data["patterns"].values()
        self.assertEqual(group["count"], 6)
        with log.locked(self.project) as store:
            self.assertEqual(set(store.records(log.REPRODUCTIONS)), set(data["occurrences"]))
        self.assertEqual(self.markdown.read_text(), log.render(data))

    def test_recovered_chat_interruption_is_not_a_model_failure(self):
        path = self.chat_with()
        chat = json.loads(path.read_text())
        turn = chat["messages"][0]
        turn.update(direct=False, timing=dict(version=1))
        local = turn["attempts"][0]
        local.update(outcome=None, effort="default")
        log.launched(local)
        runs.save_private(path, dict(chat, busy=True))
        self.open()
        row, = self.stored()["occurrences"].values()
        self.assertEqual((row["category"], row["final_result"]), ("infrastructure", "interrupted"))
        self.open()
        self.assertEqual(list(self.stored()["occurrences"]), [row["occurrence_id"]])

    def test_unlaunched_and_unsupported_work_cannot_initialize(self):
        run = self.worker()
        a = run.state["attempts"][0]
        log.launched(a)
        for values in (dict(launched=False), dict(launched=True, outcome=None),
                       dict(outcome="error", model_id=OTHER_MODEL)):
            a.update(values)
            run.write_state()
            log.capture(run.state)
            self.assertFalse(self.folder.exists())

    def test_capture_another_tag_only_confirms_a_matching_response(self):
        run = self.worker()
        attempt, = run.state["attempts"]
        attempt["model"] = OTHER_MODEL
        log.launched(attempt)
        log.response(attempt, dict(model=LOCAL_MODEL, runner_version=2))
        self.assertIsNone(attempt["model_id"])
        self.assertIsNone(attempt["runner_version"])
        log.response(attempt, dict(model=OTHER_MODEL))
        run.write_state()
        log.capture(run.state)
        row, = self.stored()["occurrences"].values()
        self.assertEqual((row["requested_model"], row["confirmed_model"]), (OTHER_MODEL, OTHER_MODEL))

    def test_damaged_source_cannot_destroy_authored_work(self):
        run = self.worker()
        self.command("init")
        case, = self.stored()["occurrences"]
        with log.locked(self.project) as store:
            store.save_records(log.REPRODUCTIONS, {case: dict(version=1)})
        (run.dir / "state.json").write_text("{")
        self.command("sync")
        with log.locked(self.project) as store:
            self.assertFalse(store.visible_records(log.REPRODUCTIONS, self.stored()))
        run.write_state()
        self.command("sync")
        with log.locked(self.project) as store:
            self.assertIn(case, store.visible_records(log.REPRODUCTIONS, self.stored()))

    def test_sync_recovers_a_failed_first_capture_only_after_completion(self):
        self.worker("historical")
        run = self.worker("fresh", "pending")
        attempt = run.state["attempts"][0]
        log.launched(attempt)
        run.write_state()
        self.command("sync")
        self.assertFalse(self.folder.exists())
        attempt["outcome"] = run.state["status"] = "done"
        run.write_state()
        with mock.patch.object(log.Store, "save", side_effect=OSError("private error")):
            log.capture(run.state)
        self.assertFalse(self.cases.exists())
        self.command("sync")
        self.assertEqual(len(self.stored()["occurrences"]), 1)
        self.assertEqual(self.markdown.read_text(), log.render(self.stored()))

    def test_clear_while_owned_job_is_unreadable_or_still_starting(self):
        run = self.worker()
        path = self.chat_with(run.id, "late")
        self.command("init")
        ids = self.stored()["occurrences"]
        with log.locked(self.project) as store:
            store.save_records(log.REPRODUCTIONS, {key: dict(version=1) for key in ids})
        (run.dir / "state.json").write_text("{")
        cleared.clear_chat(path)
        run.write_state()
        late = self.worker("late")
        log.launched(late.state["attempts"][0])
        late.write_state()
        log.capture(late.state)
        self.command("sync")
        self.assertFalse(self.stored()["occurrences"])
        with log.locked(self.project) as store:
            self.assertFalse(store.records(log.REPRODUCTIONS))

    def test_failed_render_during_clear_does_not_leave_deleted_cases_on_display(self):
        run = self.worker()
        self.command("init")
        case, = self.stored()["occurrences"]
        with log.locked(self.project) as store:
            store.save_records(log.REPRODUCTIONS, {case: dict(version=1)})
        with mock.patch.object(log, "render", side_effect=OSError("interrupted")):
            cleared.clear_run(run.dir)
        for file in self.folder.iterdir():
            self.assertNotIn(case, file.read_text())
        self.command("sync")
        self.assertEqual(self.markdown.read_text(), log.render(self.stored()))

    def test_clear_with_truncated_cases_prunes_support_and_recovers_other_cases(self):
        run = self.worker()
        self.worker("other")
        self.command("init")
        ids = set(self.stored()["occurrences"])
        with log.locked(self.project) as store:
            store.save_records(log.REPRODUCTIONS, {key: dict(version=1) for key in ids})
        self.cases.write_text('{"version":1,')
        cleared.clear_run(run.dir)
        kept, = self.stored()["occurrences"]
        with log.locked(self.project) as store:
            self.assertEqual(list(store.records(log.REPRODUCTIONS)), [kept])
        self.assertNotIn((ids - {kept}).pop(), self.markdown.read_text())

    def test_interrupted_markdown_and_corrupt_json(self):
        self.command("init")
        self.worker()
        replace = os.replace

        def interrupt(src, dst, **kwargs):
            if dst == log.MARKDOWN:
                raise OSError("private error")
            return replace(src, dst, **kwargs)

        with mock.patch.object(os, "replace", side_effect=interrupt):
            self.assertNotIn("private error", self.command("sync", 2))
        self.assertEqual(len(self.stored()["occurrences"]), 1)
        self.assertIn("0 occurrences", self.markdown.read_text())
        self.assertFalse(list(self.folder.glob(".writing-*")))
        self.command("sync")
        self.assertEqual(self.markdown.read_text(), log.render(self.stored()))
        self.cases.write_text('{"private-corruption"')
        self.assertNotIn("private-corruption", self.command("list", 2))
        self.command("sync")
        data = self.stored()
        row, = data["occurrences"].values()
        row["category"] = "private-corruption"
        self.cases.write_text(json.dumps(data))
        self.assertNotIn("private-corruption", self.command("list"))
        self.command("sync")
        self.assertNotIn("private-corruption", self.cases.read_text())
        self.cases.write_text('{"version":999}')
        self.command("sync", 2)
        self.assertEqual(self.cases.read_text(), '{"version":999}')

    def test_link_rejection_and_lock_timeout(self):
        target = self.tmp / "sentinel"
        target.write_text("private target")
        self.home.mkdir()
        for path in (self.folder.parent, self.folder):
            path.symlink_to(self.project)
            self.command("init", 2)
            path.unlink()
            path.mkdir()
        self.command("init")
        for name in ("store.lock", log.CASES, log.MARKDOWN):
            path = self.folder / name
            original = path.read_bytes()
            for hard in (True, False):
                path.unlink()
                if hard:
                    os.link(target, path)
                else:
                    path.symlink_to(target)
                self.command("init", 2)
                self.assertEqual(target.read_text(), "private target")
                path.unlink()
                path.write_bytes(original)
        run = self.worker()
        with log.locked(self.project):
            start = time.monotonic()
            log.capture(run.state)
            self.assertLess(time.monotonic() - start, 2)

    def test_bin_before_mark_late_save_restore_and_crash_clear(self):
        run = self.worker()
        self.chat_with(run.id)
        pilot = self.home / "pilot.json"
        pilot.write_text('{"revoked":true}')
        self.open()
        before = self.views()
        self.command("init")
        initial = self.stored()
        ids = sorted(initial["occurrences"])
        self.assertEqual(len(ids), 2)
        with log.locked(self.project) as store:
            store.save_records(log.REPRODUCTIONS, {ids[0]: dict(version=1)})
            store.save_records(log.LESSONS, {"f"*64: dict(occurrence_ids=ids, status="active")})
        chat = self.chats.all["private-chat"]
        with self.chats.lock:
            self.bin.put_away(chat, dict(files=[], count=0, ignored=[]))
        self.assertNotIn("binned", runs.Run(run.dir).state)
        self.assertFalse(self.stored()["occurrences"])
        with log.locked(self.project) as store:
            self.assertFalse(store.visible_records(log.REPRODUCTIONS, self.stored()))
            self.assertFalse(store.visible_records(log.LESSONS, self.stored()))
        late = threading.Thread(target=log.capture, args=(run.state,))
        with self.chats.lock:
            late.start()
            late.join(2)
            self.assertFalse(late.is_alive())
        self.assertFalse(self.stored()["occurrences"])
        self.bin.mark_runs()
        self.bin.restore(str(self.project), [chat["id"]])
        self.assertEqual(self.stored(), initial)
        with log.locked(self.project) as store:
            self.assertIn(ids[0], store.records(log.REPRODUCTIONS))
        with self.chats.lock:
            self.bin.put_away(chat, dict(files=[], count=0, ignored=[]))
        self.now += deleting.KEPT + 1
        with mock.patch.object(cleared, "_remove", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.bin.sweep()
        self.open()
        self.bin.sweep()
        self.now -= deleting.KEPT + 1
        log.capture(run.state)
        self.assertEqual(self.views(), before)
        self.assertEqual(pilot.read_text(), '{"revoked":true}')
        for key in ids:
            for file in self.folder.iterdir():
                self.assertNotIn(key, file.read_text())

    def test_direct_clears_drop_only_the_affected_support(self):
        r, other = self.worker(), self.worker("other")
        path = self.chat_with(r.id)
        self.command("init")
        rows = self.stored()["occurrences"]
        self.assertEqual(len(rows), 3)
        with log.locked(self.project) as store:
            store.save_records(log.LESSONS, {"a"*64: dict(occurrence_ids=list(rows), status="active", evidence=list(rows))})
        cleared.clear_chat(path)
        log.capture(r.state)
        keep, = self.stored()["occurrences"]
        with log.locked(self.project) as store:
            lesson, = store.records(log.LESSONS).values()
            self.assertEqual(lesson, dict(occurrence_ids=[keep], status="candidate"))
        cleared.clear_run(other.dir)
        self.command("sync")
        self.assertEqual(self.stored()["occurrences"], {})
        with log.locked(self.project) as store:
            self.assertEqual(store.records(log.LESSONS), {})


class Automatic(ChatPage):
    settings = {"simple_chat": LOCAL}

    def test_metadata_failure_does_not_trigger_a_handoff(self):
        self.simulate(stream(frame("A projection algorithm."), end()))
        with mock.patch.object(qwen_failures, "_version", side_effect=ValueError("private error")):
            self.assertEqual(self.ended(self.say(QUESTION))[-1]["text"], "A projection algorithm.")
        self.cloud.assert_not_called()

    def test_storage_failure_does_not_retry_or_change_answer(self):
        trace = self.simulate(stream(frame("A projection algorithm."), end()))
        with mock.patch.object(log.Store, "save", side_effect=OSError("private error")):
            chat = self.say(QUESTION)
            self.assertEqual(self.ended(chat)[-1]["text"], "A projection algorithm.")
        self.assertEqual(len(self.requests(trace)), 2)
        self.cloud.assert_not_called()

    def test_ordinary_handoff(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Hosted answer."])
        self.simulate("disconnect")
        self.assertEqual(self.ended(self.say(QUESTION))[-1]["text"], "Hosted answer.")
        row, = log.read(self.project)["occurrences"].values()
        self.assertEqual(row["task"], "simple_chat")
        self.assertEqual(row["takeover"], "finished")
        self.assertTrue(row["handoff_requested"])

    def test_file_explanation_requires_verified_citations(self):
        self.set_config(chat={"first": LOCAL, "backup": LOCAL})
        (self.project / "guide.md").write_text("Private test line")
        self.simulate(stream(frame("An answer without any citations"), end()))
        chat = self.post("send", shortcut=dict(kind="explain", paths=["guide.md"], question="What is here?"))["chat"]
        self.ended(chat)
        row, = log.read(self.project)["occurrences"].values()
        self.assertEqual((row["task"], row["check"]), ("project_qa", "citations"))
        self.assertNotIn("guide.md", json.dumps(row))
        self.cloud.assert_not_called()
