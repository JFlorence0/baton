"""A chat that keeps going, from start to finish: the real app, real background jobs and a real browser, with only the AI tools pretend."""
import json
import os
import signal
import subprocess
import time
import unittest

from app_helpers import wait_for
from helpers import BatonTest
from test_card_page import PageTest
from test_cards import FAIL, PASS
from test_checklist import ListTest
from test_dashboard import CHROME
from test_onward import block, job, parts


def does(name, *more, script=(), **step):
    """What the pretend worker for this part does."""
    lines = "\n".join(("Done.", f"SUMMARY: {name} works.", *more, "CHECKS: pass"))
    return dict({"do": "ok", "script": [["edit", f"{name}/new.txt", "x\n"], *script, PASS], "answer": lines}, **step)


class KeepsGoing(ListTest):
    keep = True

    def work(self, reply, workers, **steps):
        """What the chat says, and what each part's worker does. "" is a job picked up again: that prompt doesn't repeat the task."""
        self.scenario(**dict({"chat": [reply] if isinstance(reply, str) else reply, "claude": [{"by": {f"do {n}" if n else n: w for n, w in workers.items()}}]}, **steps))

    def kinds(self, kind):
        return [m for m in self.shown()["messages"] if m["kind"] == kind]

    def end(self, seconds=40):
        return wait_for(lambda: self.kinds("summary"), seconds, "the summary")[-1]

    def tasks(self):
        """Each run's task, in the order they were made."""
        return [json.loads((f / "state.json").read_text())["task"].split("\n")[0] for f in self.runs()]

    def commits(self):
        return subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=self.project, capture_output=True, text=True).stdout.strip()


class Whole(KeepsGoing):
    def test_a_request_from_start_to_finish_with_a_migration_in_the_middle(self):
        self.put("old.txt", "changed and not committed\n")
        self.work(parts("schema", "sync", "page") + job("schema") + job("sync", after=["schema"]) + job("page"),
                  {"schema": does("schema", "MIGRATION: db/2.sql | make migrate", "DECIDED: Kept the old name, since pages link to it.", script=[["edit", "db/2.sql", "alter table bread;\n"]]),
                   "sync": does("sync"), "page": does("page")})
        self.says("build it")
        m = wait_for(lambda: self.kinds("migration"), what="the migration")[0]
        self.assertEqual(m["items"], [{"file": "db/2.sql", "command": "make migrate", "text": "alter table bread;\n"}])
        self.until("done", "open", "done")
        self.assertEqual(self.parts()[1][3], "waits until you've run the migration of “schema”")
        self.assertTrue(any(c["id"] == self.chat and c["asks"] for c in self.get("state")["chats"]))
        self.post("chat/migrated", chat=self.chat, message=m["id"])
        end = self.end()
        self.assertEqual((sorted(d["text"] for d in end["done"]), end["failed"], end["todo"]), (["page works.", "schema works.", "sync works."], [], []))
        self.assertEqual(end["decided"], [{"name": "schema", "text": "Kept the old name, since pages link to it."}])
        self.assertEqual((sorted(self.tasks()), len(self.calls("chat")), self.commits()), (["do page", "do schema", "do sync"], 1, "1"))
        self.assertEqual((self.project / "old.txt").read_text(), "changed and not committed\n")
        told = next(c["prompt"] for c in self.calls("claude") if "do schema" in c["prompt"])
        for words in ("never commit anything", "never run it", "uncommitted changes", "DECIDED:"):
            self.assertIn(words, told)
        made = next(f.name for f in self.runs() if json.loads((f / "state.json").read_text())["task"] == "do schema")
        self.assertEqual(self.card(made)["decided"], ["Kept the old name, since pages link to it."])

    def test_a_failed_part_is_repaired_once_and_then_only_what_needs_it_is_skipped(self):
        bad = {"do": "ok", "script": [["edit", "a/new.txt", "1\n"], FAIL], "answer": "No.\nRESULT: not finished: it breaks\nCHECKS: fail"}
        self.work(parts("a", "b", "c") + job("a") + job("b", after=["a"]) + job("c", after=[], touches=["a/c/"]), {"a": bad, "c": does("c")})
        self.says("build it")
        end = self.end(60)
        self.assertEqual(([d["name"] for d in end["done"]], [f["name"] for f in end["failed"]]), (["c"], ["a", "b"]))
        self.assertEqual(self.tasks(), ["do a", "do a", "do c"])
        repair = [c["prompt"] for c in self.calls("claude") if "THIS IS A REPAIR" in c["prompt"]]
        self.assertIn("test_renamed", repair[0])
        self.assertEqual(self.parts()[1][2:], ("open", "skipped: “a” failed"))

    def test_a_finished_plan_starts_its_parts(self):
        plan = {"title": "Split", "decisions": [{"id": "d1", "question": "Delete the old?", "options": ["Yes", "No"]}],
                "parts": [{"name": "guest", "task": "do guest", "touches": ["guest/"], "after": [], "needs": []}, {"name": "drop", "task": "do drop", "touches": ["drop/"], "after": [], "needs": ["d1"]}]}
        text = f"## Parts\n1. guest\n2. drop\n\n```baton-plan\n{json.dumps(plan)}\n```\nSUMMARY: Two parts.\nRESULT: finished\nCHECKS: not run"
        self.work(block("job", task="do the plan", touches=[], plan_first=True), {"the plan": {"do": "ok", "no_edit": True, "answer": text}, "guest": does("guest"), "drop": does("drop")})
        self.says("split it")
        m = wait_for(lambda: self.kinds("decisions"), what="the decisions")[0]
        self.assertEqual(len(self.kinds("plan")), 1)
        self.assertNotIn("baton-plan", self.kinds("plan")[0]["text"])
        self.until("done", "open")
        self.post("chat/decide", chat=self.chat, message=m["id"], answers={"d1": "No"})
        self.end()
        self.assertEqual(len(self.calls("chat")), 1)
        self.assertIn("Delete the old? No", self.calls("claude")[-1]["prompt"])


class Interrupted(KeepsGoing):
    def test_the_app_is_killed_and_opened_again(self):
        self.work(parts("a", "b") + job("a") + job("b", after=["a"]), {"a": does("a", script=[["until", "go"]]), "b": does("b"), "": does("a")})
        self.says("build it")
        self.until("working", "open")
        wait_for(lambda: self.calls("claude"), what="the worker")
        self.close_app(signal.SIGKILL)
        (self.fake / "go").write_text("")
        wait_for(lambda: self.state(0)["status"] == "done", what="a to end without the app")
        self.open_app()
        self.end()
        self.assertEqual((self.tasks(), len(self.calls("claude")), len(self.calls("chat"))), (["do a", "do b"], 2, 1))

    def test_everything_dies_and_the_job_is_picked_up(self):
        self.work(parts("a", "b") + job("a") + job("b", after=["a"]), {"a": does("a", script=[["until", "go"]]), "b": does("b"), "": does("a")})
        self.says("build it")
        wait_for(lambda: self.calls("claude"), what="the worker")
        wait_for(lambda: self.state(0).get("pid"), what="its number")
        self.close_app(signal.SIGKILL)
        os.kill(self.state(0)["pid"], signal.SIGKILL)  # as a shutdown does
        time.sleep(0.5)
        (self.fake / "go").write_text("")
        self.open_app()
        self.end()
        self.assertEqual(self.tasks(), ["do a", "do b"])
        self.assertEqual(self.state(0)["status"], "done")

    def test_pause_stop_all_and_carry_on(self):
        self.work(parts("a", "b") + job("a") + job("b", after=["a"]), {"a": does("a", script=[["until", "go"]]), "b": does("b"), "": does("a")})
        self.says("build it")
        wait_for(lambda: self.calls("claude"), what="the worker")
        self.post("chat/control", chat=self.chat, do="stop_all")
        wait_for(lambda: self.state(0)["status"] == "stopped", what="the job to stop")
        self.assertEqual(self.shown()["onward"]["paused"]["why"], "stopped")
        self.assertEqual(self.kinds("summary"), [])
        (self.fake / "go").write_text("")
        self.post("chat/control", chat=self.chat, do="carry_on")
        self.until("done", "done")
        self.end()
        self.assertEqual(self.tasks(), ["do a", "do b"])

    def test_both_plans_run_out(self):
        self.work(parts("a", "b") + job("a") + job("b", after=["a"]), {"a": {"do": "limit"}, "b": does("b")},
                  codex=["sort:feature", {"do": "limit", "says": "You've hit your usage limit. Try again in 3 hours."}, does("a")])
        self.says("build it")
        wait_for(lambda: self.parts()[0][3].startswith("every plan is out, until "), what="the wait")
        self.assertEqual([p[2] for p in self.parts()], ["open", "open"])
        calls = len(self.calls())
        time.sleep(3)
        self.assertEqual((len(self.calls()), len(self.runs()), self.kinds("summary")), (calls, 1, []))
        self.assertEqual([(c["needs_you"] if "needs_you" in c else 0, c["asks"]) for c in self.get("state")["chats"]], [(0, 0)])
        code, out = self.baton("continue", "--on", "backup")  # what baton sends once that plan is back
        self.assertEqual(code, 0, out)
        self.assertEqual((self.state(0)["status"], self.calls()[-1]["tool"]), ("done", "codex"))
        wait_for(lambda: len(self.runs()) == 2, what="b")
        self.end()

    def test_a_new_chat_keeps_going_unless_told_otherwise(self):
        self.work("Hello.", {})
        self.open_app()
        a = json.loads(self.ask("POST", "/api/chat/send", {"project": str(self.project.resolve()), "text": "hi"})[2])["chat"]
        self.assertTrue(self.get("chat?id=" + a)["onward"]["on"])
        self.post("chat/control", chat=a, do="off")
        self.assertFalse(self.get("chat?id=" + a)["onward"]["on"])
        self.post("chat/control", want=400, chat=a, do="dance")


class Commands(BatonTest):
    def test_a_repair_knows_what_went_wrong(self):
        self.scenario(claude=["checks_fail"] * 4 + ["ok"])
        self.baton("run", "feature: add a timer")
        failed = self.runs()[-1].name
        self.assertNotIn("DECIDED:", self.calls("claude")[0]["prompt"])  # only a chat that keeps going asks for these
        code, out = self.baton("run", "--keep-going", "--repair", failed, "feature: add a timer")
        self.assertEqual(code, 0, out)
        told = self.calls("claude")[-1]["prompt"]
        for words in ("THIS IS A REPAIR", "Its last test run:", "DECIDED:", "never commit"):
            self.assertIn(words, told)
        self.assertNotEqual(self.baton("run", "--repair", "nothing-like-it", "feature: add a timer")[0], 0)


@unittest.skipUnless(CHROME, "needs Google Chrome")
class Page(PageTest, KeepsGoing):
    keep = True

    def shot(self, name):
        folder = os.environ.get("BATON_SHOTS")
        if folder:
            import base64
            for theme in ("dark", "light"):
                self.page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}])
                with open(f"{folder}/{name}-{theme}.png", "wb") as f:
                    f.write(base64.b64decode(self.page.do("Page.captureScreenshot")["data"]))

    def test_the_page(self):
        self.work("On it.\n" + block("ask", id="d1", question="Delete the old rows?", options=["Delete <b>them</b>", "Keep them"]) + block("ask", id="d2", question="Who sees it?", options=["Everyone", "Friends"])
                  + parts("schema", "sync", "page", "clean", "share") + job("schema") + job("sync", after=["schema"]) + job("page") + job("clean", needs=["d1"]) + job("share", needs=["d2"]),
                  {"schema": does("schema", "MIGRATION: db/2.sql | make migrate", "DECIDED: Kept the old name.", script=[["edit", "db/2.sql", "alter table bread;\n"]]),
                   "sync": does("sync"), "page": does("page", script=[["until", "go"]]), "clean": does("clean"), "share": does("share", "RUN_YOURSELF: npm run images")})
        self.says("build it")
        wait_for(lambda: self.kinds("migration"), what="the migration")
        self.look("chat/" + self.chat)
        self.page.wait("document.querySelectorAll('fieldset.ask-one').length === 2")
        self.assertEqual(self.page.js("[document.getElementById('keep').checked, document.getElementById('pause').hidden, document.getElementById('stop-all').hidden, document.getElementById('carry-on').hidden]"), [True, False, False, True])
        self.assertEqual(self.text("#onward-says"), "1 running, 3 waiting")
        self.assertEqual(self.text("#show-asks"), "2 things need you")
        self.page.js("document.getElementById('show-asks').click(); 1")
        time.sleep(0.4)
        self.assertTrue(self.page.js("document.querySelector('fieldset.ask-one').getBoundingClientRect().top > document.getElementById('parts').getBoundingClientRect().bottom"))
        self.shot("1-asks")
        self.assertEqual(self.page.js("document.querySelectorAll('fieldset.ask-one b').length"), 0)  # words stay words
        self.page.js("var asks = document.querySelectorAll('fieldset.ask-one');"
                     " asks[0].querySelector('input[value=\"1\"]').click(); asks[1].querySelector('input[type=text]').value = 'Only me'; 1")
        time.sleep(2)  # what you typed stays through a refresh
        self.page.js("[...document.querySelectorAll('.card button')].find(b => b.textContent === \"I've run it\").scrollIntoView(); 1")
        self.shot("1-migration")
        self.click("Send answers", ".card")
        self.page.wait("document.querySelectorAll('fieldset.ask-one').length === 0")
        self.click("I've run it", ".card")
        self.until("done", "done", "working", "done", "done")
        prompts = " ".join(c["prompt"] for c in self.calls("claude"))
        self.assertIn("Who sees it? Only me", prompts)
        self.assertIn("Delete the old rows? Keep them", prompts)
        self.click("Pause", "#onward")
        self.page.wait("document.getElementById('onward-says').textContent.startsWith('Paused')")
        self.shot("2-paused")
        (self.fake / "go").write_text("")
        self.until(*["done"] * 5)
        time.sleep(1.5)
        self.assertEqual(self.kinds("summary"), [])
        self.click("Carry on", "#onward")
        self.end()
        self.page.wait("!!document.querySelector('.card.end')")
        said = self.text(".card.end")
        for words in ("Everything is finished", "Decided for you", "Kept the old name.", "For you to run, in this order", "npm run images"):
            self.assertIn(words, said)
        self.page.js("document.querySelector('.card.end').scrollIntoView(); 1")
        self.shot("3-end")
        self.page.js("document.getElementById('keep').click(); 1")
        wait_for(lambda: not self.shown()["onward"]["on"], what="the switch")
        self.assertEqual(self.page.js("document.body.innerText.includes('Decided for you:')"), True)


del BatonTest, ListTest, PageTest  # their own tests run in their own files


if __name__ == "__main__":
    unittest.main()
