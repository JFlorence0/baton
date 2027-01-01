"""Offline journey accounting. No provider, network or local server is needed."""
import json
import shutil
import unittest
from unittest import mock

from helpers import FAKES
from test_ollama_chat import ChatPage, LOCAL, QUESTION
from test_ollama_protocol import end, frame, stream
from test_onward import Pretend, block, job, parts
from test_review_jobs import WORK, FOUND, fix
import test_trial_workers as fixtures

from baton import chats, cleared, config, engine, jobs, measurements as m, router, runs, tools, trial, workers


def usage(n):
    return dict(input=n, cached=2, output=1)


class Journey(unittest.TestCase):
    def setUp(self):
        # Reuse the bounded edit fixture, its temporary Git project and all three fake providers.
        case = self.case = fixtures.TrialWorkers()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(shutil.rmtree, case.tmp)
        case.project = case.project.resolve()
        self.cfg = config.load(case.project)
        self.at = 100
        case.patch(mock.patch.object(m, "now", side_effect=lambda: self.at))
        case.patch(mock.patch.object(runs, "_next", None))

    def test_sort_queue_edit_grade_and_takeover(self):
        case = self.case
        case.local.append(case.step())
        case.scenario(review=[case.score(correctness=2)], codex=["ok"])
        launch, attempt = tools.launch, workers.attempt
        lengths = iter([10, 3, 9])

        def sort(*args):
            self.at += 2
            return json.dumps(dict(route="feature", sure=True, sensitive=False, reason="sorter sentinel")), None, usage(10)

        def queued(run, key, plan, *args, **kwargs):
            if key == "trial":  # Part 3 supplies the queue, here it waits exactly five seconds
                timing = run.state["timing"]
                m.waiting(timing, "local_queue", self.at)
                self.at += 5
                m.waiting(timing, None, self.at)
            return attempt(run, key, plan, *args, **kwargs)

        def timed(*args, **kwargs):
            self.at += next(lengths)
            return launch(*args, **kwargs)

        with (mock.patch.object(tools, "ask", side_effect=sort), mock.patch.object(tools, "launch", side_effect=timed),
              mock.patch.object(runs.time, "time", side_effect=lambda: self.at),
              mock.patch.object(workers, "attempt", side_effect=queued)):
            choice = router.choose(fixtures.TASK, self.cfg)
            choice["touches"] = [fixtures.TARGET]
            self.assertEqual(engine.start(self.cfg, case.project.resolve(), choice), 0)
        state = case.state()
        [call] = runs.sorter_calls()
        self.assertEqual((call["run"], call["timing"]["ended"]), (state["id"], 102))
        self.assertEqual(state["created"], 102)
        self.assertEqual(m.elapsed(state), dict(total=29, human=0, elapsed=29))
        self.assertEqual(m.phases(state), dict(routing=2, local_queue=5, worker=10, grade=3, takeover=9))
        self.assertEqual(state["timing"]["terminal"], 129)
        self.assertEqual(state["attempts"][0]["timing"]["started"], 107)
        bill = m.hosted(state)
        self.assertEqual((bill["input"], bill["cached"], bill["output"]), (1520, 4022, 441))
        self.assertTrue(bill["complete"])
        self.assertFalse(bill["legacy"])
        self.assertNotIn("sorter sentinel", json.dumps([call, state["timing"], bill]))

    def test_combined_review_has_one_clock_and_one_charge(self):
        case = self.case
        case.set_config(review={"on": True})
        case.local.append(case.step())
        case.scenario(review=[case.score(findings=[])])
        self.assertEqual(case.job(), 0)
        state = case.state()
        [review] = state["reviews"]
        by = state["attempts"][0]["trial"]["reviewer"]
        self.assertEqual(by["review_ref"], review["trial_event_id"])
        self.assertEqual(set(m.phases(state)), {"routing", "worker", "review"})
        self.assertEqual(m.hosted(state)["calls"], {"review": dict(input=10, cached=20, output=40, n=1, complete=True)})

    def test_ordinary_hosted_review_and_fix_do_not_create_a_sorter(self):
        case = self.case
        case.set_config(review={"on": True}, qwen_trial=None)
        case.scenario(claude=[WORK, fix()], review=[FOUND])
        self.assertEqual(case.job("Add a timer"), 0)
        state = case.state()
        self.assertEqual([a["role"] for a in state["attempts"]], ["worker", "correction"])
        self.assertIn("review", m.phases(state))
        self.assertIn("correction", m.phases(state))
        bill = m.hosted(state)
        self.assertEqual({k: v["n"] for k, v in bill["calls"].items()}, dict(worker=2, review=1))
        self.assertEqual(bill["input"], 3900)
        self.assertEqual(runs.sorter_calls(), [])

    def test_refusal_failed_sort_and_interrupt(self):
        responses = [('{"verdict":"mention"}', None, usage(1)), ("", {"error": "error sentinel"}, None),
                     ('{"route":"feature","sure":true}', None, usage(2))]
        with mock.patch.object(tools, "ask", side_effect=responses):
            router.choose("Document how to publish photos", self.cfg)
        rows = runs.sorter_calls()
        self.assertEqual([r["what"] for r in rows], ["refusal check", "route", "route"])
        self.assertEqual(len({r["call_id"] for r in rows}), 3)
        self.assertTrue(all(r["timing"]["elapsed"] >= 0 for r in rows))
        state = dict(id=rows[0]["run"], project=self.cfg["project"])
        extra = [rows[0], dict(rows[0], project="elsewhere", call_id="other"), dict(rows[0], run="other", call_id="x")]
        bill = m.hosted(state, sorters=rows + extra)
        self.assertEqual(bill["calls"]["sorter"], dict(input=3, cached=4, output=2, n=3, complete=False))
        with mock.patch.object(tools, "ask", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            router.choose("request sentinel", self.cfg)
        self.assertEqual(runs.sorter_calls()[-1]["outcome"], "interrupted")
        self.assertNotIn("sentinel", json.dumps(runs.sorter_calls()))

    def test_interruption_does_not_invent_a_grade_or_lose_a_partial_call(self):
        run = runs.Run.create(self.case.project, "private", "feature", "test", timing=m.submission(80))
        event = trial.begin(self.cfg, "worker", "docs", run.id, attempt=1)
        att = dict(n=1, tool="ollama", trial=event, outcome=None, tests=[], files=[], messages=[])
        run.state["attempts"].append(att)
        trial.interrupt_worker(run)
        self.assertEqual(m.hosted(run.state)["calls"], {})
        att["trial"] = trial.begin(self.cfg, "worker", "docs", run.id, attempt=1)
        run.state["trial_review"] = dict(event["reviewer"], state="running", tokens=usage(4),
                                         counted=False, timing={"version": 1, "started": 93})
        trial.interrupt_worker(run)
        trial.interrupt_worker(run)
        saved = runs.Run(run.dir).state
        self.assertEqual(m.hosted(saved)["calls"]["grade"], dict(usage(4), n=1, complete=False))
        self.assertIsNone(m.elapsed(saved))
        self.assertNotIn("grade", m.phases(saved))
        self.assertEqual(saved["attempts"][0]["trial"]["reviewer"]["timing"]["started"], 93)


class Accounting(unittest.TestCase):
    def test_shared_and_separate_judgments_corrections_and_two_takeovers(self):
        def charge(n, **more):
            return dict(tokens=usage(n), counted=True, **more)
        combined = dict(event_id="a", reviewer=charge(10, review_ref="a", status="ok"))
        separate = dict(event_id="b", reviewer=charge(11, status="invalid"), takeover=charge(999))
        state = dict(id="run", project="one", reviews=[charge(10, trial_event_id="a", state="done"),
                     charge(12, state="done"), charge(0, state="skipped", skip="off", pid=None)],
                     attempts=[dict(tool="ollama", trial=combined), dict(tool="ollama", trial=separate),
                               charge(20, tool="codex", outcome="limit"), charge(30, tool="claude", extra=dict(helpers=usage(2))),
                               charge(40, tool="claude", fixes=True)], trial_shadow=charge(500, kind="shadow", event_id="c"))
        state["reviews"][-1]["tokens"] = dict.fromkeys(m.NUMBERS, 0)
        bill = m.hosted(state, sorters=[])
        self.assertEqual((bill["input"], bill["cached"], bill["output"]), (125, 14, 7))
        self.assertEqual({k: v["n"] for k, v in bill["calls"].items()}, dict(review=2, grade=1, worker=3))
        self.assertTrue(bill["legacy"] and bill["complete"])
        self.assertIsNone(m.elapsed(state))
        self.assertEqual(m.phases(state), {})

    def test_codex_delta_and_unknown_counters(self):
        att = {"tokens": dict.fromkeys(m.NUMBERS, 0)}
        events = workers.CodexEvents(att, ".", ".", {"test_command_pattern": "test"})
        events.session = "thread"
        events.earlier = [dict(session="thread", tokens=usage(10), counted=True)]
        events.use(dict(input_tokens=18, cached_input_tokens=4, output_tokens=5))
        self.assertEqual(att["tokens"], dict(input=4, cached=2, output=4))
        self.assertTrue(events.totals)
        events.use(dict(input_tokens=18, output_tokens=5))
        self.assertFalse(events.totals)
        self.assertEqual(chats.codex_delta(usage(10), None), {})

    def test_overlapping_human_waits_and_checks(self):
        state = dict(timing=m.submission(10))
        m.terminal(state, "needs_decision", 15)
        self.assertEqual(m.elapsed(state, at=35), dict(total=25, human=20, elapsed=5))
        m.resume(state, 35)
        state["timing"]["waits"].append(dict(started=20, ended=40, human=True, reason="hold"))
        m.terminal(state, "done", 50)
        self.assertEqual(m.elapsed(state), dict(total=40, human=25, elapsed=15))
        self.assertEqual(m.seconds([(2, 4), (1, 7), (5, 8), (8, None)]), 7)
        att = dict(files=[], tests=[], actions=[], blocked=[])
        events = workers.CodexEvents(att, ".", ".", {"test_command_pattern": "unittest"})
        item = dict(type="command_execution", id="cmd", command="python3 -m unittest private")
        with mock.patch.object(m, "now", side_effect=[41, 47]):
            events.feed(dict(type="item.started", item=item))
            events.feed(dict(type="item.completed", item=dict(item, exit_code=1)))
        self.assertEqual(m.phases(dict(attempts=[att])), {"verification": 6})
        self.assertEqual(att["verification"]["checks"][0]["outcome"], "failed")
        self.assertNotIn("private", str(att["verification"]))


class Schedule(Pretend):
    def test_turn_and_wait_survive_background_dispatch_and_restart(self):
        self.says(block("ask", id="d", question="Private?") + parts("a", "b") + job("a", needs=["d"]) + job("b"))
        self.tick(8)
        self.restart()
        self.onward.decide(self.chat, self.kinds("decisions")[0]["id"], {"d": "Yes"})
        self.tick(4)
        timing = self.step("a")["timing"]
        self.assertEqual(timing["preparation"], "shared")
        self.assertEqual(timing["turn"], "m1")
        self.assertEqual(m.phases(self.step("a"))["you"], 8)
        with (mock.patch.object(jobs.subprocess, "Popen", return_value=mock.Mock(pid=1)) as start,
              mock.patch.object(runs, "started_at", return_value="test")):
            del self.onward.spawn  # use the saved dispatch, with no child process
            self.onward.spawn(self.sent[-1], self.job_of("a"), cwd=self.chat["project"])
        passed = json.loads(start.call_args.kwargs["env"]["BATON_TIMING"])
        self.assertEqual((passed["step"], passed["submitted"]), (timing["step"], self.now - 12))
        self.assertEqual(m.dispatched(json.dumps(dict(passed, prompt="Private"))), passed)
        self.assertEqual(m.phases(dict(timing=passed))["scheduler"], 4)
        self.assertNotIn("Private", str(passed))


class ChatUsage(ChatPage):
    settings = dict(simple_chat=LOCAL, chat=dict(first="gpt-6.2-sol medium", backup="sonnet medium"))

    def test_crash_keeps_unfinished_call_without_inventing_its_end(self):
        turn = dict(id="m1", kind="you", direct=False, text="private", timing=m.submission(50),
                    attempts=[dict(n=1, tool="codex", model="gpt", effort="medium", timing=dict(version=1, started=52))])
        chat = dict(id="cut", project=str(self.project), messages=[turn], busy=51, count=1, keep=False)
        self.page.chats.save(chat)
        self.open_page()
        self.open_page()
        saved = self.page.chats.all["cut"]
        turn = saved["messages"][0]
        self.assertEqual(turn["attempts"][0]["outcome"], "interrupted")
        self.assertIsNone(m.elapsed(turn))
        self.assertEqual(m.phases(turn), {})
        self.assertEqual(m.hosted(turn, chat=saved)["calls"]["chat"], dict(input=0, cached=0, output=0, n=1, complete=False))
        self.assertEqual(len(saved["trial_failed"]), 1)

    def test_ordinary_local_and_hosted_preparation(self):
        self.simulate(stream(frame("Local."), end()))
        chat_id = self.say(QUESTION)
        self.ended(chat_id)
        chat = self.page.chats.all[chat_id]
        turn = chat["messages"][0]
        self.assertEqual(m.hosted(turn, chat=chat)["calls"], {})
        self.assertIsNotNone(m.elapsed(turn))
        self.assertIn("chat", m.phases(turn))
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=[dict(do="says", text='```baton-job\n{"task":"private","touches":[]}\n```', requests=[[30, 10]])])
        self.ended(self.say("Change this project", chat=chat_id))
        job_row = next(row for row in chat["messages"] if row["kind"] == "job")
        state = dict(id=job_row["job"], project=chat["project"], timing=job_row["timing"])
        bill = m.hosted(state, chat=chat, sorters=[])
        self.assertEqual(bill["calls"]["preparation"], dict(input=30, cached=10, output=40, complete=True, n=1))
        self.assertFalse(m.hosted(state, sorters=[])["complete"])
        state["timing"]["preparation"] = "shared"
        self.assertEqual(m.hosted(state, chat=chat, sorters=[])["calls"], {})
        self.assertNotIn("timing", str(cleared.chat_numbers(chat)))

    def test_ordinary_failed_call_and_resumed_chat_charge_only_new_usage(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=[dict(do="says", text="First", requests=[[70, 20]]),
                            dict(do="error", requests=[[11, 8]])])
        chat_id = self.say("Plan the project changes")
        self.ended(chat_id)
        self.ended(self.say("Do the next project step", chat=chat_id))
        chat = self.page.chats.all[chat_id]
        turn = [t for t in chat["messages"] if t["kind"] == "you"][-1]
        self.assertEqual(m.hosted(turn, chat=chat)["calls"]["chat"], dict(input=11, cached=8, output=40, complete=False, n=1))
        self.assertEqual(turn["attempts"][0]["outcome"], "error")
        self.assertEqual(len(cleared.chat_numbers(chat)["trial_calls"]), 1)
