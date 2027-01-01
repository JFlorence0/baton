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

from helpers import FAKES, LOCAL_MODEL, ROOT

sys.path.insert(0, str(ROOT))
from baton import config, ollama, reader, tools  # noqa: E402

MODEL = LOCAL_MODEL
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
        self.cfg = {"local_model": {"name": MODEL, "context": 32768, "thinking": "low", "timeout": 47}}

    def start(self, replies, project=True, evidence=False):
        script = self.home / "responses"
        script.write_text(json.dumps(replies))
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home), OPENAI_API_KEY="secret", OLLAMA_API_KEY="secret",
                             HTTP_PROXY="https://example.invalid", XAI_API_KEY="secret", OLLAMA_HOST="example.invalid"):
            cmd = tools.ollama_command(MODEL, config.local_settings(self.cfg, MODEL),
                                       self.project if project else None, "system rules", files_only=True)
            if evidence:
                cmd.append("--evidence")
            env = tools.clean_env("ollama")
        self.assertEqual(set(env), {"PATH", "BATON_WORKER"})
        self.assertEqual(cmd[2], str(ROOT / "baton" / "ollama.py"))
        cmd[2:3] = [str(FAKES / "ollama.py"), str(script)]
        return subprocess.Popen(cmd, cwd=self.project, env=env, text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def invoke(self, *replies, show=SHOW, success=False, project=True, prompt="read recipe", evidence=False):
        with self.start([show, *replies], project, evidence) as proc:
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
        self.assertEqual(first["options"], {"num_ctx": 32768, "num_predict": ollama.OUTPUT})
        self.assertEqual(first["think"], "low")
        self.assertEqual(second["think"], "low")
        self.assertNotIn("timeout", first)
        self.assertEqual([s["function"]["parameters"] for s in first["tools"]], [s["inputSchema"] for s in reader.FILE_TOOLS])
        described = {s["function"]["name"]: s["function"]["description"] for s in first["tools"]}
        self.assertIn("200 lines", described["read_file"])
        self.assertIn("600 lines", next(s["description"] for s in reader.TOOLS if s["name"] == "read_file"))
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

    def test_think_is_omitted_for_other_tags_and_false_is_sent(self):
        local = self.cfg["local_model"]
        local["name"] = "another:tag"
        local["context"] = 16384
        self.invoke(stream(frame("OK"), end()), project=False, success=True)
        self.assertNotIn("think", self.requests[1])
        self.assertEqual(self.requests[1]["options"]["num_ctx"], 16384)
        local.update(name=MODEL, thinking=False)
        self.invoke(stream(frame("OK"), end()), project=False, success=True)
        self.assertIs(self.requests[1]["think"], False)

    def test_socket_uses_configured_timeout(self):
        settings = ollama.Settings(**config.local_settings(self.cfg, MODEL))
        with mock.patch.object(ollama.http.client, "HTTPConnection") as connection:
            connection.return_value.getresponse.return_value.__enter__.return_value.status = 200
            with ollama.request(settings, "/api/show", "{}"):
                pass
        connection.assert_called_once_with(ollama.HOST, ollama.PORT, timeout=47)

    def test_runner_rejects_malformed_settings_before_requesting(self):
        for raw in ("{", "[]", "{}", '{"context":8192,"context":32768,"thinking":null,"timeout":1}',
                    '{"context":true,"thinking":null,"timeout":1}',
                    '{"context":8192,"thinking":"TooHigh","timeout":1}',
                    '{"context":8192,"thinking":null,"timeout":0}'):
            with self.subTest(raw=raw):
                cmd = tools.ollama_command(MODEL, config.local_settings(self.cfg, MODEL))
                cmd[3] = raw
                result = subprocess.run(cmd, input="", text=True, capture_output=True, timeout=10,
                                        env=tools.clean_env("ollama"))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout)["diagnostic"], ollama.BAD_SETTINGS)

    def test_refused_thinking_level_has_configuration_guidance(self):
        refusal = {"error": "secret invalid think value"}
        for reply in ((400, "application/json", json.dumps(refusal)), stream(refusal)):
            error = self.invoke(reply)[-1]
            self.assertIn("thinking level refused", error["message"])
            self.assertIn("local_model.thinking", error["message"])
            self.assertIn("ollama show <model>", error["message"])

    def test_numbered_result_only_on_success_in_evidence_mode(self):
        (self.project / "recipe").write_text("first\nsecond")
        calls = [read({"path": "recipe", "start": 2}), read({"path": "missing"}, 1)]
        for evidence in (True, False):
            events = self.invoke(stream(frame(tool_calls=calls), end()), stream(frame("OK"), end()),
                                 success=True, evidence=evidence)
            opened, missing = [e["item"] for e in events if e.get("item", {}).get("status")]
            self.assertEqual(opened.get("evidence"), "2\tsecond" if evidence else None)
            self.assertEqual(missing["status"], "failed")
            self.assertNotIn("evidence", missing)

    def test_without_a_project_there_are_no_tools(self):
        self.invoke(stream(frame("hi"), end()), project=False, success=True)
        self.assertNotIn("tools", self.requests[1])
        events = self.invoke(stream(frame(tool_calls=[read({"path": "recipe"})]), end()),
                             stream(frame("hi"), end()), project=False, success=True)
        self.assertEqual(self.requests[-1]["messages"][-1]["role"], "tool")
        self.assertFalse(any("tool" in e.get("item", {}) for e in events))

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
                events = self.invoke(stream(frame(tool_calls=calls), end()), "disconnect")
                self.assertFalse(any("item" in e for e in events))

    def test_invalid_calls_are_returned_for_two_corrections_without_dispatch(self):
        for bad in (read({"path": "secret"}, name="other"), read({"path": "secret", "start": "1"}),
                    read({"path": "secret", "end": 2}), read('{"path":'), read('{"path":"a","path":"b"}'),
                    read(None), read([]), read({"path": "recipe", "start": 0})):
            with self.subTest(bad=bad):
                invalid = stream(frame(tool_calls=[bad]), end())
                events = self.invoke(invalid, invalid, stream(frame(tool_calls=[read({"path": "recipe"})]), end()),
                                     stream(frame("done"), end()), success=True)
                self.assertEqual(len([e for e in events if e["type"] == "item.started"]), 1)
                for request in self.requests[2:4]:
                    feedback = request["messages"][-1]
                    self.assertEqual(feedback["role"], "tool")
                    self.assertIn("failed", feedback["content"].lower())
                failed = self.invoke(invalid, invalid, invalid)
                self.assertEqual(len(self.requests), 4)
                self.assertFalse(any("item" in e for e in failed))
                self.assertEqual(failed[-1]["code"], "tool_error")

    def test_retry_empty_answer_once(self):
        blank = stream(frame(" ", thinking="private reasoning"), end())
        self.invoke(blank, stream(frame("ready"), end()), success=True)
        self.assertIn("answer", self.requests[-1]["messages"][-1]["content"])
        failure = self.invoke(blank, blank)[-1]
        self.assertIn("no final answer", failure["message"])
        self.assertEqual(len(self.requests), 3)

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
                events = self.invoke(reply, "disconnect")
                self.assertFalse(any("item" in e for e in events))
        self.invoke(stream(call, end()), "disconnect")
        self.invoke(stream(call, end()), stream(end()), stream(end()))

    def test_failed_requests_do_not_redirect_retry_or_leak_errors(self):
        for status in (302, 401, 429, 500):
            events = self.invoke((status, "application/json", '{"error":"secret"}'))
            self.assertIn(str(status), events[-1]["message"])
            self.assertEqual(len(self.requests), 2)
        error = self.invoke("timeout")[-1]
        self.assertIn("timed out", error["message"])
        self.assertEqual(error["code"], "timed_out")
        error = self.invoke(stream({"error": "context exceeded"}))[-1]
        self.assertIn("context", error["message"])
        self.assertEqual(error["code"], "out_of_room")
        self.assertEqual(self.invoke(stream(frame("answer"), dict(end(), done_reason="length")))[-1]["code"], "out_of_room")
        self.assertEqual(self.invoke("disconnect")[-1]["code"], "tool_error")

    def test_context_refusal_retries_only_with_a_smaller_history_and_never_repeats_tools(self):
        (self.project / "recipe").write_text("one\ntwo")
        reads = [stream(frame(tool_calls=[read(dict(path="recipe", start=n))]), end()) for n in (1, 2)]
        refused = stream({"error": "context exceeded"})
        events = self.invoke(*reads, refused, stream(frame("OK"), end()), success=True)
        before, after = [r["messages"] for r in self.requests[-2:]]
        self.assertEqual(after, before[:2] + before[-2:])
        self.assertEqual(sum(e["type"] == "item.started" for e in events), 2)
        self.assertEqual(self.invoke(*reads, refused, refused)[-1]["code"], "out_of_room")

    def test_a_missing_model_named_like_another_error_is_still_missing(self):
        error = self.invoke(show=(404, "application/json", '{"error":"model \'context-test\' not found"}'))[-1]
        self.assertIn("ollama list", error["message"])
        self.assertEqual(error["code"], "tool_error")

    def test_missing_remote_or_incapable_model_gets_no_prompt(self):
        for status, metadata, why in ((404, {"error": "missing"}, "ollama list"), (200, {"capabilities": []}, "tools"),
                                      (200, {"remote_host": "example.invalid"}, "remote"), (200, {"remote_model": MODEL}, "remote")):
            events = self.invoke(show=(status, "application/json", json.dumps(metadata)))
            self.assertIn(why, events[-1]["message"])
            self.assertEqual(self.requests, [{"model": MODEL}])

    def results(self):
        return [m["content"] for m in self.requests[-1]["messages"] if m["role"] == "tool"]

    def test_context_and_round_limits(self):
        # 40,000 bytes is past the old byte limit, but only 16,000 estimated tokens.
        self.invoke(stream(frame("OK"), end()), prompt="é" * 20000, success=True)
        for prompt in ("é" * 40000, "é" * 70000):  # over by the estimate, then over what is read at all
            error = self.invoke(prompt=prompt)[-1]
            self.assertIn("context", error["message"])
            self.assertEqual(error["code"], "out_of_room")
            self.assertFalse(self.requests)
        full = stream(frame(tool_calls=[read({"path": "recipe"})]), end(prompt_eval_count=27640, eval_count=0))
        events = self.invoke(full)
        self.assertEqual(events[-1]["code"], "out_of_room")
        self.assertFalse(any("item" in e for e in events))  # no tool starts when its result can't fit
        (self.project / "recipe").write_text("a" * 7000)  # room for a short result, but not for this one line
        events = self.invoke(stream(frame(tool_calls=[read({"path": "recipe"})]), end(prompt_eval_count=27000, eval_count=0)))
        self.assertEqual(events[-1]["code"], "out_of_room")
        self.assertEqual(len(self.requests), 2)
        (self.project / "recipe").write_text("small")
        events = self.invoke(*[stream(frame(tool_calls=[read({"path": "recipe", "start": n + 1})]), end())
                               for n in range(ollama.MAX_ROUNDS + 1)])
        self.assertIn("rounds", events[-1]["message"])
        self.assertEqual(events[-1]["code"], "too_many_steps")
        self.assertEqual(sum(e["type"] == "item.started" for e in events), ollama.MAX_ROUNDS)

    def test_file_reads_come_in_local_chunks(self):
        for row, last in (("x", 200), ("x" * 100, 80)):  # the line limit, then the character limit
            (self.project / "recipe").write_text((row + "\n") * 700)
            self.invoke(stream(frame(tool_calls=[read({"path": "recipe"})]), end()), stream(frame("OK"), end()), success=True)
            [text] = self.results()
            self.assertIn(f"ask again with start={last + 1} ", text)
            self.assertEqual(len(text.split("\n")), last + 1)
        self.assertEqual(len(reader.Project(self.project).read_file("recipe").split("\n")), 601)

    def test_a_read_never_skips_part_of_a_line(self):
        (self.project / "recipe").write_text("a" * 7900 + "\n" + "b" * 3000)
        local = reader.Project(self.project, lines=200, chars=8000)
        self.assertEqual(local.read_file("recipe"), f"1\t{'a' * 7900}\n(2 lines in all; ask again with start=2 for more)")
        self.assertEqual(local.read_file("recipe", 2), "2\t" + "b" * 3000)

    def test_a_result_that_fits_is_not_refused(self):
        (self.project / "recipe").write_text("small")
        (self.project / "long").write_text("x" * 1000)
        for count, paths in ((27600, ["recipe"]),  # 48 tokens left
                             (27148, ["long", "recipe"])):  # 500 left, most of it for the first
            with self.subTest(paths=paths):
                calls = [read({"path": path}, n) for n, path in enumerate(paths)]
                self.invoke(stream(frame(tool_calls=calls), end(prompt_eval_count=count, eval_count=0)),
                            stream(frame("OK"), end()), success=True)
                self.assertEqual(self.results(), ["1\t" + (self.project / path).read_text() for path in paths])

    def test_an_oversized_result_is_cut_at_a_line_end(self):
        (self.project / "recipe").write_text("".join(f"peas {n:03} {'x' * 60}\n" for n in range(1, 301)))
        for name, args, hint in (("read_file", {"path": "recipe"}, "(300 lines in all; ask again with start="),
                                 ("search", {"pattern": "peas"}, "narrow the request")):
            with self.subTest(name=name):
                # 26,000 counted leaves 1,648 tokens: about 4,000 bytes.
                events = self.invoke(stream(frame(tool_calls=[read(args, name=name)]),
                                            end(prompt_eval_count=26000, eval_count=0)),
                                     stream(frame("OK"), end()), success=True, evidence=True)
                [text] = self.results()
                *rows, note = text.split("\n")
                self.assertIn(hint, note)
                self.assertGreater(len(rows), 20)
                self.assertLess(len(text), 4200)
                self.assertTrue(all(row.endswith("x" * 60) for row in rows))
                if name == "read_file":
                    self.assertTrue(note.endswith(f"start={len(rows) + 1} for more)"))
                [item] = [e["item"] for e in events if e.get("item", {}).get("status")]
                self.assertEqual(item["evidence"], text)

    def test_every_call_in_a_batch_keeps_room_for_a_short_result(self):
        (self.project / "recipe").write_text(("x" * 60 + "\n") * 300)
        calls = [read({"path": "recipe"}, n) for n in range(3)]
        self.invoke(stream(frame(tool_calls=calls), end(prompt_eval_count=26000, eval_count=0)),
                    stream(frame("OK"), end()), success=True)
        texts = self.results()
        self.assertEqual(len(texts), 3)
        self.assertTrue(all("ask again with start=" in text for text in texts))

    def test_missing_or_shrunken_counts_use_the_running_estimate(self):
        (self.project / "recipe").write_text(("x" * 60 + "\n") * 300)
        call = [read({"path": "recipe"})]
        small = stream(frame(tool_calls=call), end(prompt_eval_count=10, eval_count=5))
        high = end(prompt_eval_count=22000, eval_count=0)
        # A count below the last one (a cached prompt, say) must not hand the room back.
        for later in (small, stream(frame(tool_calls=call), end())):
            self.invoke(stream(frame(tool_calls=call), high), later, stream(frame("OK"), end()), success=True)
            first, second = self.results()
            self.assertIn("ask again with start=", second)
            self.assertLess(len(second), len(first))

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
