"""Check the live smoke observer with a simulated HTTP socket."""
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import live_ollama
from fakes import ollama as fake
from live_ollama import CONFIG, FILE, LOCAL, MODEL, TASK, observe, verify_turn
from test_ollama_protocol import SHOW, end, frame, read, stream

from baton import balance, config, ollama, router, tools


class SmokeEvidence(unittest.TestCase):
    def test_smoke_config_and_prompt_do_not_need_cloud_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / ".baton.json").write_text(json.dumps(CONFIG))
            cfg = config.load(project)
            with mock.patch.object(tools, "binary", side_effect=AssertionError("cloud executable lookup")):
                choice = router.choose(TASK, cfg, "local")
                picked = balance.decide(cfg, choice["route"], project, no_balance=True)
            self.assertEqual(choice["route"], "local")
            self.assertFalse(choice["sorted"] or choice["refuse"])
            self.assertEqual(picked["start"], "first")
            self.assertEqual(picked["checks"], [])
            self.assertEqual(cfg["routes"], CONFIG["routes"])
            self.assertEqual(cfg["chat"], {"first": LOCAL, "backup": LOCAL})
            self.assertFalse(cfg["review"]["on"])

    def test_reports_context_size_and_gpu_share(self):
        running = {"models": [{"name": MODEL, "model": MODEL, "size": 200, "size_vram": 150, "context_length": 32768}]}
        for reply, said in ((running, "context size 32768, GPU share 75%"), ({"models": []}, "not loaded")):
            with mock.patch.object(live_ollama.http.client, "HTTPConnection") as http:
                response = http.return_value.getresponse.return_value
                response.status, response.read.return_value = 200, json.dumps(reply).encode()
                self.assertIn(said, live_ollama.loaded())
            http.return_value.request.assert_called_once_with("GET", "/api/ps")

    def trace(self, *, read_file=True):
        token = "probe-unique-value"
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / FILE).write_text(token)
            (project / ".baton.json").write_text(json.dumps(dict(CONFIG, local_model={"name": MODEL})))
            with mock.patch.dict("os.environ", BATON_LOCAL_MODEL=""):
                self.settings = config.local_settings(config.load(project), MODEL)
            trace = project / "trace.jsonl"
            turns = [SHOW]
            if read_file:
                turns.append(stream(frame(tool_calls=[read({"path": FILE})]), end()))
            turns.append(stream(frame("Value: "), frame(token), end()))
            prompt = "Find the value" if read_file else f"Earlier answer: {token}. What was it?"
            argv = ["live_ollama.py", str(trace), json.dumps(self.settings), MODEL, "",
                    str(project), str(project / "home"), "--files-only"]
            with (mock.patch.object(sys, "argv", argv),
                  mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(prompt.encode()))),
                  mock.patch.object(ollama.signal, "signal"),
                  mock.patch.object(ollama.signal, "alarm"),
                  mock.patch.object(ollama, "request", ollama.request),
                  mock.patch.object(ollama, "run", ollama.run),
                  mock.patch.object(fake, "replies", iter(turns), create=True),
                  mock.patch.object(ollama.socket, "create_connection", fake.Socket),
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(observe(str(trace)), 0)
            return [json.loads(row) for row in trace.read_text().splitlines()], token

    def test_cleanup_reports_unverified_tools_without_prompts_or_results(self):
        rows, token = self.trace()
        command = "python3 -m unittest test_module"
        call = {"type": "mcp_tool_call", "id": "1.0", "tool": "run_command"}
        rows.append({"event": {"type": "item.started", "item": dict(call, arguments={"command": command})}})
        rows.append({"event": {"type": "item.completed", "item": dict(call, status="failed")}})
        case = live_ollama.LiveOllama()
        case.setUp()
        with contextlib.redirect_stderr(io.StringIO()) as log:
            try:
                case.trace.write_text("".join(json.dumps(row) + "\n" for row in rows) + "{")
            finally:
                case.doCleanups()
        output = log.getvalue()
        self.assertLess(output.index(FILE), output.index(command))
        self.assertIn("0.0 read_file completed", output)
        self.assertIn("1.0 run_command failed", output)
        self.assertNotIn("Find the value", output)
        self.assertNotIn(token, output)

    def test_requires_a_real_read_and_completed_loopback_streams(self):
        rows, token = self.trace()
        self.assertEqual(len(verify_turn(self, rows, token, self.settings, read=True)), 2)
        for field, value in (("path", "/v1/chat/completions"), ("peer", ["localhost", 1]),
                             ("exchange", []), ("stream", False), ("think", False), ("options", {})):
            with self.subTest(field=field):
                changed = copy.deepcopy(rows)
                [r["request"] for r in changed if "request" in r][-1][field] = value
                with self.assertRaises(AssertionError):
                    verify_turn(self, changed, token, self.settings, read=True)
        mutated = copy.deepcopy(rows)
        exchange = [r["request"] for r in mutated if "request" in r][-1]["exchange"]
        exchange.pop(0)  # A result alone cannot prove the native tool continuation.
        with self.assertRaises(AssertionError):
            verify_turn(self, mutated, token, self.settings, read=True)
        with self.assertRaises(AssertionError):
            verify_turn(self, rows[:-1], token, self.settings, read=True)

    def test_follow_up_requires_the_prior_value_in_history(self):
        rows, token = self.trace(read_file=False)
        self.assertEqual(len(verify_turn(self, rows, token, self.settings, read=False)), 1)
        [r["request"] for r in rows if "request" in r][-1]["user"] = ["What was it?"]
        with self.assertRaises(AssertionError):
            verify_turn(self, rows, token, self.settings, read=False)
