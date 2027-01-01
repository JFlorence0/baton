"""The app's Qwen usage, from saved jobs and chats without starting a server or a worker."""
import json
import os
import shutil
import sys
import time
import unittest
from unittest import mock

from app_helpers import wait_for
from browser import Browser
from helpers import FAKES, LOCAL_MODEL, OTHER_MODEL, ROOT, BatonTest
from sidebar_helpers import Made
from test_dashboard import CHROME
from test_ollama_chat import ChatPage
from test_ollama_protocol import end, frame, stream

sys.path.insert(0, str(ROOT))
from baton import app, config, dashboard, engine, watch

QWEN = ("ollama", LOCAL_MODEL)
OTHER = ("ollama", OTHER_MODEL)
CLOUD = ("codex", "gpt-6-luna")
LOCAL = f"ollama:{QWEN[1]} default"


class QwenJobs(Made, BatonTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        env = mock.patch.dict(os.environ, self.env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)

    def job(self, name, *workers, status="done", **fields):
        attempts = [dict(tool=tool, model=model, effort="default" if tool == "ollama" else "medium",
                         started="2026-01-01T12:00:00", plan="first", files=[], tests=[]) for tool, model in workers]
        self.make_run(name, "Private task", status, attempts=attempts, **fields)

    def counts(self, finished, rerouted, chat_replies=0, chat_rerouted=0, *, other=0):
        plans = self.page.state({})["plans"]
        self.assertEqual([p["tool"] for p in plans], ["claude", "codex", "qwen"])
        local = finished + chat_replies
        models = [dict(model=OTHER_MODEL, local=other, rerouted=0)] if other else []
        if local - other or rerouted + chat_rerouted:
            models.append(dict(model=LOCAL_MODEL, local=local - other, rerouted=rerouted + chat_rerouted))
        self.assertCountEqual(plans[-1].pop("models"), models)
        self.assertEqual(plans[-1].pop("scorecard")["rows"], [])  # handled locally isn't the same as graded
        self.assertEqual(plans[-1], dict(tool="qwen", name="Qwen", jobs_finished=finished, jobs_rerouted=rerouted,
                                        chat_replies=chat_replies, chat_rerouted=chat_rerouted,
                                        local=local, total=local + rerouted + chat_rerouted))

    def saved_chat(self, project):
        with mock.patch.object(self.page.chats, "start_reply"):
            chat_id = self.page.chats.send(str(project), None, "Question", direct=False, keep=False)
        return self.page.chats.all[chat_id]

    def reply(self, chat, model=LOCAL):
        self.page.chats.add(chat, "chat", model=model, text="Private chat reply")

    def mixed_activity(self):
        chat = self.saved_chat(self.project)
        self.reply(chat)
        for _ in range(6):
            self.page.chats.add(chat, "you", direct=False, text="Ask again")
            self.reply(chat)
        self.page.chats.add(chat, "you", direct=False, text="Try again", local_chat=dict(model=LOCAL, outcome="rerouted"))
        self.reply(chat, "sonnet medium")
        self.job("one", QWEN)
        self.job("two", QWEN, QWEN)
        self.job("failure", QWEN, status="error")
        self.job("handoff", QWEN, CLOUD)

    def test_mixed_activity_includes_only_measured_outcomes(self):
        self.reply(self.saved_chat(self.project))
        self.counts(0, 0, 1)
        self.mixed_activity()
        self.counts(2, 1, 8, 1)
        other = self.tmp / "other"
        other.mkdir()
        self.page.select_project(str(other))
        self.counts(0, 0)

    def test_another_local_tag_counts_and_grok_stays_on_the_dashboard(self):
        self.job("waiting", status="needs_decision")
        self.job("cloud-only", CLOUD, CLOUD)
        self.job("another-tag", OTHER)
        self.job("another-tool", ("codex", QWEN[1]))
        self.job("grok", ("grok", "grok-4.7"))
        self.counts(1, 0, other=1)
        cards = dashboard.plan_cards(self.page.watch.runs(), self.page.watch.config(str(self.project)), time.time())
        self.assertEqual([p["tool"] for p in cards], ["claude", "codex", "grok"])

    def test_local_retries_and_independent_reviews_count_once_per_job(self):
        self.counts(0, 0)
        self.job("one", QWEN, reviews=[dict(tool="claude", model="sonnet", state="done")])
        self.job("retry", QWEN, QWEN, QWEN)
        self.counts(2, 0)  # new jobs show up even while the plan reports are cached
        self.job("finished-by-backup", CLOUD, QWEN)
        self.counts(3, 0)
        visible = self.page.chats.runs()
        self.assertEqual(watch.qwen_jobs(str(self.project), visible * 2)["jobs_finished"], 3)

    def test_only_handoffs_count_for_unfinished_jobs(self):
        for status in ("running", "error", "not_finished", "needs_decision", "stopped"):
            self.job(status, QWEN, status=status)
        self.counts(0, 0)
        self.job("handoff", QWEN, CLOUD)
        self.job("back", QWEN, CLOUD, QWEN)
        self.job("different-local", QWEN, OTHER)
        self.job("failed-handoff", QWEN, QWEN, CLOUD, CLOUD, status="error")
        self.counts(0, 4)

    def test_initial_bypass_is_saved_but_balancing_is_not_a_handoff(self):
        cfg = config.load(self.project)
        cfg["routes"]["bulk"].update(first=LOCAL, backup="sonnet medium")
        choice = dict(task="Read the recipe", route="bulk", reason="test")

        def save(run, cfg, prompt, resume, *, dispatch_reason):
            self.assertEqual(run.state["current"], "backup")
            run.state["status"] = "stopped"
            run.save()

        with mock.patch.object(engine, "drive", side_effect=save):
            engine.start(cfg, self.project, choice, balanced=dict(start="backup", shifted=True))
            self.assertNotIn("initial_skips", self.state())
            self.counts(0, 0)
            with mock.patch.object(engine.tools, "missing", side_effect=lambda tool: "missing" if tool == "ollama" else None):
                engine.start(cfg, self.project, choice)
            self.assertEqual(self.state()["initial_skips"], [config.plan(LOCAL, cfg)])
            self.counts(0, 1)
            engine.start(cfg, self.project, choice, loaded=[("picture.png", b"picture")])
            self.counts(0, 2)

    def test_only_visible_work_in_the_selected_project(self):
        other = self.tmp / "other"
        other.mkdir()
        self.job("there", QWEN, project=str(other))
        self.job("plan", QWEN, plan_only=True)
        self.job("deleted", QWEN, binned=True)
        self.job("cleared", QWEN, cleared=True)
        self.job("dismissed", QWEN, CLOUD, status="error", dismissed=True)
        self.counts(0, 1)
        self.page.select_project(str(other))
        self.counts(1, 0)

    def test_saved_replies_follow_visibility_project_and_restart(self):
        other = self.tmp / "other"
        other.mkdir()
        self.job("local", QWEN)
        self.job("handoff", QWEN, CLOUD)
        self.counts(1, 1)

        chat = self.saved_chat(self.project)
        self.reply(chat)
        self.counts(1, 1, 1)
        self.reply(chat)
        self.reply(chat, f"ollama:{OTHER[1]} default")
        self.reply(chat, f"{CLOUD[1]} medium")
        self.reply(chat, f"{QWEN[1]} default")
        chat["replies"] = [{"model": LOCAL}]  # metadata does not represent another visible reply
        self.page.chats.save(chat)

        self.reply(self.saved_chat(other))
        deleted = self.saved_chat(self.project)
        self.reply(deleted)
        self.counts(1, 1, 4, other=1)
        self.page.delete({"chats": [{"id": deleted["id"]}]})
        self.counts(1, 1, 3, other=1)
        self.assertNotIn("Private chat reply", json.dumps(self.page.state({})))

        self.page.select_project(str(other))
        self.counts(0, 0, 1)
        self.page.chats.close()
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)
        self.counts(1, 1, 3, other=1)
        self.page.restore({"chats": [deleted["id"]]})
        self.counts(1, 1, 4, other=1)

    @unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page")
    def test_top_bar_and_open_details_refresh_together(self):
        self.make_usage()
        self.job("grok", ("grok", "grok-4.7"))
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = ("window.state = " + json.dumps(self.page.state({})) + ";"
                  "window.fetch = async () => ({ok: true, json: async () => structuredClone(window.state)});")
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!document.querySelector('#usage .qwen')")
        self.assertEqual(page.js("[...document.querySelectorAll('#usage .plan > b')].map(b => b.textContent)"),
                         ["Claude", "Codex", "Qwen"])
        self.assertEqual(page.js("document.querySelectorAll('#usage .mini .meter').length"), 4)
        header = "document.querySelector('#usage .qwen').innerText"
        self.assertIn("No activity yet", page.js(header))
        self.assertNotIn("%", page.js(header))
        meter = "document.querySelector('#usage .qwen .meter.local')"
        width = f"{meter}.firstElementChild.style.width"
        self.assertEqual(page.js(width), "0%")
        self.assertEqual(page.js(f"{meter}.getAttribute('aria-label')"), "No activity yet")
        page.js("document.getElementById('usage').click()")
        detail = "document.querySelector('#usage-more.open').textContent"
        self.assertIn("No activity yet", page.js(detail))
        self.assertIn("Chat fallbacks are tracked from this update", page.js(detail))
        self.assertNotIn("Grok", page.js(detail))
        self.assertIn("0 chat replies", page.js(detail))

        chat = self.saved_chat(self.project)
        self.reply(chat)
        page.js("window.state = " + json.dumps(self.page.state({})))
        page.wait(f"({header}).includes('100%')")
        self.assertIn("1 of 1", page.js(header))
        self.assertEqual(page.js(width), "100%")
        self.assertNotIn("chat reply", page.js(header))
        self.assertIn("1 chat reply", page.js(detail))
        self.assertIn("1 of 1 handled locally", page.js(detail))

        self.mixed_activity()
        page.js("window.state = " + json.dumps(self.page.state({})))
        page.wait(f"({header}).includes('83%')")
        self.assertEqual(page.js("[...document.querySelectorAll('#usage .qwen .stats > span:not(.meter)')]"
                                 ".map(el => el.textContent)"), ["10 of 12", "83%"])
        self.assertEqual(page.js(f"{meter}.getAttribute('aria-label')"), "10 of 12 handled locally")
        self.assertIn("8 chat replies", page.js(detail))
        self.assertIn("2 jobs finished", page.js(detail))
        self.assertEqual(page.js(detail).count("1 rerouted"), 2)
        self.assertIn("10 of 12 handled locally", page.js(detail))
        self.assertIn(f"{LOCAL_MODEL} · 10 local · 2 rerouted", page.js(detail))
        self.assertIn("83%", page.js(detail))
        self.assertNotIn("Private task", page.js(detail))
        for box in ("#usage", "#usage-more"):
            self.assertAlmostEqual(page.js(f"parseFloat(document.querySelector('{box} .meter.local .fill').style.width)"),
                                   100 * 10 / 12, places=3)

        page.js("document.getElementById('usage').click()")
        for viewport in (1500, 390):
            with self.subTest(viewport=viewport):
                page.do("Emulation.setDeviceMetricsOverride", width=viewport, height=800, deviceScaleFactor=1, mobile=False)
                bounds = page.js("""[...document.querySelectorAll(
                    '#top, #tabs, #usage, #usage .qwen > b, #usage .qwen .stats > *'
                )].map(el => el.getBoundingClientRect().toJSON())""")
                top, tabs, usage, name, count, percent, bar = bounds
                self.assertGreater(usage["left"], top["left"])
                self.assertLess(usage["right"], top["right"])
                for plan in page.js("[...document.querySelectorAll('#usage .plan')]"
                                    ".map(el => el.getBoundingClientRect().toJSON())"):
                    self.assertGreaterEqual(plan["left"], usage["left"])
                    self.assertLessEqual(plan["right"], usage["right"])
                indicators = page.js("""[...document.querySelectorAll('#usage .plan > b')].map(b => {
                    const indicator = b.querySelector('.provider-indicator');
                    const name = document.createRange();
                    name.selectNode(b.firstChild);
                    return [name.getBoundingClientRect().toJSON(), indicator.getBoundingClientRect().toJSON()];
                })""")
                self.assertEqual(len(indicators), 3)
                for label, indicator in indicators:
                    self.assertGreater(indicator["top"], label["bottom"])
                    self.assertGreater(indicator["height"], 0)
                    self.assertGreaterEqual(indicator["left"], label["left"])
                    self.assertLessEqual(indicator["right"], label["right"])
                    self.assertLessEqual(indicator["bottom"], usage["bottom"])
                if viewport == 1500:
                    self.assertGreater(usage["left"], tabs["right"])
                    self.assertAlmostEqual(usage["top"] + usage["height"] / 2, tabs["top"] + tabs["height"] / 2, delta=1)
                else:
                    self.assertGreater(usage["top"], tabs["bottom"])
                self.assertLess(name["right"], count["left"])
                self.assertAlmostEqual((name["top"] + name["bottom"]) / 2, (count["top"] + bar["bottom"]) / 2, delta=1)
                self.assertEqual(count["top"], percent["top"])
                self.assertLess(count["right"], percent["left"])
                self.assertGreater(bar["top"], count["bottom"])
                self.assertGreater(bar["height"], 0)
                self.assertEqual((bar["left"], bar["right"]), (count["left"], percent["right"]))


class QwenChatReplies(ChatPage):
    def activity(self, local, rerouted):
        card = self.page.state({})["plans"][-1]
        self.assertEqual((card["chat_replies"], card["chat_rerouted"]), (local, rerouted))
        self.assertEqual((card["local"], card["total"]), (local, local + rerouted))

    def test_standalone_and_regular_replies_count_with_the_same_attribution(self):
        self.set_config(simple_chat=LOCAL, chat={"first": LOCAL, "backup": "sonnet medium"})
        self.simulate(stream(frame("Algorithm answer."), end()))
        chat = self.say("What is Dykstra's algorithm?")
        self.assertEqual(self.ended(chat)[-1]["model"], LOCAL)
        self.assertEqual(self.page.state({})["plans"][-1]["chat_replies"], 1)

        self.set_config(simple_chat=None)
        self.simulate(stream(frame("Project answer."), end()))
        self.assertEqual(self.ended(self.say("What is in this repo?", chat=chat))[-1]["model"], LOCAL)
        self.assertEqual(self.page.state({})["plans"][-1]["chat_replies"], 2)

        self.simulate(stream(frame("Incomplete answer.")))
        self.assertEqual(self.ended(self.say("What is in this repo?", chat=chat))[-1]["kind"], "note")
        self.assertEqual(self.page.state({})["plans"][-1]["chat_replies"], 2)

    def test_fallback_counts_once_and_stopping_local_does_not_count(self):
        self.set_config(simple_chat=LOCAL, chat={"first": "sonnet medium", "backup": LOCAL})
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Cloud answer."])
        self.simulate(stream(frame("Incomplete answer.")))
        chat = self.say("What is Dykstra's algorithm?")
        self.assertEqual(self.ended(chat)[-1]["model"], "sonnet medium")
        self.activity(0, 1)

        trace = self.simulate("hang")
        chat = self.say("What is entropy?")
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) == 2, what="the Qwen chat request")
        self.post("stop", chat=chat)
        self.assertEqual(self.ended(chat)[-1]["text"], "You stopped the answer.")
        self.activity(0, 1)

    def test_same_local_model_is_tried_once_then_the_hosted_backup_answers(self):
        self.set_config(simple_chat=LOCAL, chat={"first": LOCAL, "backup": "sonnet medium"})
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Hosted answer."])
        self.simulate("disconnect")
        chat = self.post("send", text="What is entropy?")["chat"]
        said = self.ended(chat)
        self.assertEqual((said[-1]["text"], said[-1]["model"]), ("Hosted answer.", "sonnet medium"))
        self.assertNotIn("You stopped the answer.", [m.get("text") for m in said])
        turn = self.page.chats.all[chat]["messages"][0]
        self.assertEqual([a["tool"] for a in turn["attempts"]], ["ollama", "claude"])
        self.assertFalse(self.page.chats.all[chat]["first_back"])  # Qwen isn't out for the next message
        self.activity(0, 1)
        self.open_page()
        self.activity(0, 1)
        self.simulate("disconnect")
        self.assertEqual(self.ended(self.say("What is in this repo?", chat=chat))[-1]["kind"], "note")
        self.activity(0, 1)

    def test_missing_simple_and_first_slot_with_failed_backup(self):
        self.set_config(simple_chat=LOCAL, chat={"first": LOCAL, "backup": "sonnet medium"})
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["error", "Regular fallback."])
        with mock.patch("baton.chats.tools.missing", side_effect=lambda tool: "missing" if tool == "ollama" else None):
            chat = self.say("What is entropy?")
            self.assertIn("chat crashed", self.ended(chat)[-1]["text"])
            self.activity(0, 1)
            self.ended(self.say("Read the recipe", chat=chat))
        self.open_page()
        self.activity(0, 2)
        self.assertEqual([m["local_chat"] for m in self.page.chats.all[chat]["messages"] if m["kind"] == "you"],
                         [dict(model=LOCAL, outcome="rerouted")] * 2)

    def test_qwen_backup_only_counts_when_selected(self):
        self.set_config(chat={"first": "sonnet medium", "backup": LOCAL})
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Direct answer.", "limit", "Back on the first choice."])
        chat = self.say("Read the recipe")
        self.ended(chat)
        self.activity(0, 0)
        self.simulate(stream(frame("Backup reply."), end()))
        self.assertEqual(self.ended(self.say("Read it again", chat=chat))[-1]["model"], LOCAL)
        self.activity(1, 0)
        # While the first choice is away, Qwen is selected first and can itself need a fallback.
        with mock.patch("baton.chats.tools.missing", side_effect=lambda tool: "missing" if tool == "ollama" else None):
            self.assertEqual(self.ended(self.say("Any more?", chat=chat))[-1]["model"], "sonnet medium")
        self.open_page()
        self.activity(1, 1)

    def test_unavailable_pair_without_handoff_stays_unmeasured(self):
        self.set_config(chat={"first": LOCAL, "backup": "sonnet medium"})
        with mock.patch("baton.chats.tools.missing", return_value="missing"):
            self.assertIn("No chat model", self.ended(self.say("Read the recipe"))[-1]["text"])
        self.activity(0, 0)

    def test_multiple_cloud_attempts_after_simple_failure_count_once(self):
        self.set_config(simple_chat=LOCAL, chat={"first": "sonnet medium", "backup": "gpt-6.2-sol medium"})
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["limit", "error"])
        self.simulate("disconnect")
        self.ended(self.say("What is entropy?"))
        self.assertEqual(len(self.calls("chat")), 2)
        self.activity(0, 1)
