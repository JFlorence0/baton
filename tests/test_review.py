"""The independent review, on its own: when it's due, what the reviewer gets, the call, and what is made of the answer."""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAKES, ROOT
from test_footprint import Job, RecordTest, git

sys.path.insert(0, str(ROOT))
from baton import config, reader, review, reviewed, router, runs, tools  # noqa: E402


def finding(file="old.txt", line=1, **more):
    return {"file": file, "line": line, "kind": "bug", "problem": "it is wrong", "fails": "it breaks on empty input", **more}


class ReviewTest(RecordTest):
    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        env = mock.patch.dict(os.environ, {"BATON_CLAUDE": str(FAKES / "claude"), "BATON_CODEX": str(FAKES / "codex"),
                                           "FAKE_DIR": str(self.fake), "CODEX_HOME": str(self.tmp / "user" / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = config.load(self.project)
        self.cfg["review"]["on"] = True

    def job(self, tool="claude", **state):
        job = Job(self.project, **state)
        job.att["tool"] = tool
        return job

    def done(self, tool="claude", **state):
        """A job that added a line to old.txt."""
        job = self.job(tool, **state)
        job.edit("old.txt", "one\nby the job\n")
        return job

    def says(self, *steps):
        (self.fake / "scenario.json").write_text(json.dumps({"review": list(steps)}))

    def calls(self):
        log = self.fake / "calls.jsonl"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def review(self, job):
        return review.review(job.run, self.cfg)

    def unseen(self, record):
        return {u["path"]: u["why"] for u in record["unseen"]}


class WhatItGets(ReviewTest):
    def test_only_this_jobs_own_changes(self):
        self.put("old.txt", "one\nearlier and not committed\n")
        self.put("before.txt", "also earlier\n")
        job = self.job()
        other = self.job()
        other.edit("gone.txt", "a\nanother job was here\n")
        job.edit("old.txt", "one\nearlier and not committed\nby the job\n")
        record = self.review(job)
        prompt = self.calls()[0]["prompt"]
        self.assertIn("\n+by the job", prompt)
        self.assertIn("\n earlier and not committed", prompt)
        for absent in ("+earlier and not committed", "also earlier", "before.txt", "another job was here", "gone.txt"):
            self.assertNotIn(absent, prompt)
        self.assertEqual((record["state"], record["unseen"]), ("done", []))
        self.assertEqual(reviewed.line(record), "Reviewed by gpt-6.2-sol: nothing found")

    def test_every_reason_a_file_is_not_seen(self):
        self.put("shared.txt", "s\n")
        self.put("mode.sh", "x\n")
        self.put("back.txt", "same\n")
        self.put("paused.txt", "p\n")
        self.commit()
        job = self.job()
        job.stop()
        self.put("paused.txt", "changed while stopped\n")
        job.go_on()
        job.att["tool"] = "claude"
        job.edit("old.txt", "one\nby the job\n")
        job.edit(".env", "KEY=hidden-value\n")
        job.edit("blob.bin", before=lambda: self.put("blob.bin", b"\0\1\2"))
        job.edit("huge.txt", "x\n" * 1_100_000)
        job.edit("long.txt", "a long line of text\n" * 9000)
        job.edit("half1.txt", "first half line\n" * 5000)
        job.edit("half2.txt", "other half line\n" * 5000)
        job.edit("trace.log", "ignored\n")
        outside = self.tmp / "outside.txt"
        outside.write_text("x")
        job.told("../outside.txt")
        os.chmod(self.project / "mode.sh", 0o755)
        job.told("mode.sh")
        job.edit("back.txt", "other\n")
        job.edit("back.txt", "same\n")
        self.put("sub/deep.txt", "who did this\n")
        record = self.review(job)
        why = self.unseen(record)
        self.assertEqual(why["sub/deep.txt"], "not sure who changed this")
        self.assertIn("hidden", why[".env"])
        self.assertEqual(why["blob.bin"], "a binary file")
        self.assertEqual(why["huge.txt"], "too big")
        self.assertEqual(why["long.txt"], "its diff is too long to show")
        self.assertEqual(why["half2.txt"] if "half2.txt" in why else why["half1.txt"], "there wasn't room for its diff")
        self.assertEqual(why["trace.log"], "git ignores it")
        self.assertEqual(why["../outside.txt"], "outside the project")
        self.assertEqual(why["mode.sh"], "only its permissions or type changed")
        self.assertNotIn("back.txt", why)
        self.assertNotIn("paused.txt", why)
        self.assertNotIn("old.txt", why)
        self.assertEqual(len(why), 9)
        self.assertTrue(reviewed.line(record).endswith("nothing found, 9 files not seen"))
        prompt = self.calls()[0]["prompt"]
        self.assertIn("- blob.bin: a binary file", prompt)
        self.assertNotIn("hidden-value", prompt)
        self.assertNotIn("changed while stopped", prompt)

    def test_a_file_another_job_changed_too_is_not_shown(self):
        job = self.done()
        other = self.job()
        other.edit("old.txt")  # it edits the same file and leaves it as it was
        record = self.review(job)
        self.assertEqual(self.unseen(record), {"old.txt": "another job changed it too"})
        self.assertEqual(reviewed.line(record), "Not reviewed: no changed file could be shown to it")
        self.assertEqual(self.calls(), [])

    def test_nothing_that_can_be_shown_is_never_nothing_found(self):
        job = self.job()
        job.edit(".env", "A=1\n")
        record = self.review(job)
        self.assertEqual((record["state"], record["skip"]), ("skipped", "no_diff"))
        self.assertTrue(reviewed.line(record).startswith("Not reviewed"))

    def test_a_job_that_changed_nothing_gets_no_line(self):
        job = self.job()
        job.told()
        job.att["actions"].append({"t": time.time(), "ran": "ls", "failed": False})
        self.assertIsNone(self.review(job))
        self.assertNotIn("reviews", job.run.state)
        self.assertEqual(self.calls(), [])

    def test_a_project_that_isnt_in_git_is_skipped_and_says_so(self):
        import shutil
        shutil.rmtree(self.project / ".git")
        job = self.done()
        record = self.review(job)
        self.assertEqual(reviewed.line(record), "Not reviewed: the project isn't in git")

    def test_the_workers_words_never_reach_it(self):
        self.put("CLAUDE.md", "Rule: use tabs.\n")
        self.put("AGENTS.md", "Rule: use tabs.\n")
        job = self.done(task="Add the line", plan_text="PLAN-OF-ALL", part_of_plan="x", repair="REPAIR-WORDS",
                        answers=[{"asked": "WORKER-ASKED", "answer": "Keep them", "at": 0}],
                        tasks={"title": "WORKER-TITLE", "list": [{"text": "WORKER-TASK", "is": "done"}]})
        job.att.update(messages=["WORKER-SAYS"], summary="WORKER-SUMMARY", decided=["WORKER-DECIDED"], already_failing=["WORKER-CLAIM"])
        job.att["tests"].append({"command": "cat > n <<EOF\nWORKER-HEREDOC\nEOF\npytest -q", "failed": False, "before_edits": False,
                                 "output_tail": "3 passed"})
        job.run.note_path.write_text("WORKER-NOTE")
        self.review(job)
        [call] = self.calls()
        said = call["prompt"] + " ".join(call["argv"])
        self.assertNotIn("WORKER-", said)
        self.assertNotIn("REPAIR-WORDS", said)
        for there in ("Add the line", "Keep them", "PLAN-OF-ALL", "expect no more of this work", "pytest -q\n-> passed\n3 passed",
                      "is correct, not a missing part"):
            self.assertIn(there, said)
        self.assertEqual(call["prompt"].count("Rule: use tabs."), 1)

    def test_it_is_told_when_no_test_was_run_and_gets_the_pictures(self):
        job = self.done()
        job.run.add_pictures([("p.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20)])
        self.review(job)
        [call] = self.calls()
        self.assertIn("no test was run", call["prompt"])
        self.assertIn("in this order: p.png", call["prompt"])
        self.assertEqual([p[0] for p in call["pictures"]], ["p.png"])


class TheCall(ReviewTest):
    def test_standalone_codex_uses_the_same_reader_and_plan(self):
        self.cfg["review"].update(on=False, codex="gpt-6-luna low")
        self.says({"do": "says", "text": "answer", "reads": [["read_file", {"path": "old.txt"}]]})
        record = {}
        self.assertEqual(review.codex(self.cfg, record, "judge only", "question"), "answer")
        [call] = self.calls()
        self.assertEqual(call["prompt"], "question")
        self.assertNotEqual(Path(call["cwd"]).resolve(), self.project)
        self.assertEqual(call["api_keys_seen"], [])
        args = call["argv"]
        self.assertEqual(args[args.index("--model") + 1], "gpt-6-luna")
        self.assertEqual(args[args.index("--effort") + 1], "low")
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        for name in ("--files-only", "judge only", "shell_tool", 'approval_policy="never"', "--ignore-user-config"):
            self.assertIn(name, " ".join(args))
        self.assertNotIn("resume", args)
        self.assertEqual(record["tokens"], {"input": 1500, "cached": 4000, "output": 400})
        self.assertTrue(record["counted"])

    def test_standalone_rejects_non_file_tools_and_incomplete_turns(self):
        self.says({"do": "says", "text": "unsafe", "reads": [["git_diff", {}]]},
                  {"do": "cut_off", "text": "partial", "requests": [[50, 100]]})
        record = {}
        self.assertIsNone(review.codex(self.cfg, record, "judge only", "question"))
        self.assertIn("beyond reading", record["why"])
        record = {}
        self.assertIsNone(review.codex(self.cfg, record, "judge only", "question"))
        self.assertEqual(record["skip"], "interrupted")
        self.assertEqual(record["tokens"], {"input": 50, "cached": 100, "output": 40})
        self.assertFalse(record["counted"])

    def test_who_reviews_whom(self):
        for tool, by in (("claude", "codex"), ("grok", "codex"), ("codex", "claude")):
            job = self.done(tool)
            record = self.review(job)
            self.assertEqual((record["tool"], record["state"]), (by, "done"), tool)
            self.assertEqual(record["model"], "gpt-6.2-sol" if by == "codex" else "sonnet")
            self.assertGreater(record["tokens"]["output"], 0)
            self.assertTrue(record["counted"] and record["pid"] and record["ended"])
            self.put("old.txt", "one\n")

    def test_after_a_handover_the_one_that_finished_counts(self):
        job = self.done("claude")
        job.attempt()
        job.att["tool"] = "codex"
        self.assertEqual(self.review(job)["tool"], "claude")

    def test_it_starts_locked_down_in_an_empty_folder(self):
        for tool in ("claude", "codex"):
            self.review(self.done(tool))
            self.put("old.txt", "one\n")
        for call in self.calls():
            args = " ".join(call["argv"])
            self.assertIn("--files-only", args)
            self.assertNotIn("resume", args)
            self.assertNotEqual(Path(call["cwd"]).resolve(), self.project)
            self.assertNotIn("git_", args)

    def test_a_job_gets_one_review(self):
        job = self.done()
        self.review(job)
        self.assertIsNone(self.review(job))
        self.assertEqual(len(self.calls()), 1)

    def test_one_that_was_cut_off_is_done_again_and_stays_in_the_list(self):
        job = self.done()
        job.run.state["reviews"] = [{"state": "running", "pid": None, "pid_started": None}]
        self.review(job)
        self.assertEqual([r["state"] for r in job.run.state["reviews"]], ["cut off", "done"])

    def test_findings_are_saved_open(self):
        self.says({"do": "finds", "findings": [finding(line=2)]})
        record = self.review(self.done("codex"))
        self.assertEqual(record["findings"], [dict(finding(line=2), **{"is": "open", "answer": ""})])
        self.assertEqual(reviewed.line(record), "Reviewed by sonnet: 1 found, 1 open")
        self.assertEqual(reviewed.open_findings(record), record["findings"])

    def test_findings_without_a_file_a_line_or_how_it_fails_are_dropped(self):
        self.put(".env", "A=1\n")
        bad = [finding("nope.txt"), finding(".env"), finding("../x"), finding(line=0), finding(line=None), finding(fails=" "), "text"]
        self.says({"do": "finds", "findings": bad + [finding(str(self.project / "old.txt"), "2", kind="odd", problem="a\nb\x1b")]})
        record = self.review(self.done())
        self.assertEqual(record["dropped"], len(bad))
        [kept] = record["findings"]
        self.assertEqual((kept["file"], kept["line"], kept["kind"], kept["problem"]), ("old.txt", 2, "bug", "a b"))

    def test_a_file_the_job_deleted_can_be_named_and_ten_at_most_are_kept(self):
        self.says({"do": "finds", "findings": [finding("gone.txt")] + [finding(line=n) for n in range(1, 15)]})
        job = self.job()
        job.edit("gone.txt", before=lambda: os.remove(self.project / "gone.txt"))
        record = self.review(job)
        self.assertEqual((len(record["findings"]), record["findings"][0]["file"], record["dropped"]), (10, "gone.txt", 0))

    def test_an_answer_with_words_around_it_is_read(self):
        self.says({"do": "says", "text": 'Looked {carefully}.\n```json\n{"findings": []}\n```'})
        self.assertEqual(self.review(self.done())["state"], "done")

    def skipped(self, code, tool="claude"):
        record = self.review(self.done(tool))
        self.assertEqual((record["state"], record["skip"]), ("skipped", code), record["why"])
        line = reviewed.line(record)
        self.assertTrue(line.startswith("Not reviewed: "), line)
        self.assertNotIn("nothing found", line)
        self.put("old.txt", "one\n")
        return record

    def test_answers_that_cant_be_used(self):
        for step in ({"do": "says", "text": "all good"}, {"do": "says", "text": '{"findings": "none"}'},
                     {"do": "finds", "findings": [finding("nope.txt")]}):
            self.says(step)
            (self.fake / "calls.jsonl").unlink(missing_ok=True)
            self.skipped("unreadable")

    def test_an_error_a_timeout_and_tools_beyond_reading(self):
        self.says("error")
        self.skipped("error")
        (self.fake / "calls.jsonl").unlink()
        self.says("acts")
        self.assertIn("beyond reading", self.skipped("error")["why"])
        (self.fake / "calls.jsonl").unlink()
        self.says("hangs")
        with mock.patch.object(review, "SECONDS", 2):
            self.skipped("time")

    def test_a_missing_tool(self):
        with mock.patch.dict(os.environ, {"BATON_CODEX": str(self.tmp / "nothing")}):
            self.skipped("missing")
        self.assertEqual(self.calls(), [])

    def test_a_limit_during_the_call_is_logged(self):
        self.says("limit")
        record = self.skipped("plan")
        self.assertEqual(reviewed.line(record), "Not reviewed: Codex's plan is out")
        self.assertEqual(runs.last_limit("codex")["resets"], "at 6:12 PM")

    def test_a_plan_that_is_known_to_be_out(self):
        job = self.done(out=["codex"])
        record = self.review(job)
        self.assertEqual(reviewed.line(record), "Not reviewed: Codex's plan is out")
        self.assertEqual(self.calls(), [])

    def test_a_reset_that_is_still_ahead_or_a_full_window(self):
        job = self.job()
        runs.home().mkdir(parents=True, exist_ok=True)
        self.assertFalse(review.plan_out(job.run, "claude", self.cfg))
        runs.log_limit({"tool": "claude", "resets": "in 2 hours", "time": runs.now()})
        self.assertTrue(review.plan_out(job.run, "claude", self.cfg))
        self.assertFalse(review.plan_out(job.run, "claude", self.cfg, time.time() + 3 * 3600))
        (runs.home() / "limits.jsonl").unlink()
        (runs.home() / "app").mkdir()
        window = {"utilization": 1.0, "resetsAt": time.time() + 999}
        (runs.home() / "app" / "claude-usage.json").write_text(json.dumps({"at": time.time(), "info": {"unifiedWindows": {"five_hour": window}}}))
        self.assertTrue(review.plan_out(job.run, "claude", self.cfg))
        self.assertFalse((runs.home() / "checks.jsonl").exists())


class WhenItIsDue(ReviewTest):
    def due(self, route, task="do it", on=True, **state):
        self.cfg["review"]["on"] = on
        job = self.job(route=route, task=task, **state)
        return review.due(job.run, self.cfg)

    def test_the_lists_and_sensitive(self):
        self.assertTrue(self.due("feature"))
        self.assertTrue(self.due("ui"))
        self.assertFalse(self.due("small"))
        self.assertFalse(self.due("art"))
        self.assertTrue(self.due("small", "fix the login page"))  # a word: sensitive wins over the off list
        self.assertTrue(self.due("art", sensitive=True))  # the sorter said so
        self.assertFalse(self.due("small", "fix the login page", sensitive=False))  # what was saved is what counts
        self.assertFalse(self.due("feature", on=False))
        self.assertFalse(self.due("feature", plan_only=True))

    def test_the_router_says_whether_a_task_is_sensitive(self):
        def chosen(task, **answer):
            said = dict({"route": "small", "sure": True}, **answer)
            with mock.patch.object(router, "sort", return_value=(said, "fake")):
                return router.choose(task, self.cfg)["sensitive"]
        self.assertFalse(chosen("tidy up"))
        self.assertTrue(chosen("tidy up", sensitive=True))
        self.assertTrue(chosen("tidy the checkout"))
        self.assertTrue(chosen("tidy up", route="hard"))
        self.assertTrue(router.choose("hard: tidy up", self.cfg)["sensitive"])
        self.assertFalse(router.choose("tidy up", self.cfg, route_flag="bulk")["sensitive"])

    def test_the_config(self):
        self.assertEqual(config.load(self.project)["review"]["on"], True)
        self.put(".baton.json", '{"review": {"on": false, "off_for": []}}')
        own = config.load(self.project)["review"]
        self.assertEqual((own["on"], own["off_for"], own["claude"]), (False, [], "sonnet medium"))
        for wrong in ({"on": "yes"}, {"codex": "sonnet medium"}, {"claude": "gpt-6.2-sol medium"}, {"claude": "sonnet high"},
                      {"on_for": "hard"}, {"off_for": ["hard"]}, {"of": []}):
            self.put(".baton.json", json.dumps({"review": wrong}))
            with self.assertRaises(config.ConfigError, msg=wrong):
                config.load(self.project)
        self.put(".baton.json", '{"review": {"on_for": ["no such route"]}}')
        config.load(self.project)

    def test_it_is_on_by_default_for_the_right_routes(self):
        shipped = json.loads((ROOT / "baton.example.json").read_text())
        self.assertIs(shipped["review"]["on"], True)
        self.cfg = dict(self.cfg, review=shipped["review"])
        for route in ("hard", "feature", "backend", "ui"):
            self.assertTrue(review.due(self.job(route=route, task="do it").run, self.cfg), route)
        for route in ("small", "bulk", "blog", "docs", "art"):
            self.assertFalse(review.due(self.job(route=route, task="do it").run, self.cfg), route)


class TheReader(ReviewTest):
    def ask(self, *calls, flags=("--files-only",)):
        rows = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}] + \
               [{"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": args}} for n, (name, args) in enumerate(calls, 2)]
        p = subprocess.run([sys.executable, "-I", str(ROOT / "baton" / "reader.py"), str(self.project), *flags],
                           input="\n".join(map(json.dumps, rows)), capture_output=True, text=True, timeout=30)
        listed, *said = [json.loads(row)["result"] for row in p.stdout.splitlines()]
        return [t["name"] for t in listed["tools"]], [(r["isError"], r["content"][0]["text"]) for r in said]

    def test_files_only_leaves_three_tools_and_hides_secrets(self):
        self.put(".env", "KEY=hidden-value\n")
        names, said = self.ask(("read_file", {"path": "old.txt"}), ("read_file", {"path": ".env"}), ("search", {"pattern": "hidden-value"}),
                               ("git_status", {}), ("git_diff", {}))
        self.assertEqual(names, list(tools.FILE_TOOLS))
        self.assertEqual([wrong for wrong, _ in said], [False, True, False, True, True])
        self.assertEqual(said[2][1], "(no matches)")
        self.assertEqual(self.ask(flags=())[0], list(tools.READER_TOOLS))

    def test_neither_command_has_a_way_to_write(self):
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in reader.FILE_TOOLS))
        claude = tools.chat_command(config.plan("sonnet medium", self.cfg), self.project, "i", self.cfg, files_only=True)
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertEqual(claude[claude.index("--allowedTools") + 1:claude.index("--strict-mcp-config")],
                         [f"mcp__project__{t}" for t in tools.FILE_TOOLS])
        self.assertEqual(claude[claude.index("--permission-mode") + 1], "dontAsk")
        codex = tools.chat_command(config.plan("gpt-6.2-sol medium", self.cfg), self.project, "i", self.cfg, files_only=True)
        self.assertEqual(codex[codex.index("--sandbox") + 1], "read-only")
        self.assertIn('approval_policy="never"', codex)
        self.assertIn("shell_tool", codex)
        self.assertNotIn("--add-dir", claude + codex)


class TheLine(unittest.TestCase):
    def test_the_words_on_the_card(self):
        base = {"model": "gpt-6.2-sol", "tool": "codex", "unseen": [], "dropped": 0}
        found = [{"is": "fixed"}, {"is": "rejected"}, {"is": "open"}]
        for more, want in (({"state": "running"}, "Being reviewed by gpt-6.2-sol"),
                           ({"state": "fixing", "findings": found[:2]}, "Reviewed by gpt-6.2-sol: 2 found, being fixed"),
                           ({"state": "done", "findings": []}, "Reviewed by gpt-6.2-sol: nothing found"),
                           ({"state": "done", "findings": found}, "Reviewed by gpt-6.2-sol: 3 found, 1 fixed, 1 rejected, 1 open"),
                           ({"state": "done", "findings": found[:1] * 2, "unseen": [{}]}, "Reviewed by gpt-6.2-sol: 2 found, 2 fixed, 1 file not seen"),
                           ({"state": "done", "numbers": {"found": 2, "fixed": 2, "unseen": 3}}, "Reviewed by gpt-6.2-sol: 2 found, 2 fixed, 3 files not seen"),
                           ({"state": "skipped", "skip": "plan"}, "Not reviewed: Codex's plan is out"),
                           ({"state": "skipped", "skip": "time", "why": ""}, "Not reviewed: the reviewer took too long")):
            self.assertEqual(reviewed.line(dict(base, **more)), want)
        self.assertEqual(reviewed.line(None), "")


if __name__ == "__main__":
    unittest.main()
