"""Deleted chats that are cleared away: the same totals, and none of the text (baton/cleared.py)."""
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import card, chats, cleared, config, counting, dashboard, overview, proof, runs, usage, watch  # noqa: E402

MARK = "zzmarker"


class ClearedTest(BatonTest):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"BATON_HOME": str(self.home), "CODEX_HOME": str(self.tmp / "codex")})
        patch.start()
        self.addCleanup(patch.stop)
        self.project = self.project.resolve()  # as a baton started in it names it
        self.now = time.time()
        self.plans = 0

    def word(self, where):
        return f"{MARK}-{where}"

    def make_run(self, run_id, chat="c1", status="done", **more):
        """A run as baton saves one, with a marker word in every place that holds text."""
        w = self.word
        folder = self.home / "runs" / run_id
        folder.mkdir(parents=True)
        att = {
            "n": 1, "plan": "first", "tool": "claude", "model": "sonnet", "effort": "medium", "model_id": "claude-sonnet-5",
            "started": "2026-01-01T10:00:00", "ended": "2026-01-01T10:05:00", "session": w("session"), "outcome": "limit",
            "detail": w("detail"), "summary": w("summary"), "tokens": {"input": 1200, "cached": 3400, "output": 560},
            "extra": {"compaction": {"input": 10, "cached": 20, "output": 30}}, "counted": True, "finished": self.now - 60,
            "files": [f"{w('file')}.py"], "tests": [{"command": w("test"), "failed": True, "before_edits": False}],
            "messages": [w("message")], "said_at": [self.now], "errors": [w("error")], "blocked": [w("blocked")],
            "actions": [{"t": self.now, "edit": w("edit")}, {"t": self.now, "ran": w("ran"), "failed": False}],
            "not_run": [f"pytest tests/test_{w('notrun')}.py"], "run_yourself": [w("yourself")],
            "already_failing": [w("already")], "missing": [w("missing")],
            "now": w("now"), "warning": w("warning"), "refused": w("refused"), "blind": w("blind"), "pictures": [w("picture")],
            "limit": {"raw": w("raw"), "resets": w("resets")}, "migrations": [{"file": w("mig"), "command": w("migcmd")}],
            "plan_usage": {"at": self.now - 30, "info": {"note": w("info"), "unifiedWindows": {
                "five_hour": {"utilization": 0.4, "resetsAt": self.now + 3600, "label": w("label")}}}},
        }
        review = {
            "state": "done", "skip": None, "why": "", "tool": "codex", "model": "gpt-6.2-sol", "effort": "medium", "model_id": "gpt-6.2-sol",
            "started": "2026-01-01T10:05:00", "ended": "2026-01-01T10:06:00", "pid": 999999, "pid_started": w("pidstarted"),
            "tokens": {"input": 700, "cached": 800, "output": 90}, "extra": {}, "counted": True, "dropped": 2, "untested": True,
            "findings": [{"file": f"{w('found')}.py", "line": 3, "kind": "bug", "problem": w("problem"), "fails": w("fails"), "is": how,
                          "answer": w("why")} for how in ("fixed", "fixed", "rejected", "open")],
            "unseen": [{"path": f"{w('unseen')}.py", "why": w("reason")}, {"path": f"{w('unseen2')}.py", "why": w("reason")}],
        }
        none = {"findings": [], "unseen": [], "dropped": 0, "untested": False}
        reviews = [dict(review, **none, state="cut off", counted=False), dict(review, **none, state="running", tokens={"input": 0, "cached": 0, "output": 0}),
                   review, dict(review, **none, state="skipped", skip="error", why=w("errorwords"), tool="claude", model="sonnet",
                                extra={"compaction": {"input": 1, "cached": 2, "output": 3}})]
        state = {
            "reviews": reviews, "id": run_id, "project": str(self.project), "task": w("task"), "route": "feature", "reason": w("reason"),
            "plan_text": w("plantext"), "status": status, "pid": None, "started": "2026-01-01T10:00:00",
            "updated": "2026-01-01T10:05:00", "created": self.now - 100, "current": "first", "sessions": {"first": w("sid")},
            "out": [], "failed_checks": {}, "attempts": [att, dict(att, n=2, plan="backup", tool="codex", outcome="done", fixes=True, tests=[
                {"command": w("test2"), "failed": False, "before_edits": False}])],
            "limits": [{"tool": "claude", "raw": w("raw"), "resets": w("resets"), "time": "2026-01-01T10:05:00"}],
            "warnings": [w("warn")], "decision": w("decision"), "message": w("said"), "counted": runs.COUNTED,
            "areas": [{"name": "sharing", "about": w("about"), "files": [w("areafile")], "remembered": []}],
            "balance": {"shifted": True, "setting": "on", "line": "balance: " + w("balance"), "numbers": {}, "checks": []},
            "answers": [{"asked": w("asked"), "answer": w("answer"), "at": self.now}], "tasks": {"title": w("title"), "list": [
                {"text": w("todo"), "is": "done"}]}, "refusal_check": [w("check")], "repair": w("repair"), "unsure": w("unsure"),
            "missing": [w("missing")], "check": [w("check2")], "pictures": [w("picture")], **more,
        }
        (folder / "state.json").write_text(json.dumps(state))
        event = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Grep", "input": {"pattern": w("grep")}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": w("read")}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": w("edited")}}]}}
        (folder / "events.jsonl").write_text(json.dumps({"attempt": 1, "event": json.dumps(event)}) + "\n")
        for name in ("handoff.md", "note.md", "plan.md", "tasks.md", "attempt-1.prompt.txt", "attempt-1.stderr",
                     "changes.json", "changes.diff.json", "start/base.json", "pictures/picture-1.png", "undo/changes.patch"):
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text(w(name))
        jobs = self.home / "jobs"
        jobs.mkdir(exist_ok=True)
        (jobs / f"{run_id}.log").write_text(w("joblog"))
        (jobs / f"{run_id}.exit").write_text("0")
        return folder

    def make_chat(self, chat_id="c1", **more):
        w = self.word
        folder = self.home / "chats"
        (folder / chat_id).mkdir(parents=True)
        (folder / chat_id / "picture-1.png").write_text(w("chatpicture"))
        chat = {
            "id": chat_id, "project": str(self.project), "title": w("chattitle"), "created": self.now - 500, "updated": self.now - 50,
            "count": 3, "messages": [{"id": "m1", "n": 1, "kind": "you", "at": self.now, "text": w("you"), "direct": False}],
            "sessions": {"first": {"id": w("chatsession")}}, "reported": {"x": w("reported")}, "busy": None, "first_back": 0,
            "keep": True, "from": "c0", "parts": {"title": w("parts")}, "steps": [{"task": w("step")}], "plan": {"run": w("planrun")},
            "replies": [{"at": self.now - 40, "model": "opus high", "size": 90000, "input": 4000, "cached": 80000, "output": 300,
                         "minutes": 90, "showing": True, "used": True, "extra": {"helpers": {"input": 5, "cached": 6, "output": 7}}},
                        {"at": self.now - 20, "model": "opus high", "size": None, "input": None, "cached": None, "output": None,
                         "minutes": None, "showing": False, "used": False}],
            "deleted": {"at": self.now - 15 * 86400}, **more,
        }
        path = folder / f"{chat_id}.json"
        path.write_text(json.dumps(chat))
        return path

    def limits(self):
        runs.log_limit({"tool": "claude", "raw": self.word("raw"), "resets": self.word("resets"), "model": "sonnet", "run": "r1",
                        "time": runs.now()})
        runs.log_limit({"tool": "codex", "raw": self.word("chatraw"), "resets": self.word("chatresets"), "run": "chat c1",
                        "time": runs.now()})
        runs.log_limit({"tool": "codex", "raw": "kept words", "resets": "at 5pm", "run": "another", "time": "2026-01-01T00:00:00"})

    def leftovers(self):
        """Every place under ~/.baton, names included, that still has a marker word in it."""
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*")
                      if MARK in p.name or (p.is_file() and MARK.encode() in p.read_bytes()))

    def views(self):
        cfg = config.load(str(self.project))
        stats = overview.stats(str(self.project))
        used = usage.view(str(self.project), cfg=cfg, now=self.now)
        # What is different on purpose: the text of a run, and the words of its limit and balance messages
        totals = used.split("\nLast ")[0]
        totals = [line.split(" (resets ")[0] for line in totals.splitlines()]
        totals = "\n".join(line for line in totals if MARK not in line and runs.GONE not in line)
        data = dashboard.collect(str(self.project), cfg, self.now)
        numbers = [{k: v for k, v in r.items() if k not in ("task", "answer", "proof", "balance_line", "gone")} for r in data["runs"]]
        plans = [dict(p, hit=p["hit"] and p["hit"]["at"]) for p in data["plans"]]
        return {"stats": stats, "usage": totals, "runs": numbers, "plans": plans, "calls": data["calls"], "checks": data["checks"]}

    def clear_everything(self):
        for folder in (self.home / "runs").iterdir():
            cleared.clear_run(folder)
        for path in (self.home / "chats").glob("*.json"):
            cleared.clear_chat(path)


class Cleared(ClearedTest):
    def test_the_totals_stay_the_same_and_no_text_is_left(self):
        self.make_run("r1")
        self.make_run("r2", status="needs_decision")
        self.make_run("r3", status="running")  # its baton is gone, so it counts as interrupted
        self.make_chat()
        self.limits()
        runs.log_check({"at": self.now - 10, "project": str(self.project), "model": "haiku", "effort": "low",
                        "tokens": {"input": 1, "cached": 2, "output": 3}})
        (self.home / "dashboard.html").write_text(self.word("page"))
        before = self.views()
        self.assertIn("before first edit", before["stats"])
        self.assertIn("with an area", before["stats"])
        self.assertIn("chats in baton app: 2 replies", before["stats"])
        self.assertTrue(self.leftovers())
        self.clear_everything()
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.views(), before)
        self.assertEqual(sorted(p.name for p in (self.home / "runs" / "r1").iterdir()), ["state.json"])
        self.assertFalse((self.home / "chats" / "c1").exists())
        self.assertFalse((self.home / "dashboard.html").exists())
        self.assertEqual(list((self.home / "jobs").iterdir()), [])
        self.assertEqual(json.loads((self.home / "runs" / "r3" / "state.json").read_text())["status"], "interrupted")
        self.assertIn("kept words", (self.home / "limits.jsonl").read_text())  # another run's limit keeps its wording

    def test_a_review_keeps_its_numbers_and_no_words_or_file_names(self):
        folder = self.make_run("r1")
        before = self.views()
        self.assertRegex(before["stats"], r"gpt-6.2-sol +1 +0 +4 +2 +1 +1 +0 +1 +1k +2k +180\n")  # the two that were cut off count apart
        self.assertRegex(before["stats"], r"sonnet +0 +0 +0 +0 +0 +0 +1 +0 +700 +800 +90\n")
        self.assertIn("didn't see every changed file, 2 files in all", before["stats"])
        self.assertIn("cut off before the end: 2 reviews", before["stats"])
        self.assertIn("fix turns after a review: 1 · input 1k · cached 3k · output 560", before["stats"])
        self.assertRegex(before["usage"], r"\+ reviews +4 +2k +2k +270\n")
        cleared.clear_run(folder)
        self.assertEqual(self.views(), before)
        saved = json.loads((folder / "state.json").read_text())
        self.assertNotIn(MARK, json.dumps(saved))
        self.assertTrue(saved["attempts"][1]["fixes"])
        self.assertEqual([(r["state"], r["skip"]) for r in saved["reviews"]], [("cut off", None), ("cut off", None), ("done", None), ("skipped", "error")])
        self.assertEqual(saved["reviews"][2], {
            "state": "done", "skip": None, "tool": "codex", "model": "gpt-6.2-sol", "effort": "medium", "model_id": "gpt-6.2-sol",
            "started": "2026-01-01T10:05:00", "ended": "2026-01-01T10:06:00", "tokens": {"input": 700, "cached": 800, "output": 90},
            "extra": {}, "counted": True, "numbers": {"found": 4, "fixed": 2, "rejected": 1, "open": 1, "dropped": 2, "unseen": 2}})
        shown = proof.show(runs.Run(folder), config.load(str(self.project)))
        self.assertIn("Reviewed by gpt-6.2-sol: 4 found, 2 fixed, 1 rejected, 1 open, 2 files not seen", shown)
        self.assertIn("Not reviewed: the reviewer hit an error", shown)

    def test_views_show_that_the_chat_was_deleted_and_hide_it_from_lists(self):
        self.make_run("20260101-100000-aaaa", status="error")
        self.make_run("20260101-100000-bbbb", status="error", binned=True)
        self.set_config(areas={"sharing": {"files": ["share.py"]}})
        for cleared_now in (False, True):
            if cleared_now:
                cleared.clear_run(self.home / "runs" / "20260101-100000-bbbb")
            project, cfg = str(self.project), config.load(str(self.project))
            last = usage.view(project, cfg=cfg, now=self.now).split("\nLast ")[1]
            deleted = next(line for line in last.splitlines() if line.endswith("20260101-100000-bbbb"))
            self.assertIn(runs.GONE, deleted)
            self.assertIn("passed, 1 not run", deleted)
            self.assertNotIn("bbbb", overview.status(project))
            self.assertEqual([r.id[-4:] for r in overview.unfinished(project)], ["aaaa"])
            run = runs.Run(self.home / "runs" / "20260101-100000-bbbb")
            shown = proof.show(run, cfg)
            self.assertIn(runs.GONE, shown)
            self.assertNotIn(MARK, shown)
            page = next(r for r in dashboard.collect(project, cfg, self.now)["runs"] if r["id"] == run.id)
            self.assertEqual((page["task"], page["answer"], page["gone"]), (runs.GONE, "", True))
            self.assertNotIn(MARK, json.dumps(page))
            code, out = self.baton("show", "20260101-100000-bbbb")
            self.assertEqual(code, 0, out)
            self.assertNotIn(MARK, out)
            code, out = self.baton("dismiss", "20260101-100000-bbbb")
            self.assertNotIn(MARK, out)
            self.baton("dismiss", "--undo", "20260101-100000-bbbb")
            code, out = self.baton("areas")
            self.assertEqual(code, 0, out)
        code, out = self.baton("continue", "20260101-100000-bbbb")
        self.assertEqual(code, 1, out)
        self.assertIn("deleted chat", out)

    def test_a_plain_continue_with_only_deleted_runs_finds_nothing(self):
        self.make_run("r1", status="error", binned=True)
        code, out = self.baton("continue")
        self.assertEqual(code, 1, out)
        self.assertIn("nothing unfinished", out)

    def test_the_app_readers_accept_a_cleared_run_and_chat(self):
        folder = self.make_run("r1", status="stopped")
        path = self.make_chat()
        cleared.clear_run(folder)
        cleared.clear_chat(path)
        seen = watch.Watch()
        run = seen.runs()[0]
        for made in (seen.detail(run), seen.card(run), watch.brief(run), card.full(run)):
            self.assertNotIn(MARK, json.dumps(made, default=str))
        app = chats.Chats(seen)
        self.assertEqual((app.listed(str(self.project), {}), app.deleting.listed(str(self.project)), app.runs()), ([], [], []))
        with self.assertRaises(chats.No):
            app.shown(str(self.project), "c1")
        self.assertEqual(counting.chats()[0]["replies"][0]["input"], 4000)

    def test_clearing_again_after_a_crash_finishes_the_job(self):
        folder = self.make_run("r1")
        path = self.make_chat()
        with mock.patch.object(cleared, "_remove", side_effect=OSError("crash")):
            for again in (lambda: cleared.clear_run(folder), lambda: cleared.clear_chat(path)):
                with self.assertRaises(OSError):
                    again()
        saved = (folder / "state.json").read_text(), path.read_text()
        self.assertTrue((folder / "events.jsonl").exists())
        self.clear_everything()
        self.assertEqual(((folder / "state.json").read_text(), path.read_text()), saved)  # nothing is worked out again
        self.assertEqual(self.leftovers(), [])

    def test_a_shared_plan_stays_until_it_is_let_go(self):
        folder = self.make_run("r1")
        cleared.clear_run(folder, keep_plan=True)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["plan.md", "state.json"])
        cleared.clear_run(folder)
        self.assertEqual(self.leftovers(), [])

    def test_a_run_that_is_still_going_is_refused(self):
        folder = self.make_run("r1", status="running", pid=os.getpid(), pid_started=runs.started_at(os.getpid()))
        with self.assertRaises(ValueError):
            cleared.clear_run(folder)
        self.assertTrue((folder / "events.jsonl").exists())

    def test_a_limit_is_not_logged_while_the_file_is_rewritten(self):
        self.limits()
        with runs.limits_lock():
            adding = threading.Thread(target=runs.log_limit, args=({"tool": "grok", "run": "late"},))
            adding.start()
            adding.join(0.2)
            self.assertTrue(adding.is_alive())
        adding.join(5)
        self.assertIn("late", (self.home / "limits.jsonl").read_text())


if __name__ == "__main__":
    unittest.main()
