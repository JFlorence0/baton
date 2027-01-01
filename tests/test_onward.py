"""A chat that keeps going: what starts, what waits and why, with made-up jobs and a clock the tests move. Nothing here starts a process."""
import json
import os
import sys
import time
import unittest
from datetime import datetime
from unittest import mock

from helpers import FAKES, ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import carry, checklist, chats, cli, limits, onward, planning, prompts, resets, sounds, watch  # noqa: E402

MIN, HOUR = 60, 3600


def block(kind, **what):
    return f"```baton-{kind}\n{json.dumps(what)}\n```\n"


def parts(*names, title="The work"):
    return block("parts", title=title, parts=[{"name": n} for n in names])


def job(name, touches=None, **more):
    """A request for the part with this name. It changes a folder of its own unless told otherwise."""
    return block("job", task=f"do {name}", touches=[f"{name}/"] if touches is None else touches, part=name, **more)


class Pretend(BatonTest):
    def setUp(self):
        super().setUp()
        env = {"BATON_HOME": str(self.home), "HOME": str(self.tmp / "user"), "CODEX_HOME": str(self.tmp / "codex"), "BATON_CLAUDE": str(FAKES / "claude"),
               "BATON_CODEX": str(FAKES / "codex"), "BATON_GROK": str(FAKES / "grok")}
        patched = mock.patch.dict(os.environ, env)
        patched.start()
        self.addCleanup(patched.stop)
        self.now = time.time()
        self.sent, self.alive, self.codes, self.questions, self.news, self.stopped = [], set(), {}, [], [], []
        self.open()
        self.chat = None

    def open(self):
        """What starting the app does. What was running stays running."""
        self.watch = watch.Watch()
        self.chats = chats.Chats(self.watch, clock=lambda: self.now)
        self.onward = self.chats.onward
        self.onward.spawn, self.onward.outcome, self.onward.stop_job = self.spawn, self.outcome, self.stopped.append
        self.chats.start_reply = self.asks_chat
        self.chats.heard = lambda chat, what, job=None: self.news.append(what)

    def restart(self, tick=True):
        self.open()
        self.chat = self.chats.all[self.chat["id"]]
        if tick:
            self.tick()

    # What stands in for processes and models
    def spawn(self, argv, job, cwd=None):
        self.sent.append(argv)
        self.alive.add(job)
        self.codes.pop(job, None)
        return mock.Mock(wait=lambda: 0)

    def outcome(self, job):
        return job in self.alive, *self.codes.get(job, (None, ""))

    def asks_chat(self, chat, about=None):
        chat["busy"] = self.now
        self.questions.append(onward.asked(chat).get("tell") or onward.asked(chat)["text"])

    def answers(self, text):
        """The chat model answers what it was asked."""
        this = onward.asked(self.chat)
        ended = self.chats.said(self.chat, text, "sonnet medium", "s1")
        self.chat["busy"] = None
        heard = self.onward.answered(self.chat, this, ended)
        if heard:
            self.news.append(heard)
        self.tick()

    def says(self, reply, text="please"):
        """You write something, and the chat model answers with this."""
        if not self.chat:
            self.chat = {"id": "c1", "project": str(self.project.resolve()), "title": "Bread", "created": self.now, "updated": self.now, "count": 0, "messages": [],
                         "sessions": {}, "reported": {}, "busy": None, "first_back": 0, "keep": True}
            self.chats.all["c1"] = self.chat
        self.chats.add(self.chat, "you", text=text, direct=False)
        self.answers(reply)

    # Jobs
    def step(self, name):
        return next(s for s in reversed(self.chat["steps"]) if s["name"] == name and s["state"] not in onward.GONE)

    def job_of(self, name):
        return self.step(name)["job"]

    def run_as(self, name, status, **more):
        """The step's job is, or ended, like this."""
        s = self.step(name)
        folder = self.home / "runs" / s["job"]
        folder.mkdir(parents=True, exist_ok=True)
        old = json.loads((folder / "state.json").read_text()) if (folder / "state.json").exists() else {}
        said = {k: more.pop(k) for k in ("decided", "migrations", "changes_next", "run_yourself", "plan_usage", "summary", "tests") if k in more}
        at = datetime.fromtimestamp(self.now).isoformat(timespec="seconds")
        att = dict({"n": len(old.get("attempts", [])) + 1, "plan": "first", "tool": "claude", "model": "sonnet", "effort": "medium", "files": [], "tests": [], "messages": [more.pop("answer", "Done.")], "actions": [], "errors": [], "blocked": [],
                    "tokens": {"input": 0, "output": 0, "cached": 0}, "started": at, "ended": at, "outcome": "limit" if status == "out_of_plans" else status}, **said)
        state = dict({"id": s["job"], "project": str(self.project.resolve()), "task": s["task"], "route": "feature", "reason": "", "status": status, "pid": os.getpid(), "current": "first",
                      "attempts": old.get("attempts", []) + [att] * (status != "running"), "created": self.now, "started": at, "updated": at, "out": [], "limits": [], "warnings": [], "message": "", "sessions": {}}, **more)
        (folder / "state.json").write_text(json.dumps(state))
        if status == "running":
            self.alive.add(s["job"])
        else:
            self.alive.discard(s["job"])
        return s["job"]

    def begins(self, *names):
        for name in names:
            self.run_as(name, "running")
        self.tick()

    def ends(self, name, status="done", **more):
        self.run_as(name, "running")
        self.tick()
        self.now += 1
        got = self.run_as(name, status, **more)
        self.tick()
        return got

    def fails(self, name):
        """Its job fails, and so does the repair."""
        self.ends(name, "not_finished", message="it broke")
        self.ends(name, "not_finished", message="it broke again")

    def turned_away(self, name, code, text):
        s = self.step(name)
        self.alive.discard(s["job"])
        self.codes[s["job"]] = (code, text)
        self.tick()

    def tick(self, seconds=0):
        self.now += seconds
        self.chats.tick()

    # What to look at
    def started(self):
        """The names of the steps whose jobs were sent off, in order, with + for one that was picked up again."""
        by = {j: s["name"] for s in self.chat["steps"] for j in s["jobs"]}
        return [by.get(argv[-1] if argv[-1] in by else argv[argv.index("--") + 1], "+") + "+" if argv[0] == "continue" else next((s["name"] for s in self.chat["steps"] if argv[-1].startswith(s["task"])), "?") for argv in self.sent]

    def why(self, name):
        return self.step(name)["why"]

    def states(self):
        return {s["name"]: "left" if s.get("left") else s["state"] for s in self.chat["steps"] if s["state"] not in onward.GONE}

    def kinds(self, kind):
        return [m for m in self.chat["messages"] if m["kind"] == kind]

    def shown(self):
        return {p["name"]: (p["state"], p["note"]) for p in checklist.shown(self.chat, self.watch)["parts"]}


class Queue(Pretend):
    def test_keep_going_launch_carries_declared_targets(self):
        paths = ["docs/First steps.md", "docs/--reviewed.md"]
        self.says(parts("guide") + job("guide", paths))
        [argv] = self.sent
        args = cli.parser().parse_args(argv)
        self.assertTrue(args.keep_going)
        self.assertEqual(args.touches, paths)
        self.assertFalse(args.reviewed)

    def test_all_jobs_are_asked_for_at_once_and_each_starts_when_it_can(self):
        self.says(parts("a", "b", "c", "d") + job("a") + job("b") + job("c", after=["a"]) + job("d", after=["p2", "c"]))
        self.assertEqual(self.started(), ["a", "b"])
        self.assertEqual((self.why("c"), self.why("d")), ("comes after “a”", "comes after “b” and “c”"))
        self.assertEqual(self.shown()["c"], ("open", "comes after “a”"))
        self.ends("a")
        self.assertEqual(self.started(), ["a", "b", "c"])
        self.ends("b")
        self.assertEqual(self.why("d"), "comes after “c”")
        self.ends("c")
        self.ends("d")
        self.assertEqual(self.started(), ["a", "b", "c", "d"])
        self.assertEqual((self.questions, self.kinds("held"), len(self.kinds("summary"))), ([], [], 1))  # no model was asked, and no button shown
        self.assertIn("--keep-going", self.sent[0])

    def test_five_run_at_once(self):
        names = [f"n{i}" for i in range(7)]
        self.says(parts(*names) + "".join(job(n) for n in names))
        self.assertEqual(self.started(), names[:5])
        self.assertEqual(self.why("n5"), "5 jobs are running, the most at once")
        self.ends("n3")
        self.assertEqual(self.started(), names[:6])

    def test_jobs_that_may_share_files_run_one_after_another(self):
        self.says(parts("a", "b", "c", "d") + job("a", ["src/"]) + job("b", ["src/x.py"]) + job("c", ["docs/"]) + job("d", []))
        self.assertEqual(self.started(), ["a", "c"])
        self.assertEqual(self.why("b"), "may change the same files as “a”, so it comes after it")
        self.ends("a")
        self.assertEqual(self.started(), ["a", "c", "b"])
        self.ends("b")
        self.assertEqual(self.why("d")[:26], "may change the same files ")  # it doesn't know what it touches, so it runs alone
        self.ends("c")
        self.assertEqual(self.started()[-1], "d")
        self.assertEqual(self.kinds("held"), [])

    def test_another_chats_job_counts_too(self):
        self.says(block("job", task="do a", touches=["src/"]))
        first, self.chat = self.chat, dict(self.chat, id="c2", messages=[], steps=[], count=0)
        self.chats.all["c2"] = self.chat
        self.says(block("job", task="do b", touches=["src/b"]))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([w["why"] for w in self.onward.shown(self.chat)["waiting"]], ["may change the same files as “do a”, so it comes after it"])
        self.chat = first
        self.ends("do a")
        self.assertEqual(len(self.sent), 2)

    def test_what_cannot_be_taken_over_goes_back_to_the_chat_once(self):
        self.says(parts("a", "b") + job("a", after=["ghost"]) + job("b") + block("job", tusk="x"))
        self.assertEqual(self.started(), ["b"])
        self.assertEqual(len(self.questions), 1)
        self.assertIn("ghost", self.questions[0])
        self.answers(job("a", after=["ghost"]))
        self.assertEqual(len(self.questions), 1)
        self.assertEqual(self.news, ["not_started"])

    def test_parts_that_wait_for_each_other_are_not_taken(self):
        self.says(parts("a", "b", "c") + job("a", after=["b"]) + job("b", after=["a"]) + job("c"))
        self.assertEqual(self.started()[-1], "c")
        self.assertIn("would come after itself", self.questions[0])

    def test_parts_named_without_a_list_get_one(self):
        self.says(job("a") + job("b", after=["a"]))
        self.assertEqual(self.shown(), {"a": ("working", "starting"), "b": ("open", "comes after “a”")})

    def test_a_plan_that_runs_high_is_no_reason_to_ask(self):
        self.says(job("a"))
        self.turned_away("a", 5, "balance: Claude 5-hour is 90% used")
        self.assertIn("--no-balance", self.sent[-1])
        self.ends("a")
        self.assertEqual(self.kinds("summary")[0]["decided"], [{"text": "Started although a plan was running high, instead of asking you first."}])


class Asking(Pretend):
    """The two things it stops for, and only for what depends on them."""
    def test_a_migration_in_the_middle(self):
        (self.project / "db").mkdir()
        (self.project / "db" / "2.sql").write_text("alter table bread add oven text;")
        self.says(parts("schema", "sync", "page", "docs", "end") + job("schema") + job("sync", after=["schema"]) + job("page", after=["schema"], needs_migration=False)
                  + job("docs") + job("end", after=["page"]))
        self.ends("schema", migrations=[{"file": "db/2.sql", "command": "supabase db push"}])
        self.assertEqual(self.started(), ["schema", "docs", "page"])
        self.assertEqual(self.why("sync"), "waits until you've run the migration of “schema”")
        [m] = self.kinds("migration")
        self.assertEqual(m["items"], [{"file": "db/2.sql", "command": "supabase db push", "text": "alter table bread add oven text;"}])
        self.assertEqual((self.news, self.shown()["schema"], self.onward.asks(self.chat)), (["migration"], ("done", "run its migration"), 1))
        self.ends("docs")
        self.ends("page")
        self.assertEqual(self.why("end"), "waits until you've run the migration of “schema”")  # it's after it too, further back
        self.assertEqual(self.kinds("summary"), [])
        self.onward.migrated(self.chat, m["id"])
        self.tick()
        self.assertEqual(self.started()[-2:], ["sync", "end"])
        self.assertFalse(any("supabase" in " ".join(argv) for argv in self.sent))  # nobody was told to run it
        self.ends("sync")
        self.ends("end")
        self.assertEqual(self.kinds("summary")[0]["todo"], [])
        with self.assertRaises(chats.No):
            self.onward.migrated(self.chat, m["id"])

    def test_a_migration_nothing_waits_for_comes_with_the_summary(self):
        self.says(job("a"))
        self.ends("a", migrations=[{"file": "db/2.sql", "command": "make migrate"}])
        self.assertEqual(self.news, ["finished"])
        self.assertEqual([(t["text"], t["command"]) for t in self.kinds("summary")[0]["todo"]], [("Run the migration db/2.sql", "make migrate")])

    def test_a_migration_its_worker_did_not_name(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        folder = self.home / "runs" / self.job_of("a")
        folder.mkdir(parents=True)
        (folder / "changes.json").write_text(json.dumps({"files": [{"path": "supabase/migrations/7.sql", "how": "new"}, {"path": "src/a.py", "how": "new"}]}))
        self.ends("a", run_yourself=["supabase db push"])
        self.assertEqual([(i["file"], i["command"]) for i in self.kinds("migration")[0]["items"]], [("supabase/migrations/7.sql", "supabase db push")])
        self.assertEqual(self.started(), ["a"])

    def test_a_job_that_cannot_go_on_before_its_migration(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        self.ends("a", "needs_decision", migrations=[{"file": "db/2.sql", "command": "make migrate"}], answer="NEEDS_DECISION: The migration has to be run before I can go on.")
        self.assertEqual((self.news, self.states()["a"]), (["migration"], "asking"))
        self.onward.migrated(self.chat, self.kinds("migration")[0]["id"])
        self.tick()
        self.assertEqual(self.sent[-1][:3], ["continue", "--", self.job_of("a")])
        self.assertIn("I've run the migration: make migrate", self.sent[-1][-1])
        self.ends("a", migrations=[{"file": "db/2.sql", "command": "make migrate"}])
        self.assertEqual(len(self.kinds("migration")), 1)

    def test_all_major_decisions_are_asked_at_once_and_only_what_needs_them_waits(self):
        self.says(block("ask", id="d1", question="Delete the old rows?", options=["Delete", "Keep"]) + block("ask", id="d2", question="Who sees it?", options=["All", "Friends"])
                  + parts("a", "b", "c") + job("a", needs=["d1"]) + job("b", needs=["d2"]) + job("c"))
        self.assertEqual((self.started(), self.why("a"), self.news), (["c"], "waits for your answer", ["decisions"]))
        [m] = self.kinds("decisions")
        self.onward.decide(self.chat, m["id"], {"d1": "Keep"})
        self.tick()
        self.assertEqual(self.started(), ["c", "a"])
        self.assertIn("Delete the old rows? Keep", self.sent[-1][-1])
        self.assertNotIn("Friends", self.sent[-1][-1])
        self.onward.decide(self.chat, m["id"], {"d2": "Friends"})
        self.tick()
        self.assertEqual((self.started(), self.questions), (["c", "a", "b"], []))

    def test_an_answer_said_in_the_chat_counts_and_the_model_cannot_answer_for_you(self):
        self.says(block("ask", id="d1", question="Delete them?", options=["Yes", "No"]) + parts("a", "b") + job("a", needs=["d1"]) + job("b"))
        self.ends("b", changes_next=["the rows are gone already"])
        self.answers(block("change", decision="d1", answer="Yes"))
        self.assertEqual(self.started(), ["b"])
        self.says(block("change", decision="d1", answer="No"), "no, keep them")
        self.assertEqual(self.started(), ["b", "a"])

    def test_a_decision_nobody_named_holds_what_was_asked_for_with_it(self):
        self.says(block("ask", question="Which one?", options=[]) + job("a"))
        self.assertEqual(self.sent, [])

    def test_a_workers_major_question_holds_only_what_comes_after_it(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c"))
        self.ends("a", "needs_decision")
        self.assertEqual((self.news, self.why("b")), (["needs_decision"], "comes after “a”"))
        self.ends("c")
        self.assertEqual(self.kinds("summary"), [])
        self.assertFalse(self.onward.hold_answer(self.chat, self.watch.run(self.job_of("a"), self.chat["project"]), "B", []))  # nothing in its way, so it's picked up at once
        self.begins("a")
        self.ends("a")
        self.assertEqual(self.started()[-1], "b")

    def test_an_answer_waits_while_another_job_has_its_files(self):
        self.says(parts("a", "b") + job("a", ["src/"]) + job("b", ["src/"]))
        self.ends("a", "needs_decision")
        self.assertEqual(self.started(), ["a", "b"])
        self.assertTrue(self.onward.hold_answer(self.chat, self.watch.run(self.job_of("a"), self.chat["project"]), "B", []))
        self.tick()
        self.assertEqual(self.started(), ["a", "b"])
        self.ends("b")
        self.assertEqual((self.started()[-1], self.sent[-1][-1]), ("a+", "B"))

    def test_the_prompts_say_what_to_stop_for(self):
        for text in (prompts.ASKING_ON, prompts.PLAN_ASKING_ON, prompts.chat("/x", True, True)):
            for word in ("stored data", "sign-in", "payments", "who can see what", "costs money", "removing a feature", "two readings"):
                self.assertIn(word, text)
        self.assertIn("never commit", prompts.ASKING_ON)
        self.assertIn("never run it", prompts.ASKING_ON)
        self.assertNotIn("tell the person", prompts.chat("/x", True, True).split("STARTING A JOB")[0])  # uncommitted changes stop nothing
        self.assertNotIn("baton-change", prompts.chat("/x", True, False))


class Plans(Pretend):
    PLAN = {"title": "Split", "decisions": [{"id": "d1", "question": "Delete the old?", "options": ["Yes", "No"]}, {"id": "d2", "question": "Who sees it?", "options": []}],
            "parts": [{"name": "guest", "task": "split guest", "touches": ["g/"], "after": [], "needs": []}, {"name": "invite", "task": "split invite", "touches": ["i/"], "after": ["guest"], "needs": []},
                      {"name": "drop", "task": "drop it", "touches": ["d/"], "after": [], "needs": ["d1"]}, {"name": "show", "task": "show it", "touches": ["s/"], "after": [], "needs": ["d2"]}]}

    def planned(self, plan):
        self.says(block("job", task="plan the split", touches=[], plan_first=True))
        self.assertIn(planning.FLAG, self.sent[0])
        (self.home / "runs" / self.chat["steps"][0]["job"]).mkdir(parents=True)
        (self.home / "runs" / self.chat["steps"][0]["job"] / "plan.md").write_text("## Parts\nguest, invite\n")
        self.ends("plan the split", plan_only=True, answer=f"## Parts\nguest, invite\n{plan}\nRESULT: finished")

    def test_a_finished_plan_is_shown_and_its_parts_start_right_away(self):
        self.planned(f"```baton-plan\n{json.dumps(self.PLAN)}\n```")
        self.assertEqual(len(self.kinds("plan")), 1)
        self.assertEqual(self.started()[1:], ["guest"])
        self.assertEqual({n: self.why(n) for n in ("invite", "drop", "show")}, {"invite": "comes after “guest”", "drop": "waits for your answer", "show": "waits for your answer"})
        self.assertEqual((len(self.kinds("decisions")), len(self.kinds("decisions")[0]["items"]), self.news, self.questions), (1, 2, ["decisions"], []))
        self.assertIn("--plan", self.sent[1])  # each part carries the whole plan
        self.onward.decide(self.chat, self.kinds("decisions")[0]["id"], {"d1": "No", "d2": "friends"})
        self.tick()
        self.assertEqual(self.started()[2:], ["drop", "show"])

    def test_a_plan_baton_cannot_read_goes_to_the_chat(self):
        for bad in ("", "```baton-plan\n{\n```", f"```baton-plan\n{json.dumps(dict(self.PLAN, parts=[{'name': 'x', 'after': ['ghost']}]))}\n```"):
            with self.subTest(bad[:30]):
                self.chat = None
                self.sent.clear()
                self.questions.clear()
                self.planned(bad)
                self.assertIn("Write the checklist and the requests for all its parts now", self.questions[0])
                self.answers(parts("guest", "invite") + job("guest") + job("invite", after=["guest"]))
                self.assertEqual(self.started()[1:], ["guest"])
                self.assertIn("--plan", self.sent[1])

    def test_a_result_that_changes_what_comes_next_is_the_only_reason_to_ask_the_chat(self):
        self.says(parts("a", "b", "c", "d") + job("a") + job("b", after=["a"]) + job("c") + job("d", ["c/"]))
        self.ends("a", changes_next=["the table is called loaves"])
        self.assertEqual(len(self.questions), 1)
        self.assertIn("the table is called loaves", self.questions[0])
        self.assertEqual(self.why("b"), "the chat is looking at what changed")
        self.ends("c")
        self.assertEqual(self.started()[-1], "d")  # what doesn't come after it carries on
        self.answers("Changed.\n" + block("change", part="b", task="do b with loaves"))
        self.assertEqual(self.sent[-1][-1], "do b with loaves")
        self.ends("b", changes_next=["nothing is left that this could change"])
        self.assertEqual(len(self.questions), 1)

    def test_a_chat_that_cannot_look_does_not_hold_things_up_for_ever(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.ends("a", changes_next=["it changed"])
        for n in range(onward.TRIES):
            self.assertEqual((len(self.questions), self.started()), (n + 1, ["a"]))
            self.chat["busy"] = None
            self.onward.answered(self.chat, onward.asked(self.chat), "no_reply")
            self.tick(2 * MIN)
        self.assertEqual((len(self.questions), self.started()), (onward.TRIES, ["a", "b"]))


class Limits(Pretend):
    def out(self, name, resets=None, tools=("claude", "codex"), **more):
        at = datetime.fromtimestamp(self.now).isoformat(timespec="seconds")
        return self.ends(name, "out_of_plans", out=list(tools), limits=[{"tool": t, "resets": resets, "time": at} for t in tools], **more)

    def test_when_every_plan_is_out_it_waits_for_the_reset(self):
        self.now = datetime(2026, 12, 28, 9, 30).timestamp()
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c", ["a/"]))
        self.out("a", "at 11:45 AM")
        self.assertEqual((self.why("a"), self.why("c")), ("every plan is out, until 11:46", "every plan is out, until 11:46"))
        self.assertEqual((self.shown()["a"][0], self.news), ("open", []))
        for _ in range(9):
            self.tick(15 * MIN)
        self.assertEqual(self.started(), ["a"])
        self.tick(2 * MIN)
        self.assertEqual(self.sent[-1], ["continue", "--", self.job_of("a")])
        self.assertEqual(self.handled(), [])
        self.tick()
        self.assertEqual(self.started(), ["a", "a+"])  # once
        self.ends("a")
        self.assertEqual(self.started()[2:], ["b", "c"])
        self.assertEqual(self.questions, [])

    def handled(self):
        return [r.id for r in self.watch.runs() if watch.needs_you(r, watch.status_of(r)) and r.id not in self.onward.handled()]

    def test_an_unknown_time_is_looked_at_every_30_minutes_without_a_model(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        looks = []
        with mock.patch.object(resets, "room", side_effect=lambda tool, *a: looks.append(tool) or (tool == "codex" and len(looks) > 4)):
            self.out("a")
            self.assertIn("baton looks again at", self.why("a"))
            self.tick(29 * MIN)
            self.assertEqual(looks, [])
            self.tick(1 * MIN + 1)
            self.assertEqual(looks, ["claude", "codex"])
            self.tick(5 * MIN)
            self.assertEqual((len(looks), self.started()), (2, ["a", "b"]))
            self.tick(25 * MIN + 1)
            self.assertEqual((len(looks), self.started()), (4, ["a", "b"]))
            self.tick(30 * MIN + 1)
        self.assertEqual(self.sent[-1], ["continue", "--on", "backup", "--", self.job_of("a")])  # on the one that's back
        self.assertEqual(self.questions, [])

    def test_with_nothing_to_go_by_it_tries_after_five_hours(self):
        self.says(job("a"))
        self.out("a")
        for _ in range(9):
            self.tick(30 * MIN + 1)
        self.assertEqual(len(self.sent), 1)
        self.tick(30 * MIN + 1)
        self.assertEqual(self.sent[-1][0], "continue")

    def test_a_plan_with_room_still_takes_new_jobs(self):
        self.says(parts("a", "b", "c") + job("a") + job("b") + job("c", ["b/"]))
        self.out("a", tools=("claude",))
        self.ends("b")
        self.assertEqual(self.started(), ["a", "b", "c"])

    def test_the_time_claude_gave_counts_first(self):
        self.says(job("a"))
        back = self.now + 2 * HOUR
        usage = {"at": self.now, "info": {"unifiedWindows": {"five_hour": {"utilization": 1, "resetsAt": back}}}}
        self.out("a", "3pm (UTC)", ("claude",), plan_usage=usage)
        self.assertEqual(self.step("a")["wait"]["tools"]["claude"]["until"], back)

    def test_what_the_tools_words_mean(self):
        hit = datetime(2026, 12, 28, 9, 30).timestamp()  # a Monday
        for words, want in (("at 9:45 AM", (28, 9, 45)), ("9:26 AM", (28, 9, 26)), ("at 9:00 AM", (29, 9, 0)), ("Wed 14:00", (30, 14, 0)), ("in 2 hours 5 minutes", (28, 11, 35)),
                            ("Dec 30th, 2026 9:45 AM", (30, 9, 45)), ("Dec 30 at 3pm", (30, 15, 0))):
            self.assertEqual(datetime.fromtimestamp(limits.moment(words, hit)), datetime(2026, 12, want[0], *want[1:]), words)
        self.assertEqual(limits.moment("3pm (UTC)", 1798459200), 1798470000)
        for words in (None, "", "soon", "in a while", "3", "tomorrow 3pm", "25:00", "Xyz 14:00", "3pm (Nowhere/Land)"):
            self.assertIsNone(limits.moment(words, hit), words)

    def test_both_chat_models_out_ask_again_by_themselves(self):
        self.says("Hello.")
        self.chats.add(self.chat, "you", text="and now?", direct=False)
        with mock.patch.object(resets, "room", return_value=False):
            say = self.onward.cant_answer(self.chat, {"claude": (self.now, self.now + HOUR), "codex": (self.now, None)})
            self.assertIn("Baton asks again at", say)
            self.assertIsNone(self.onward.answered(self.chat, onward.asked(self.chat), None))
            self.tick(50 * MIN)
            self.assertEqual(self.questions, [])
            self.tick(12 * MIN)
        self.assertEqual(self.questions, ["and now?"])


class Failing(Pretend):
    def test_continuing_the_failed_original_does_not_undo_its_successful_repair(self):
        failure = dict(command='python3 -m unittest discover -s tests -p "test_pilot.py"',
                       before_edits=False, failed=True, found={"failed": 12})
        with mock.patch.object(chats.time, "time", side_effect=lambda: self.now):
            self.says(parts("a", "b", "c", "d", "e", "f", "pilot") + job("pilot"))
            first = self.ends("pilot", "checks_failed", tests=[failure])
            repair = self.ends("pilot", repairs=first)
        self.assertEqual(self.shown()["pilot"], ("done", ""))
        original = self.watch.run(first, self.chat["project"])
        later = datetime.fromtimestamp(self.now + 60).isoformat(timespec="seconds")
        original.state["attempts"].append(dict(original.state["attempts"][0], n=2, started=later, ended=later))
        original.state.update(updated=later, status="not_finished")
        original.write_state()
        self.restart()
        self.assertEqual(self.watch.card(self.watch.run(first, self.chat["project"]))["tests"]["count"], 12)
        row = checklist.shown(self.chat, self.watch)["parts"][-1]
        self.assertEqual((row["state"], row["job"], row["mark_done_jobs"]), ("done", repair, []))
        self.assertIn("p7: pilot [done]", checklist.told(self.chat, self.watch))
        self.assertIsNone(self.chats.job_part(self.chat["project"], self.chat, first))
        self.assertEqual(self.started(), ["pilot", "pilot"])

        # The saved step can also identify the repair. Without either link
        # these are overlapping jobs, so the genuine failure must count.
        fixed = self.watch.run(repair, self.chat["project"])
        fixed.state.pop("repairs")
        fixed.write_state()
        self.assertEqual(self.shown()["pilot"], ("done", ""))
        separate = dict(self.chat, steps=[])
        row = checklist.shown(separate, self.watch)["parts"][-1]
        self.assertEqual((row["state"], row["note"], row["mark_done_jobs"]), ("failed", "12 tests failed", [first]))

        original.state.update(status="needs_decision")
        original.write_state()
        self.assertEqual(self.shown()["pilot"], ("waiting", "waiting for you"))

    def test_repair_only_supersedes_its_own_failure(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        with mock.patch.object(chats.time, "time", side_effect=lambda: self.now):
            other = self.ends("b", "checks_failed", provider_blocked=True)
            first = self.ends("a", "checks_failed")
            repair = self.ends("a", repairs=first)
        # Project both parallel jobs onto one part, without a scheduler overlay.
        part, parallel = self.chat["parts"]["parts"]
        part = dict(part, jobs=[part["jobs"][0], parallel["jobs"][0], part["jobs"][1]])
        found = {r.id: r for r in self.watch.runs()}
        separate = dict(self.chat, steps=[])
        row = checklist.one(part, separate, found, self.watch)
        self.assertEqual((row["state"], row["job"]), ("failed", other))
        found[repair].state["status"] = "checks_failed"
        row = checklist.one(part, separate, found, self.watch)
        self.assertEqual((row["state"], row["job"]), ("failed", repair))

    def test_missing_requirement_does_not_launch_a_repair(self):
        self.says(parts("a") + job("a"))
        self.ends("a", "not_finished", missing=["Postgres"], message="Missing Postgres")
        self.tick()
        self.assertEqual(self.started(), ["a"])
        self.assertEqual(self.step("a")["why"], "Missing Postgres")

    def test_one_repair_with_what_went_wrong(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        first = self.ends("a", "checks_failed", message="2 tests failed")
        self.assertEqual(self.started(), ["a", "a"])
        self.assertEqual(self.sent[-1][self.sent[-1].index("--repair") + 1], first)
        self.assertEqual((self.shown()["a"][1], self.why("b")), ("repairing it", "comes after “a”"))
        self.assertIn(first, self.onward.handled())
        self.ends("a")
        self.assertEqual((self.started(), self.news), (["a", "a", "b"], []))

    def test_only_what_depends_on_a_failed_part_is_skipped(self):
        self.says(parts("a", "b", "c", "d") + job("a") + job("b", after=["a"]) + job("c", after=["b"]) + job("d", ["a/"]))
        self.fails("a")
        self.assertEqual(self.states(), {"a": "failed", "b": "left", "c": "left", "d": "starting"})
        self.assertEqual((self.why("b"), self.why("c")), ("skipped: “a” failed", "skipped: “b” was skipped"))
        self.ends("d", summary="It works.")
        [end] = self.kinds("summary")
        self.assertEqual(([x["name"] for x in end["done"]], [x["name"] for x in end["failed"]]), (["d"], ["a", "b", "c"]))
        self.assertEqual((self.started(), self.news), (["a", "a", "d"], ["leftover"]))
        self.tick(HOUR)
        self.assertEqual(len(self.kinds("summary")), 1)
        self.begins("a")  # you picked it up yourself, and it works out: the rest follows
        self.ends("a")
        self.assertEqual(self.started()[-1], "b")

    def test_three_failed_parts_in_a_row_stop_everything(self):
        names = ["a", "b", "c", "d", "e", "f"]
        self.says(parts(*names) + "".join(job(n) for n in names))
        self.fails("a")
        self.fails("b")
        self.ends("c")  # one that works out: counting starts again
        self.fails("d")
        self.fails("e")
        self.assertFalse(self.chat.get("paused"))
        self.says(parts("g", "h", "i") + job("g") + job("h") + job("i", after=["h"]))
        self.begins("h")
        self.fails("f")
        self.assertEqual((self.chat["paused"]["why"], self.news), ("failures", ["halted"]))
        self.assertEqual(sorted(self.stopped), sorted([self.job_of("g"), self.job_of("h")]))
        before = len(self.sent)
        self.tick(HOUR)
        self.assertEqual((len(self.sent), self.kinds("summary")), (before, []))

    def test_a_refusal_waits_for_nobody_and_is_listed_at_the_end(self):
        self.says(parts("a", "b", "c") + job("a") + job("b") + job("c", after=["a"]))
        self.turned_away("a", 3, "baton → refused: it asks for a deploy.\n  deploy: \"deploy it\"\n    run it yourself: make deploy\nBaton doesn't do these. If the task only mentions them, x")
        self.assertEqual((self.states()["a"], len(self.kinds("refused")), self.news), ("refused", 1, []))
        self.ends("b", run_yourself=["Restart the server"])
        [end] = self.kinds("summary")
        self.assertEqual([x.get("command") for x in end["todo"]], ["make deploy", None])
        self.assertIn("“a” was refused", end["failed"][0]["text"])
        self.assertEqual(len(self.sent), 2)
        self.chats.yours(self.chat["project"], "c1", self.kinds("refused")[0]["id"], "refused")
        self.tick()
        self.assertIn("--reviewed", self.sent[-1])
        self.ends("a")
        self.assertEqual(self.started()[-1], "c")

    def test_a_job_that_could_not_start_is_tried_once_more(self):
        self.says(job("a"))
        self.turned_away("a", 2, "baton: can't read the plan file")
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("--repair", self.sent[-1])
        self.turned_away("a", 2, "baton: can't read the plan file")
        self.assertEqual((len(self.sent), self.states()["a"], len(self.kinds("summary"))), (2, "failed", 1))

    def test_the_summary_and_a_new_chats_note_have_the_review(self):
        self.says(parts("a") + job("a"))
        found = {"file": "app.py", "line": 3, "kind": "bug", "problem": "It crashes", "fails": "on empty input", "is": "open", "answer": ""}
        self.ends("a", summary="A works.", reviews=[{"state": "done", "model": "gpt-x", "findings": [found], "unseen": [{"path": "p", "why": "a binary file"}]}])
        line, check = "Reviewed by gpt-x: 1 found, 1 open, 1 file not seen", "Check this: app.py:3: It crashes. How it fails: on empty input"
        [end] = self.kinds("summary")
        self.assertEqual(end["done"][0]["review"], [line, check])
        self.assertIn(f"A works.\n   - {line}\n   - {check}", end["text"])
        note = carry.note(self.chat, self.watch, "link")
        self.assertIn(f"{line}. {check}.", note)

    def test_the_summary_has_it_all_in_order(self):
        self.says(parts("a", "b", "c") + job("a") + job("b") + job("c", after=["a", "b"]))
        self.ends("b", decided=["Kept the old name, since pages link to it."], run_yourself=["npm run images"], summary="B works.")
        self.ends("a", migrations=[{"file": "db/1.sql", "command": "make migrate"}], summary="A works.")
        self.onward.migrated(self.chat, self.kinds("migration")[0]["id"])
        self.tick()
        self.ends("c", decided=["Used the blue icon."], migrations=[{"file": "db/2.sql", "command": "make migrate"}], summary="C works.")
        [end] = self.kinds("summary")
        self.assertEqual(end["text"], "## Done\n\n- **b**: B works.\n- **a**: A works.\n- **c**: C works.\n\n## Decided for you\n\n- **b**: Kept the old name, since pages link to it.\n- **c**: Used the blue icon."
                                      "\n\n## For you to run, in this order\n\n1. **b**: npm run images\n2. **c**: Run the migration db/2.sql: `make migrate`")
        self.assertEqual(self.watch.card(self.watch.run(self.job_of("b"), self.chat["project"]))["decided"], ["Kept the old name, since pages link to it."])
        self.assertEqual(self.news, ["migration", "finished"])


class Control(Pretend):
    def test_pause_lets_jobs_finish_and_starts_nothing(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c"))
        self.onward.pause(self.chat)
        self.ends("a")
        self.assertEqual((self.started(), self.why("b"), self.stopped), (["a", "c"], "paused", []))
        self.ends("c")
        self.says(parts("d") + job("d"), "one more")  # answered, but it waits too
        self.assertEqual((self.started(), self.kinds("summary")), (["a", "c"], []))
        self.onward.carry_on(self.chat)
        self.tick()
        self.assertEqual(self.started(), ["a", "c", "b", "d"])

    def test_stop_all_stops_everything_and_carry_on_picks_it_up(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.begins("a")
        self.onward.halt(self.chat)
        self.wait_for_stop()
        self.run_as("a", "stopped")
        self.tick(HOUR)
        self.assertEqual((self.started(), self.states()), (["a"], {"a": "held", "b": "waiting"}))
        self.onward.carry_on(self.chat)
        self.tick()
        self.assertEqual(self.started(), ["a", "a+"])

    def wait_for_stop(self):
        until = time.time() + 5
        while not self.stopped and time.time() < until:
            time.sleep(0.01)
        self.assertEqual(self.stopped, [self.job_of("a")])

    def test_one_you_stop_yourself_is_not_repaired(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.ends("a", "stopped")
        self.assertEqual((self.started(), self.why("b"), len(self.kinds("summary"))), (["a"], "skipped: “a” was stopped", 1))

    def test_off_hands_back_what_waits_and_on_queues_again(self):
        self.says(parts("a", "b") + job("a", ["x/"]) + job("b", ["x/"]))
        self.chats.control(self.chat["project"], "c1", "off")
        self.tick()
        [held] = self.kinds("held")
        self.assertEqual((held["task"], len(self.sent)), ("do b", 1))
        self.chats.said(self.chat, job("b", ["y/"]) + job("b", ["y/"]), "m", "s")
        self.assertEqual((len(self.sent), len(self.kinds("held"))), (2, 2))  # as it always was
        self.chats.control(self.chat["project"], "c1", "on")
        self.says(parts("c") + job("c"))
        self.assertEqual(len(self.sent), 3)
        with self.assertRaises(chats.No):
            self.chats.control(self.chat["project"], "c1", "dance")

    def test_messages_can_add_change_and_remove_what_waits(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c", after=["b"]))
        self.begins("a")
        self.says("Fine.\n" + block("change", part="b", remove=True) + block("change", part="p3", task="do c differently", touches=["z/"]) + parts("d") + job("d", after=["a"]), "without b, and add d")
        self.assertEqual(list(self.shown()), ["a", "c", "d"])
        self.assertEqual(self.started(), ["a", "c"])  # b is gone, so c has nothing left to wait for
        self.ends("a")
        self.assertEqual([argv[-1] for argv in self.sent[1:]], ["do c differently", "do d"])
        self.says(block("change", part="a", task="again"), "change a")
        self.assertIn("has already started", self.questions[-1])

    def test_ticking_and_removing_on_the_page(self):
        self.says(parts("a", "b", "c", "d") + job("a") + job("b", after=["a"]) + job("c", after=["b"]) + job("d", after=["a"]))
        keys = {p["name"]: p["key"] for p in checklist.shown(self.chat, self.watch)["parts"]}
        self.chats.part(self.chat["project"], "c1", keys["b"], "tick")
        self.chats.part(self.chat["project"], "c1", keys["d"], "remove")
        self.tick()
        self.assertEqual(self.started(), ["a", "c"])
        self.ends("a")
        self.ends("c")
        self.assertEqual((self.started(), len(self.kinds("summary"))), (["a", "c"], 1))

    def test_a_new_request_for_a_waiting_part_takes_its_place(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.says(block("job", task="do b better", touches=["b/"], part="b", after=["a"]))
        self.ends("a")
        self.assertEqual([argv[-1] for argv in self.sent], ["do a", "do b better"])


class Restarts(Pretend):
    def test_the_queue_survives_and_nothing_starts_twice(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c"))
        self.begins("a", "c")
        self.restart()
        self.assertEqual((self.started(), self.why("b")), (["a", "c"], "comes after “a”"))
        self.run_as("a", "done")  # it ended while the app was closed
        self.restart()
        self.restart()
        self.assertEqual(self.started(), ["a", "c", "b"])

    def test_a_crash_between_saving_and_sending_off(self):
        self.onward.spawn = mock.Mock(side_effect=SystemExit)  # the app dies right there
        with self.assertRaises(SystemExit):
            self.says(job("a"))
        self.assertEqual(self.sent, [])
        self.restart()
        self.restart()
        [argv] = self.sent
        self.assertEqual(self.chat["steps"][0]["jobs"], [self.chat["steps"][0]["job"]])  # one number, and one job

    def test_a_crash_right_after_sending_off(self):
        self.says(job("a"))
        folder = self.home / "jobs"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{self.job_of('a')}.log").write_text("")
        self.alive.clear()  # nobody knows whether it lives
        self.restart()
        self.tick(5 * MIN)
        self.assertEqual(len(self.sent), 1)
        self.begins("a")  # it did
        self.ends("a")
        self.assertEqual((len(self.sent), len(self.kinds("summary"))), (1, 1))

    def test_a_crash_while_picking_up_again(self):
        self.says(job("a"))
        self.ends("a", "out_of_plans", out=["claude"], limits=[{"tool": "claude", "resets": "in 5 minutes", "time": datetime.fromtimestamp(self.now).isoformat()}])
        self.onward.spawn = mock.Mock(side_effect=SystemExit)
        with self.assertRaises(SystemExit):
            self.tick(7 * MIN)
        self.restart()
        self.restart()
        self.assertEqual([argv[0] for argv in self.sent], ["run", "continue"])

    def test_one_that_was_sent_off_again_is_not_sent_twice(self):
        self.says(job("a"))
        self.ends("a", "out_of_plans", out=["claude"], limits=[{"tool": "claude", "resets": "in 5 minutes", "time": datetime.fromtimestamp(self.now).isoformat()}])
        self.tick(7 * MIN)
        self.alive.clear()  # it's gone, or only slow: that can't be told apart yet
        self.restart()
        self.tick(onward.PICKED_UP - 5)
        self.assertEqual([argv[0] for argv in self.sent], ["run", "continue"])
        self.tick(6)  # nothing came of it, so it counts as failed, and is repaired
        self.assertEqual([argv[0] for argv in self.sent], ["run", "continue", "run"])

    def test_a_job_that_never_leaves_a_trace_is_given_up(self):
        self.says(job("a"))
        for _ in range(20):
            self.alive.clear()
            self.tick(onward.LOST + 1)
        self.assertEqual(self.states(), {"a": "failed"})
        self.assertEqual(len(self.sent), 2 * (1 + onward.CUTS))  # it and its repair, each under one number
        self.assertEqual(len({s for s in self.chat["steps"][0]["jobs"]}), 2)

    def test_jobs_cut_off_by_a_shutdown_are_picked_up(self):
        self.says(job("a"))
        self.begins("a")
        for n in range(onward.CUTS):
            self.cut()
            self.assertEqual(len(self.sent), n + 1)  # it may only be saving its end
            self.tick(onward.SURE)
            self.assertEqual([argv[0] for argv in self.sent][-1], "continue")
            self.now += 1
            self.begins("a")
        self.cut()
        self.tick(onward.SURE)
        self.assertIn("--repair", self.sent[-1])  # it can't be the shutdowns

    def cut(self):
        with mock.patch.object(os, "getpid", return_value=999999):
            self.run_as("a", "running")
        self.alive.clear()
        self.restart()

    def test_an_answer_cut_off_is_asked_again_and_one_that_was_in_is_not(self):
        self.says(job("a"))
        self.chats.add(self.chat, "you", text="and b?", direct=False)
        self.chat["busy"] = self.now
        self.chats.save(self.chat)
        self.restart()
        self.assertEqual(self.questions, ["and b?"])
        self.chats.said(self.chat, job("b"), "sonnet medium", "s1")  # taken in, and then it dies
        self.restart()
        self.restart()
        self.assertEqual((self.questions, len(self.sent)), (["and b?"], 2))

    def test_an_answer_is_saved_whole_or_not_at_all(self):
        self.says("Hello.")
        saved = (self.home / "chats" / "c1.json").read_text()
        self.chats.add(self.chat, "you", text="go", direct=False)
        with mock.patch.object(self.onward, "add", side_effect=lambda *a: self.assertNotIn("Starting", (self.home / "chats" / "c1.json").read_text()) or []):
            self.chats.said(self.chat, "Starting.\n" + job("a"), "m", "s")
        self.assertIn("Starting", (self.home / "chats" / "c1.json").read_text())
        self.assertNotIn("Starting", saved)

    def test_sleep_is_only_time_that_passed(self):
        self.says(parts("a", "b") + job("a") + job("b", after=["a"]))
        self.begins("a")
        self.tick(9 * HOUR)
        self.assertEqual(self.started(), ["a"])
        self.ends("a")
        self.assertEqual(self.started(), ["a", "b"])


class Quiet(Pretend):
    """Sounds and notifications: only when it needs you, and once at the end."""
    def open(self):
        super().open()
        self.played = []
        self.bell = sounds.Bell(self.watch, self.chats, lambda: dict(sounds.DEFAULTS), play=lambda name, _: self.played.append(name), clock=lambda: self.now)
        self.chats.heard = self.bell.replied

    def tick(self, seconds=0):
        super().tick(seconds)
        for _ in range(3):
            self.bell.tick()
            self.now += 1

    def test_one_sound_at_the_end(self):
        self.says(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c"))
        self.ends("a", "not_finished")
        self.ends("a")
        self.ends("c")
        self.assertEqual(self.played, [])
        self.ends("b")
        self.assertEqual((self.played, [n["title"] for n in self.bell.news]), (["Glass"], ["Everything is finished"]))

    def test_a_question_is_heard_at_once(self):
        self.says(parts("a", "b") + job("a") + job("b"))
        self.ends("a", "needs_decision")
        self.assertEqual(self.played, ["Funk"])
        self.assertEqual((self.bell.news[0]["title"], self.bell.news[0]["job"]), ("A job is waiting for you", self.job_of("a")))


if __name__ == "__main__":
    unittest.main()
