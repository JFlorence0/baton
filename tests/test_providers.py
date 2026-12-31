"""Shared switches, with a file-backed page and offline fake model processes."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from app_helpers import wait_for
from browser import Browser
from helpers import BatonTest, FAKES, ROOT
from sidebar_helpers import Made
from test_dashboard import CHROME
from test_ollama_chat import ChatPage, QUESTION
from test_ollama_protocol import SHOW, end, frame, stream
from test_onward import Pretend, job
from test_review import ReviewTest

from baton import app, balance, config, engine, reviewed, router, runs, tools

LOCAL = "ollama:qwen3.8:27b default"


class SwitchTest(Made, BatonTest):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.project = self.project.resolve()
        for patch in (mock.patch.dict(os.environ, self.env(), clear=True), mock.patch.object(runs, "started_at", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.page = app.App(self.project)
        self.addCleanup(self.page.chats.close)
        self.cfg = config.load(self.project)

    def switch(self, tool, enabled):
        self.page.act("api/provider", dict(tool=tool, enabled=enabled))


class Panel(SwitchTest):
    @unittest.skipUnless(CHROME, "needs Chrome or Chromium")
    def test_mouse_keyboard_touch_and_fixed_qwen(self):
        self.make_usage()
        html = self.tmp / "app.html"
        html.write_text(app.page())
        before = "window.state = " + json.dumps(self.page.state({})) + ";"
        before += """
        window.changes = [];
        window.fetch = async (path, options) => {
          if (path === "api/provider" && options.method === "POST") {
            const {tool, enabled} = JSON.parse(options.body);
            changes.push([tool, enabled]);
            state.providers[tool] = enabled;
          }
          return {ok: true, json: async () => structuredClone(state)};
        };
        window.sw = tool => document.querySelector('[data-k="provider-' + tool + '"]');
        window.indicator = tool => [...document.querySelectorAll('#usage .plan > b')]
          .find(b => b.textContent.toLowerCase() === tool).querySelector('.provider-indicator');
        window.providerStatus = () => document.getElementById(
          document.getElementById('usage').getAttribute('aria-describedby')).textContent;
        """
        page = Browser(CHROME, self.tmp / "chrome", html.as_uri(), before)
        self.addCleanup(page.close)
        page.wait("!!sw('claude')")
        self.assertFalse(page.js("!!document.querySelector('#usage :is(button, input, [role=switch], [tabindex])')"))
        self.assertFalse(page.js("!!document.querySelector('#usage-more.open')"))
        self.assertEqual(page.js("providerStatus()"), "Claude on, Codex on, Qwen always on")
        root = page.do("DOM.getDocument")["root"]["nodeId"]
        usage = page.do("DOM.querySelector", nodeId=root, selector="#usage")["nodeId"]
        accessible = page.do("Accessibility.getPartialAXTree", nodeId=usage, fetchRelatives=False)["nodes"][0]
        self.assertEqual(accessible["role"]["value"], "button")
        self.assertIn("42%", accessible["name"]["value"])
        self.assertEqual(accessible["description"]["value"], "Claude on, Codex on, Qwen always on")
        for tool in ("claude", "codex", "qwen"):
            self.assertTrue(page.js(f"indicator('{tool}').classList.contains('on')"))
        x, y = page.js("((r) => [r.x + r.width/2, r.y + r.height/2])(indicator('claude').getBoundingClientRect())")
        for kind in ("mousePressed", "mouseReleased"):
            page.do("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
        page.wait("document.querySelector('#usage-more.open') && !document.querySelector('#usage-more').getAnimations().length")
        self.assertEqual(page.js("""[...document.querySelectorAll('#usage-more h3 [role=switch]')].map(b =>
            [b.parentNode.textContent, b.getAttribute("aria-checked"), b.disabled])"""),
            [["Claude", "true", False], ["Codex", "true", False], ["Qwen", "true", True]])
        page.js("sw('qwen').click()")
        self.assertEqual(page.js("changes"), [])
        self.assertLess(float(page.js("getComputedStyle(sw('qwen')).opacity")), 1)
        on = page.js("getComputedStyle(sw('claude')).backgroundColor")
        self.assertEqual(on, page.js("getComputedStyle(sw('qwen')).backgroundColor"))
        for tool in ("claude", "codex", "qwen"):
            self.assertEqual(page.js(f"getComputedStyle(indicator('{tool}')).backgroundColor"), on)
            self.assertEqual(page.js(f"getComputedStyle(indicator('{tool}')).opacity"),
                             page.js(f"getComputedStyle(sw('{tool}')).opacity"))
        for tool, touch in (("claude", False), ("codex", True)):
            target = f"sw('{tool}')"
            x, y = page.js(f"((r) => [r.x + r.width/2, r.y + r.height/2])({target}.getBoundingClientRect())")
            if touch:
                page.do("Emulation.setTouchEmulationEnabled", enabled=True)
                page.do("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=x, y=y)])
                page.do("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            else:
                for kind in ("mousePressed", "mouseReleased"):
                    page.do("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
            page.wait(f"{target}.getAttribute('aria-checked') === 'false' && !{target}.hasAttribute('aria-busy')")
            self.assertNotEqual(on, page.js(f"getComputedStyle({target}).backgroundColor"))
            self.assertEqual(page.js(f"getComputedStyle(indicator('{tool}')).backgroundColor"),
                             page.js(f"getComputedStyle({target}).backgroundColor"))
            self.assertIn(f"{tool.title()} off", page.js("providerStatus()"))
            self.assertTrue(page.js("document.querySelector('#usage-more.open').textContent.includes('42% used')"))
            page.js(f"{target}.focus()")
            page.press(" ", "Space", 32)
            page.wait(f"{target}.getAttribute('aria-checked') === 'true'")
            self.assertEqual(page.js(f"getComputedStyle(indicator('{tool}')).backgroundColor"), on)
            self.assertIn(f"{tool.title()} on", page.js("providerStatus()"))
            self.assertTrue(page.js(f"document.activeElement === {target} && !!document.querySelector('#usage-more.open')"))
        self.assertEqual(page.js("changes"), [[t, e] for t in tools.SWITCHABLE for e in (False, True)])
        page.js("document.getElementById('usage').click()")
        page.js("state.providers.claude = state.providers.codex = false")
        page.wait("providerStatus() === 'Claude off, Codex off, Qwen always on'")
        self.assertFalse(page.js("!!document.querySelector('#usage-more.open')"))
        self.assertEqual(page.js("""['claude', 'codex', 'qwen'].map(tool =>
            [indicator(tool).classList.contains('on'), sw(tool).getAttribute('aria-checked')])"""),
            [[False, "false"], [False, "false"], [True, "true"]])


class Providers(SwitchTest):
    def test_shared_saved_state_and_validation(self):
        self.make_usage()
        state = self.page.state({})
        self.assertEqual(state["providers"], dict(claude=True, codex=True, qwen=True))
        for body in (dict(tool="qwen", enabled=False), dict(tool="ollama", enabled=True),
                     dict(tool=[], enabled=True), dict(tool="claude"), dict(tool="codex", enabled=0),
                     dict(tool="claude", enabled="false"), dict(tool="claude", enabled=False, qwen=False)):
            with self.assertRaises(app.No):
                self.page.act("api/provider", body)
        self.switch("claude", False)
        self.switch("codex", False)
        self.assertEqual(self.page.state({})["plans"], state["plans"])
        other = self.tmp / "other"
        other.mkdir()
        self.page.select_project(str(other))
        self.assertEqual(self.page.state({})["providers"], dict(claude=False, codex=False, qwen=True))
        reopened = app.App(self.project)
        self.addCleanup(reopened.chats.close)
        self.assertEqual(reopened.state({})["providers"], dict(claude=False, codex=False, qwen=True))
        for tool in tools.SWITCHABLE:
            reopened.act("api/provider", dict(tool=tool, enabled=True))
            self.assertIsNone(tools.disabled(tool))
        self.assertEqual(json.loads(reopened.settings_file.read_text())["providers"], dict(claude=True, codex=True))

    def test_already_started_subprocess_sees_new_choices(self):
        script = """from baton import config, engine
cfg = config.load(input())
for _ in range(3):
    input()
    print(engine.startable(cfg, 'hard'), flush=True)
"""
        with subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            print(self.project, file=child.stdin)
            for enabled, key in ((True, "first"), (False, "backup"), (True, "first")):
                self.switch("claude", enabled)
                print(file=child.stdin, flush=True)
                line = child.stdout.readline()
                if line.startswith("baton:"):
                    line = child.stdout.readline()
                self.assertEqual(line.strip(), key)

    def start(self, route="hard", **kwargs):
        return engine.start(self.cfg, self.project, dict(route=route, reason="test", task="Read the recipe"), **kwargs)

    def test_no_eligible_provider_keeps_job_and_can_retry(self):
        self.switch("claude", False)
        self.assertEqual(self.start("art"), 1)  # stop means no Codex handoff
        self.assertIn("backup is 'stop'", self.state()["message"])
        self.switch("codex", False)
        self.assertEqual(self.start(), 1)
        run = runs.Run(self.runs()[-1])
        self.assertIn("switched off", run.state["message"])
        self.assertFalse(run.state["attempts"])
        self.assertEqual(self.calls(), [])
        self.assertIn("retry", self.page.watch.detail(run)["can"])
        self.assertNotIn("handover", self.page.watch.detail(run)["can"])
        self.switch("codex", True)
        self.assertIn("handover", self.page.watch.detail(run)["can"])
        self.assertEqual(engine.resume(self.cfg, run), 0)
        self.assertEqual([c["tool"] for c in self.calls()], ["codex"])
        self.assertIn("Read the recipe", self.calls()[0]["prompt"])

    def test_qwen_only_where_configured_and_never_for_pictures(self):
        self.switch("claude", False)
        self.switch("codex", False)
        self.cfg["routes"]["bulk"].update(first=LOCAL, backup="gpt-6-luna medium")
        self.cfg["routes"]["feature"]["third"] = LOCAL
        self.assertEqual(engine.startable(self.cfg, "feature"), "third")
        script = self.fake / "local"
        script.write_text(json.dumps([SHOW, stream(frame("Done."), end())]))
        command = tools.worker_command

        def offline(*args, **kwargs):
            cmd = command(*args, **kwargs)
            self.assertEqual(args[0]["tool"], "ollama")
            cmd[2:3] = [str(FAKES / "ollama.py"), str(script)]
            return cmd

        with mock.patch.object(tools, "worker_command", side_effect=offline):
            self.assertEqual(self.start("bulk"), 0)
            self.assertEqual(self.state()["attempts"][0]["tool"], "ollama")
            self.assertEqual(self.start("bulk", loaded=[("one.png", b"picture")]), 1)
        self.assertIn("can't see pictures", self.state()["message"])
        self.assertEqual(self.state()["pictures"], ["one.png"])
        self.assertEqual(self.calls(), [])

    def test_switch_during_job_allows_completion_then_changes_retry(self):
        self.scenario(claude=[dict(do="checks_fail", seconds=.5)], codex=["ok"])
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.start)
            wait_for(lambda: self.calls("claude"))
            self.switch("claude", False)
            self.assertEqual(result.result(), 0)
        first, second = self.state()["attempts"]
        self.assertEqual((first["tool"], first["outcome"], second["tool"]), ("claude", "checks_failed", "codex"))
        self.assertIn("TAKING OVER", self.calls("codex")[0]["prompt"])
        self.assertEqual(self.state()["out"], [])

    def test_switch_between_selection_and_spawn_skips_without_an_attempt(self):
        launch = tools.launch

        def change(tool, *args, **kwargs):
            if tool == "claude":
                self.switch(tool, False)
            return launch(tool, *args, **kwargs)

        with mock.patch.object(tools, "launch", side_effect=change):
            self.assertEqual(self.start(), 0)
        self.assertEqual([a["tool"] for a in self.state()["attempts"]], ["codex"])
        self.assertEqual([c["tool"] for c in self.calls()], ["codex"])

    def test_blocked_answer_reaches_worker_on_retry(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.assertEqual(self.start("art"), 10)
        self.switch("claude", False)
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1]), answer="Blue please"), 1)
        self.assertEqual(len(self.calls()), 1)
        self.switch("claude", True)
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1])), 0)
        self.assertIn("Blue please", self.calls("claude")[-1]["prompt"])

    def test_resume_with_answer_moves_to_enabled_worker(self):
        self.scenario(claude=["needs_decision"], codex=["ok"])
        self.assertEqual(self.start(), 10)
        self.switch("claude", False)
        self.assertEqual(engine.resume(self.cfg, runs.Run(self.runs()[-1]), answer="Blue please"), 0)
        self.assertIn("Blue please", self.calls("codex")[0]["prompt"])
        self.assertEqual(len(self.calls("claude")), 1)

    def test_no_disabled_escalation_or_handoff(self):
        self.switch("claude", False)
        self.scenario(codex=["gives_up", "limit"])
        self.assertEqual(self.start("feature"), 1)
        self.assertIn("Claude is switched off", self.state()["message"])
        self.assertEqual(self.start("small"), 1)
        self.assertIn("Claude is switched off", self.state()["message"])
        self.assertEqual(self.state()["out"], ["codex"])
        self.assertEqual([c["tool"] for c in self.calls()], ["codex", "codex"])

    def test_sorter_balance_and_direct_launch_guards(self):
        cfg = self.cfg
        self.switch("codex", False)
        self.scenario(claude=["sort:small"])
        self.assertEqual(router.sort("Read a recipe", cfg)[0]["route"], "small")
        self.assertEqual([c["tool"] for c in self.calls()], ["claude"])
        self.switch("claude", False)
        self.assertIsNone(router.sort("Read a recipe", cfg)[0])
        for tool in tools.SWITCHABLE:
            p = config.plan(cfg["review"][tool], cfg)
            with self.assertRaises(tools.ProviderOff):
                tools.ask(p, "hello", cfg)
            with self.assertRaises(tools.ProviderOff):
                tools.worker_command(p, self.project, self.tmp, cfg)
            with self.assertRaises(tools.ProviderOff):
                tools.chat_command(p, self.project, "")
        with self.assertRaises(tools.ProviderOff):
            tools.usage_check(config.plan(cfg["balance"]["claude_check"], cfg), cfg)
        self.switch("codex", True)
        self.assertEqual(balance.decide(cfg, "hard", self.project)["start"], "backup")
        self.assertEqual(balance.decide(cfg, "small", self.project)["start"], "first")
        self.assertEqual(len(self.calls()), 1)
        self.switch("claude", True)
        self.cfg["routes"]["feature"]["balance"] = "yes"
        balance.decide(cfg, "feature", self.project)
        self.assertEqual(len(self.calls("check")), 1)


class ChatSwitches(ChatPage):
    settings = {"simple_chat": LOCAL}

    def test_current_reply_finishes_but_next_call_skips_codex(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.set_config(chat={"first": "gpt-6.2-sol medium", "backup": "sonnet medium"})
        self.scenario(chat=[dict(do="says", text="First.", seconds=.5), "Next."])
        chat = self.say("Read the recipe")
        wait_for(lambda: self.calls("chat"))
        self.page.set_provider(dict(tool="codex", enabled=False))
        self.assertEqual(self.ended(chat)[-1]["text"], "First.")
        self.assertEqual(self.ended(self.say("Read it again", chat=chat))[-1]["model"], "sonnet medium")
        self.assertEqual([c["argv"][0] for c in self.calls()], ["exec", "-p"])

    def test_no_cooldown_or_session_loss_and_no_unconfigured_fallback(self):
        self.cloud.side_effect = lambda tool: str(FAKES / tool)
        self.scenario(chat=["Claude", "Codex", "Claude again"])
        chat = self.say("Read the recipe")
        self.ended(chat)
        self.page.set_provider(dict(tool="claude", enabled=False))
        self.assertEqual(self.ended(self.say("Read the recipe again", chat=chat))[-1]["text"], "Codex")
        self.assertFalse(self.page.chats.all[chat]["first_back"])
        self.page.set_provider(dict(tool="codex", enabled=False))
        messages = self.ended(self.say("Read the missing recipe", chat=chat))
        self.assertIn("Your message is saved", messages[-1]["text"])
        self.assertEqual(len(self.calls()), 2)
        self.simulate(stream(frame("Local."), end()))
        self.assertEqual(self.ended(self.say(QUESTION))[-1]["model"], LOCAL)
        self.page.set_provider(dict(tool="claude", enabled=True))
        self.assertEqual(self.ended(self.say("Read the recipe again", chat=chat))[-1]["text"], "Claude again")
        self.assertIn("--resume", self.calls()[-1]["argv"])
        self.assertIn("Read the missing recipe", self.calls()[-1]["prompt"])


class ReviewSwitches(ReviewTest):
    def test_never_self_review_but_local_can_use_either_company(self):
        folder = runs.home() / "app"
        folder.mkdir(exist_ok=True, parents=True)
        runs.save_private(folder / "settings.json", {"providers": {"codex": False}})
        record = self.review(self.done("claude"))
        self.assertIn("Codex is switched off", reviewed.line(record))
        self.assertFalse(self.calls())
        self.put("old.txt", "one\n")
        with mock.patch.object(runs, "started_at", return_value=None):
            record = self.review(self.done("ollama"))
        self.assertEqual((record["state"], record["tool"]), ("done", "claude"))


class QueueSwitches(Pretend):
    def test_blocked_job_does_not_consume_a_repair(self):
        self.says(job("one"))
        self.ends("one", "error", provider_blocked=True, message="Claude is switched off")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.step("one")["state"], "failed")
