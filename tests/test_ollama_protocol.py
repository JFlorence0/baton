"""The local runner, including real stdin, JSON events and HTTP framing, without a server."""
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import FAKES, ROOT

sys.path.insert(0, str(ROOT))
from baton import ollama, reader, tools  # noqa: E402

MODEL = "qwen3.8:27b"
SHOW = (200, "application/json", '{"capabilities":["completion","tools","thinking"]}')


def frame(content="", **message):
    return {"model": MODEL, "message": dict(role="assistant", content=content, **message), "done": False}


def end(**extra):
    return dict(frame(), done=True, done_reason="stop", **extra)


def stream(*rows):
    return (200, "application/x-ndjson", "".join(json.dumps(r) + "\n" for r in rows))


def read(args, index=0, name="read_file"):
    return {"id": f"call_{index}", "function": {"index": index, "name": name, "arguments": args}}


class Protocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        (self.project / "recipe").write_text("fresh peas")
        self.home = self.project / "private"
        self.home.mkdir()
        (self.home / "job").write_text("secret-probe-value")

    def start(self, replies, project=True):
        script = self.home / "responses"
        script.write_text(json.dumps(replies))
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home), OPENAI_API_KEY="secret", OLLAMA_API_KEY="secret",
                             HTTP_PROXY="https://example.invalid", XAI_API_KEY="secret", OLLAMA_HOST="example.invalid"):
            cmd = tools.ollama_command(MODEL, self.project if project else None, "system rules", files_only=True)
            env = tools.clean_env("ollama")
        self.assertEqual(set(env), {"PATH", "BATON_WORKER"})
        self.assertEqual(cmd[2], str(ROOT / "baton" / "ollama.py"))
        cmd[2:3] = [str(FAKES / "ollama.py"), str(script)]
        return subprocess.Popen(cmd, cwd=self.project, env=env, text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def invoke(self, *replies, show=SHOW, success=False, project=True, prompt="read recipe"):
        with self.start([show, *replies], project) as proc:
            out, err = proc.communicate(prompt, timeout=10)
        self.assertEqual(proc.returncode, 0 if success else 1, (out, err))
        events = [json.loads(line) for line in out.splitlines()]
        self.assertNotIn("secret", out)
        self.assertNotIn("private reasoning", out)
        self.requests = []
        for line in err.splitlines():
            headers, payload = json.loads(line)
            path = "/api/chat" if self.requests else "/api/show"
            self.assertTrue(headers.startswith("POST " + path + " HTTP/1.1\r\nHost: 127.0.0.1:11434"))
            self.assertNotIn("authorization", headers.lower())
            self.assertEqual(payload["model"], MODEL)
            self.requests.append(payload)
        if not success:
            self.assertEqual(events[-1]["type"], "error")
            self.assertIn(MODEL, events[-1]["message"])
            self.assertIn("127.0.0.1:11434/api/chat", events[-1]["message"])
            self.assertNotIn("turn.completed", out)
            self.assertNotIn("agent_message", out)
        return events

    def test_several_calls_and_result_continuation(self):
        counts = dict(prompt_eval_count=100, prompt_eval_cached_count=20, eval_count=30)
        events = self.invoke(
            stream(frame(thinking="private reasoning"), frame("checking", tool_calls=[read('{"pa')]),
                   frame(tool_calls=[{"function": {"index": 0, "arguments": 'th":"recipe"}'}},
                                     read({"pattern": "peas"}, 1, "search")]), end(**counts)),
            stream(frame(thinking="private reasoning"), frame("fresh "), frame("peas"), end(**counts)), success=True)
        show, first, second = self.requests
        self.assertEqual(show, {"model": MODEL})
        self.assertTrue(first["stream"])
        self.assertFalse(first["truncate"])
        self.assertEqual(first["options"], {"num_predict": ollama.OUTPUT})
        self.assertNotIn("think", first)
        self.assertEqual([s["function"]["parameters"] for s in first["tools"]], [s["inputSchema"] for s in reader.FILE_TOOLS])
        self.assertEqual(first["messages"], [{"role": "system", "content": "system rules"}, {"role": "user", "content": "read recipe"}])
        self.assertEqual(second["messages"][:2], first["messages"])
        assistant, opened, found = second["messages"][2:]
        self.assertEqual(assistant, {"role": "assistant", "content": "checking", "thinking": "private reasoning",
                                     "tool_calls": [read({"path": "recipe"}), read({"pattern": "peas"}, 1, "search")]})
        self.assertEqual(opened, {"role": "tool", "tool_name": "read_file", "content": "1\tfresh peas"})
        self.assertEqual(found["tool_name"], "search")
        self.assertIn("fresh peas", found["content"])
        self.assertEqual(events[0], {"type": "ollama.response", "model": MODEL, "host": "127.0.0.1", "port": 11434,
                                     "path": "/api/chat", "frames": 4, "done": True, "done_reason": "stop"})
        self.assertEqual([e["item"]["tool"] for e in events if e["type"] == "item.started"], ["read_file", "search"])
        self.assertEqual(events[-2]["item"], {"type": "agent_message", "text": "fresh peas"})
        self.assertEqual(events[-1], {"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 40, "output_tokens": 60}})

    def test_without_a_project_there_are_no_tools(self):
        self.invoke(stream(frame("hi"), end()), project=False, success=True)
        self.assertNotIn("tools", self.requests[1])
        events = self.invoke(stream(frame(tool_calls=[read({"path": "recipe"})]), end()), project=False)
        self.assertFalse(any("item" in e for e in events))

    def test_reader_excludes_home_and_hidden_files(self):
        (self.project / ".env").write_text("secret-probe-value")
        calls = [read({"path": ".env"}), read({"path": "private/job"}, 1)]
        events = self.invoke(stream(frame(tool_calls=calls), end()), stream(frame("Denied"), end()), success=True)
        self.assertNotIn("secret-probe-value", json.dumps(self.requests))
        self.assertEqual([e["item"]["status"] for e in events if e.get("item", {}).get("status")], ["failed", "failed"])

    def test_invalid_batch_never_dispatches_its_first_call(self):
        for bad in (read('{"path":', 1), read('{"path":"a","path":"b"}', 1), read("null", 1),
                    read({}, 1), read({"path": "recipe", "start": True}, 1),
                    read({"path": "recipe", "extra": 1}, 1), read({}, 1, "git_status"), read({}, 1, "shell"),
                    read({}, 9), read({"path": "duplicate"})):
            with self.subTest(bad=bad):
                calls = [read({"path": "recipe"}), bad]
                events = self.invoke(stream(frame(tool_calls=calls), end()))
                self.assertFalse(any("item" in e for e in events))

    def test_only_a_clean_end_and_answer_can_finish(self):
        call = frame(tool_calls=[read({"path": "recipe"})])
        for reply in (stream(frame("partial")), stream(call), stream(frame(thinking="private reasoning"), end()),
                      stream(frame("bad thinking", thinking={}), end()), stream(frame("answer"), end(prompt_eval_count=40000)),
                      stream(frame("partial"), {"error": "secret"}), stream(frame("answer"), dict(end(), done_reason="length")),
                      stream(frame("answer"), end(), end()), stream(dict(frame("answer"), model="different"), end()),
                      stream(frame("answer"), dict(end(), done="true")), stream(end()), "disconnect",
                      (200, "application/x-ndjson", "{\n"), (200, "text/event-stream", "data: [DONE]\n"),
                      (200, "application/x-ndjson", "x" * (ollama.MAX_RESPONSE + 1))):
            with self.subTest(case=str(reply)[:100]):
                events = self.invoke(reply)
                self.assertFalse(any("item" in e for e in events))
        self.invoke(stream(call, end()), "disconnect")
        self.invoke(stream(call, end()), stream(end()))

    def test_failed_requests_do_not_redirect_retry_or_leak_errors(self):
        for status in (302, 401, 429, 500):
            events = self.invoke((status, "application/json", '{"error":"secret"}'))
            self.assertIn(str(status), events[-1]["message"])
            self.assertEqual(len(self.requests), 2)
        self.assertIn("timed out", self.invoke("timeout")[-1]["message"])
        self.assertIn("context", self.invoke(stream({"error": "context exceeded"}))[-1]["message"])

    def test_missing_remote_or_incapable_model_gets_no_prompt(self):
        for status, metadata, why in ((404, {"error": "missing"}, "ollama list"), (200, {"capabilities": []}, "tools"),
                                      (200, {"remote_host": "example.invalid"}, "remote"), (200, {"remote_model": MODEL}, "remote")):
            events = self.invoke(show=(status, "application/json", json.dumps(metadata)))
            self.assertIn(why, events[-1]["message"])
            self.assertEqual(self.requests, [{"model": MODEL}])

    def test_context_and_round_limits(self):
        self.assertIn("context", self.invoke(prompt="é" * 18000)[-1]["message"])
        self.assertFalse(self.requests)
        (self.project / "recipe").write_text("a" * 27000)
        call = stream(frame(tool_calls=[read({"path": "recipe"})]), end())
        self.assertIn("context", self.invoke(call)[-1]["message"])
        self.assertEqual(len(self.requests), 2)
        (self.project / "recipe").write_text("small")
        events = self.invoke(*([call] * (ollama.MAX_ROUNDS + 1)))
        self.assertIn("rounds", events[-1]["message"])
        self.assertEqual(sum(e["type"] == "item.started" for e in events), ollama.MAX_ROUNDS)

    def test_sigterm_stops_waiting_for_a_response(self):
        with self.start([SHOW, "hang"]) as proc, selectors.DefaultSelector() as ready:
            try:
                proc.stdin.write("prompt")
                proc.stdin.close()
                ready.register(proc.stderr, selectors.EVENT_READ)
                data = b""
                while b"/api/chat" not in data:
                    self.assertTrue(ready.select(5))
                    piece = os.read(proc.stderr.fileno(), 4096)
                    self.assertTrue(piece)
                    data += piece
                proc.terminate()
                self.assertEqual(proc.wait(timeout=3), -signal.SIGTERM)
                self.assertEqual(proc.stdout.read(), "")
            finally:
                if proc.poll() is None:
                    proc.kill()
