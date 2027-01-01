"""Exercise the saved-history boundary without starting any provider."""
import copy
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import LOCAL, LOCAL_MODEL, OTHER_MODEL

from baton import benchmark, config, qwen_failures as failures, trial, update

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
SECRET = "private-sentinel-source-or-log"


def grade(total=8, *, usable=True, evidence=2):
    return dict(correctness=total - evidence - 4, evidence=evidence, completeness=2, scope=2,
                usable_as_is=usable, handoff_appropriate=True, reason=SECRET,
                problem="none" if usable else "correctness", correction=None if usable else SECRET)


def local(**values):
    return dict(dict(n=1, tool="ollama", model=LOCAL_MODEL, launched=True, outcome="done"), **values)


def hosted(n, outcome, **values):
    return dict(dict(n=n, tool="codex", launched=True, outcome=outcome), **values)


class History(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name) / SECRET
        self.home = Path(folder.name) / "home"
        env = patch.dict(os.environ, BATON_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.cfg = config.load(self.project)
        self.cfg["qwen_trial"] = dict(starts_at="2026-01-01T00:00:00Z")

    def event(self, kind="worker", task="bulk", *, outcome="done", judgment=None, status="ok", **extra):
        ids = dict(attempt=1) if kind == "worker" else dict(turn="turn") if kind == "chat" else {}
        event = trial.begin(self.cfg, kind, task, SECRET, at=NOW, **ids)
        if "reviewer" in event:
            event["reviewer"]["status"] = status
        return dict(event, outcome=outcome, judgment=judgment, **extra)

    def worker(self, *attempts, status="done", **extra):
        return dict(project=str(self.project), id=SECRET, status=status, route="bulk", attempts=list(attempts), **extra)

    def chat(self, *attempts, timing="reply", event=None, **turn):
        return dict(project=str(self.project), id=SECRET, title=SECRET, messages=[
            dict(id="turn", kind="you", text=SECRET, attempts=list(attempts),
                 timing={"outcome": timing}, qwen_trial=event, **turn)
        ])

    def test_combined_review_and_grade_update_with_hosted_retries(self):
        event = self.event(judgment=grade(7), outcome="handoff", handoff_reason=SECRET)
        event["reviewer"]["review_ref"] = event["event_id"]
        review = dict(state="done", trial_event_id=event["event_id"],
                      findings=[dict(is_ignored=SECRET, file=SECRET, problem=SECRET, **{"is": "open"})])
        first = self.worker(local(trial=event, outcome="not_finished"), hosted(2, "error"),
                            hosted(3, "done", launched=False), status="error", reviews=[review], updated=2)
        old, = failures.observe([first], [])
        self.assertEqual(old["category"], "rejected_grade")
        self.assertEqual(old["takeover"], "unfinished")
        self.assertTrue(old["grade"]["combined"])
        self.assertEqual(old["findings"]["open"], 1)
        self.assertIn("finding", old["signals"])
        latest = copy.deepcopy(first)
        latest["attempts"].append(hosted(4, "done"))
        latest.update(updated=3, status="done")
        current, = failures.observe([latest, first, latest], [])
        self.assertEqual(current["takeover"], "finished")
        self.assertEqual(current["final_result"], "finished")
        for key in ("pattern_id", "occurrence_id"):
            self.assertEqual(old[key], current[key])
        self.assertEqual(benchmark.failures([first, latest], []),
                         [dict(task="bulk", stop="low_grade", takeover="finished", count=1)])

    def test_worker_grades_and_independent_checks(self):
        self.assertEqual(failures.observe([self.worker(local(trial=self.event(judgment=grade(8))))], []), [])
        event = self.event(judgment=grade(8, usable=False, evidence=1), outcome="handoff")
        observation, = failures.observe([self.worker(local(trial=event))], [])
        self.assertEqual(observation["grade"]["problem"], "correctness")
        self.assertFalse(observation["grade"]["below_eight"])
        broken = self.event(judgment=dict(grade(), total=SECRET), outcome="handoff")
        missing = self.event(status="unavailable", outcome="handoff")
        for event, category in [(broken, "invalid_grade"), (missing, "missing_grade")]:
            row, = failures.observe([self.worker(local(trial=event), status="not_finished")], [])
            self.assertEqual(row["category"], category)
        unsampled = self.event(status="unsampled")
        self.assertEqual(failures.observe([self.worker(local(trial=unsampled))], []), [])
        row, = failures.observe([self.worker(local(trial=unsampled, outcome="checks_failed"), status="checks_failed")], [])
        self.assertEqual((row["category"], row["check"], row["grade"]["status"]), ("failed_check", "tests", "unsampled"))
        self.assertNotIn("missing_grade", row["signals"])

    def test_grade_revision_replaces_evidence_for_the_same_occurrence(self):
        original = self.event(judgment=grade(7), outcome="handoff")
        revised = dict(original, judgment=grade(8), outcome="done")
        earlier = self.worker(local(trial=original), updated=1)
        later = self.worker(local(trial=revised), hosted(2, "done"), updated=2)
        first, = failures.observe([earlier], [])
        final, = failures.observe([later, earlier], [])
        self.assertEqual(first["occurrence_id"], final["occurrence_id"])
        self.assertEqual((final["category"], final["grade"]["total"]), ("takeover", 8))
        self.assertEqual(failures.observe([earlier, self.worker(local(trial=revised), updated=2)], []), [])

    def test_chat_acceptance_and_verified_citations(self):
        simple = self.event("chat", "simple_chat", judgment=grade(7, evidence=1), outcome="answer")
        self.assertEqual(failures.observe([], [self.chat(local(outcome="said"), event=simple)]), [])
        row, = failures.observe([], [self.chat(local(outcome="said"), hosted(2, "said"), event=simple)])
        self.assertTrue(row["grade"]["accepted"])
        self.assertIn("below_eight", row["signals"])
        for task in ("project_qa", "script_qa"):
            rejected = self.event("chat", task, judgment=grade(8, evidence=1), outcome="handoff", citation_check="passed")
            row, = failures.observe([], [self.chat(local(outcome="said"), event=rejected, timing="no_reply")])
            self.assertFalse(row["grade"]["accepted"])
            self.assertEqual(row["grade"]["problem"], "evidence")
        good = self.event("chat", "project_qa", judgment=grade(), outcome="answer")
        self.assertEqual(failures.observe([], [self.chat(local(outcome="said"), event=good)]), [])
        invalid = dict(good, outcome="handoff", citation_check="failed")
        row, = failures.observe([], [self.chat(local(outcome="said"), event=invalid)])
        self.assertEqual((row["category"], row["check"], row["grade"]["accepted"]), ("failed_check", "citations", False))

    def test_ordinary_chats_and_legacy_turns(self):
        for plan, details, task in [("first", {}, "chat"), ("simple", {}, "simple_chat"),
                                    ("first", {"explanation": {"paths": [SECRET]}}, "project_qa")]:
            chat = self.chat(local(plan=plan, outcome="error", stopped="timed_out"), hosted(2, "said"), **details)
            row, = failures.observe([], [chat])
            self.assertEqual((row["task"], row["category"], row["takeover"]), (task, "infrastructure", "finished"))
        chat = self.chat(local(outcome="error"), explanation={"paths": [SECRET]}, timing="no_reply")
        chat["replies"] = [dict(turn="turn", attempt=1, model=LOCAL)]
        row, = failures.observe([], [chat])
        self.assertEqual(row["check"], "citations")
        event = self.event("chat", "project_qa", outcome="handoff", status="unavailable",
                           stopped="timed_out", handoff_to=SECRET)
        chat = self.chat(event=event, timing="no_reply")
        start, = failures.observe([], [chat])
        self.assertEqual(start["takeover"], "none")
        self.assertTrue(start["handoff_requested"])
        later = copy.deepcopy(chat)
        later["messages"][0]["qwen_trial"]["takeover"] = dict(tool="codex", finished=True, model=SECRET)
        after, = failures.observe([], [chat, later, later])
        self.assertEqual((after["occurrence_id"], after["takeover"]), (start["occurrence_id"], "finished"))
        modern = self.chat(local(outcome="error"), hosted(2, "said"), event=later["messages"][0]["qwen_trial"])
        row, = failures.observe([], [modern])
        self.assertEqual(after["occurrence_id"], row["occurrence_id"])

    def test_launch_and_history_exclusions(self):
        for attempt in [local(launched=False, stopped="tool_error", outcome="error"),
                        local(model="../invalid", outcome="error"),
                        local(model_id=OTHER_MODEL, outcome="error"),
                        local(outcome="pending", stopped="tool_error")]:
            self.assertEqual(failures.observe([self.worker(attempt)], []), [])
        for extra in (dict(plan_only=True), dict(binned=True), dict(cleared=True)):
            self.assertEqual(failures.observe([self.worker(local(outcome="error"), **extra)], []), [])
        waiting = self.event("chat", "project_qa", outcome="pending", status="pending")
        bypass = self.chat(local(stopped="queue_expired", outcome="error"), event=waiting)
        reroute = self.chat(event=None, local_chat={"model": LOCAL, "outcome": "rerouted"})
        shadow = self.worker(trial_shadow=self.event("shadow", "shadow_route", outcome="error"))
        self.assertEqual(failures.observe([shadow], [bypass, reroute, self.chat(event=waiting)]), [])
        state = self.worker(local(outcome="interrupted", stopped="stopped"), status="stopped")
        row, = failures.observe([state], [])
        self.assertEqual((row["category"], row["final_result"]), ("cancelled", "cancelled"))
        event = self.event("chat", "simple_chat", status="interrupted", outcome="interrupted")
        row, = failures.observe([], [self.chat(local(outcome="said"), event=event, timing="stopped", stop_requested=True)])
        self.assertEqual(row["category"], "cancelled")
        self.assertNotIn("infrastructure", row["signals"])
        state = self.worker(local(outcome="not_finished", scope_refused=True, model=LOCAL))
        row, = failures.observe([state], [])
        self.assertEqual(row["category"], "scope_refused")

    def test_ordinary_review_association_ends_at_the_successor(self):
        def review(at, state):
            return dict(state="done", timing=dict(started=at), findings=[{"is": state, "problem": SECRET}])

        initial = local(timing=dict(started=10))
        successor = hosted(2, "done", timing=dict(started=20))
        state = self.worker(initial, successor, reviews=[review(13, "rejected"), review(15, "fixed"), review(25, "open")])
        row, = failures.observe([state], [])
        self.assertEqual(row["findings"], dict(open=0, fixed=1, rejected=1))
        self.assertEqual((row["category"], row["takeover"], row["repair_outcome"]), ("finding", "finished", "fixed"))
        self.assertEqual(failures.observe([self.worker(initial, reviews=[review(13, "rejected")])], []), [])

    def test_safe_projection_from_corrupt_and_private_history(self):
        event = self.event(judgment=grade(7), outcome="handoff", handoff_to=SECRET,
                           handoff_reason=SECRET, stopped={"text": SECRET}, ollama_version=SECRET,
                           runner_version=[SECRET])
        attempt = local(trial=event, outcome="not_finished", model_id=LOCAL_MODEL, detail=SECRET,
                        session=SECRET, prompt=SECRET, messages=[SECRET], files=[SECRET], errors=[SECRET],
                        responses=[{"model": SECRET}], verification={"version": SECRET},
                        timing={"started": SECRET})
        state = self.worker(attempt, status="not_finished", task=SECRET, plan_text=SECRET, diff=SECRET,
                            reviews=[[], None, dict(tool=SECRET, trial_event_id=[SECRET], findings=SECRET)])
        invalid_chat = dict(id=SECRET, project=str(self.project), messages=[None, [], dict(
            kind="you", id="turn", attempts=[None], qwen_trial=dict(event, model=LOCAL))])
        row, = failures.observe([None, [], state], [None, invalid_chat])
        self.assertNotIn(SECRET, json.dumps(row))
        self.assertEqual(row["baton_fingerprint"], update.RUNNING)
        self.assertEqual(row["confirmed_model"], LOCAL_MODEL)
        self.assertIsNone(row["ollama_version"])
        self.assertIsNone(row["runner_version"])
        self.assertIsNone(row["verifier_version"])
        self.assertRegex(row["occurrence_id"], r"^[0-9a-f]{64}$")
        self.assertRegex(row["pattern_id"], r"^[0-9a-f]{64}$")

    def test_deleted_ownership_and_no_state_creation(self):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            benchmark.show(SimpleNamespace(failures=True, lessons=False, repair=False), self.cfg)
        self.assertEqual(json.loads(stdout.getvalue()), dict(version=1, failures=[]))
        self.assertFalse(self.home.exists())
        job = self.home / "runs" / "job"
        job.mkdir(parents=True)
        state = self.worker(local(outcome="error"), status="error")
        state.update(id="job", updated=1, task=SECRET)
        (job / "state.json").write_text(json.dumps(state))
        corrupt = self.home / "runs" / "corrupt"
        corrupt.mkdir()
        (corrupt / "state.json").write_text(json.dumps(dict(state, id=[], created=[])))
        chats = self.home / "chats"
        chats.mkdir()
        chat = dict(id="bin", project=str(self.project), deleted=True, messages=[dict(job="job")])
        chat_file = chats / "bin.json"
        chat_file.write_text(json.dumps(chat))
        self.assertEqual(benchmark.failures(*benchmark.visible(str(self.project))), [])
        chat["deleted"] = False
        chat_file.write_text(json.dumps(chat))
        before = {p: p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}
        self.assertEqual(benchmark.failures(*benchmark.visible(str(self.project))),
                         [dict(task="bulk", stop="error", takeover="none", count=1)])
        self.assertEqual({p: p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}, before)
