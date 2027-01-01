"""Opt in with python3 -m unittest discover -s tests -p live_ollama.py."""
import functools
import http.client
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app_helpers import AppTest, wait_for
from helpers import LOCAL_MODEL, ROOT
from baton import config, ollama

MODEL = LOCAL_MODEL
LOCAL = f"ollama:{MODEL} default"
FILE = "LOCAL_PROBE.txt"
TASK = (f"Use read_file once on {FILE}, then report its exact contents in your final answer. "
        "Change no project files. No tests are needed. Do not use run_command.")
CONFIG = {
    "routes": {"local": {"use_for": "Local verification", "first": LOCAL,
                         "backup": "stop", "cost": 1, "balance": "no"}},
    "default_route": "local",
    "sensitive_route": "local",
    "balance": {"on": False},
    "review": {"on": False},
    "chat": {"first": LOCAL, "backup": LOCAL},
}


def loaded(model=MODEL):
    """What `ollama ps` shows for the model: its context size and how much of it is on the GPU."""
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=10)
    try:
        conn.request("GET", "/api/ps")
        response = conn.getresponse()
        if response.status != 200:
            return f"{model}: /api/ps answered HTTP {response.status}"
        running = json.loads(response.read()).get("models") or []
    finally:
        conn.close()
    for row in running:
        if model in (row.get("name"), row.get("model")):
            size, vram = row.get("size"), row.get("size_vram")
            share = f"{vram / size:.0%}" if size and vram is not None else "unknown"
            return f"{model}: context size {row.get('context_length', 'unknown')}, GPU share {share}"
    return f"{model}: not loaded, so /api/ps has no context size or GPU share"


def observe(trace):
    """Observe the unchanged native transport in the runner subprocess."""
    def record(**row):
        with Path(trace).open("a") as log:
            print(json.dumps(row), file=log)

    def send(event):
        record(event=event)
        ollama.emit(event)

    request = ollama.request

    @contextmanager
    def observed(settings, path, body):
        with request(settings, path, body) as (response, peer):
            data = json.loads(body)
            messages = data.get("messages", [])
            settings_fields = {key: data[key] for key in ("think", "options") if key in data}
            record(request={"path": path, "peer": peer, "model": data["model"],
                            "stream": data.get("stream"),
                            "user": [m["content"] for m in messages if m["role"] == "user"],
                            "exchange": [m for m in messages
                                         if m["role"] == "tool" or m.get("tool_calls")],
                            **settings_fields})
            yield response, peer

    ollama.request = observed
    ollama.run = functools.partial(ollama.run, send=send)
    sys.argv[1:2] = []
    return ollama.main()


def verify_turn(test, rows, token, settings, *, read):
    requests = [r["request"] for r in rows if "request" in r]
    events = [r["event"] for r in rows if "event" in r]
    streams = [e for e in events if e["type"] == "ollama.response"]
    test.assertEqual([r["path"] for r in requests], ["/api/show"] + ["/api/chat"] * len(streams))
    test.assertGreaterEqual(len(streams), 2 if read else 1)
    for request in requests:
        test.assertEqual(request["peer"], ["127.0.0.1", 11434])
        test.assertEqual(request["model"], MODEL)
    for request, event in zip(requests[1:], streams, strict=True):
        test.assertIs(request["stream"], True)
        test.assertEqual(request["options"], {"num_ctx": settings["context"], "num_predict": ollama.OUTPUT})
        thinking = settings["thinking"]
        if thinking is None:
            test.assertNotIn("think", request)
        else:
            test.assertIn("think", request)
            test.assertEqual(request["think"], thinking)
        test.assertEqual((event["host"], event["port"], event["path"], event["model"]),
                         ("127.0.0.1", 11434, "/api/chat", MODEL))
        test.assertIs(event["done"], True)
        test.assertEqual(event["done_reason"], "stop")
    test.assertGreater(streams[-1]["frames"], 1)
    test.assertEqual(events[-1]["type"], "turn.completed")
    test.assertEqual(events[-2]["item"]["type"], "agent_message")
    test.assertIn(token, events[-2]["item"]["text"])
    if read:
        test.assertNotIn(token, "\n".join(requests[1]["user"]))
        test.assertEqual(requests[1]["exchange"], [])
        calls = {e["item"]["id"] for e in events if e["type"] == "item.started"
                 and e["item"].get("tool") == "read_file"
                 and e["item"]["arguments"].get("path") == FILE}
        test.assertTrue(any(e["type"] == "item.completed" and e["item"].get("id") in calls
                            and e["item"]["status"] == "completed" and e["item"]["path"] == FILE
                            for e in events), "no successful read_file call for the probe")
        expected = {"role": "tool", "tool_name": "read_file", "content": f"1\t{token}"}
        # The native protocol pairs results by name, following the assistant's call batch.
        for request in requests[2:]:
            batch = []
            for message in request["exchange"]:
                if message["role"] == "assistant":
                    batch = message["tool_calls"]
                elif message == expected and any(
                    call["function"]["name"] == "read_file"
                    and call["function"]["arguments"].get("path") == FILE for call in batch
                ):
                    return streams
        test.fail("no continuation sent the assistant's read_file call and its real result")
    else:
        test.assertTrue(any(token in message for message in requests[1]["user"]),
                        "the initial follow-up request didn't include the earlier answer")
    return streams


class LiveOllama(AppTest):
    def env(self):
        env = super().env()
        isolated = {key: env[key] for key in ("BATON_HOME", "HOME", "BATON_LAUNCHCTL", "CODEX_HOME")}
        unavailable = str(self.tmp / "unavailable")
        return dict(isolated, PATH=os.defpath, BATON_CLAUDE=unavailable,
                    BATON_CODEX=unavailable, BATON_GROK=unavailable)

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.trace = self.tmp / "ollama.jsonl"
        self.addCleanup(self.report_pending_tools)
        self.cloud = self.tmp / "cloud.log"
        (self.project / ".git").rmdir()
        self.project = self.project.resolve()
        (self.project / ".baton.json").write_text(json.dumps(CONFIG))
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.settings = config.local_settings(config.load(self.project), MODEL)
        self.token = secrets.token_hex(12)
        (self.project / FILE).write_text(self.token)
        self.launcher = self.tmp / "launch.py"
        self.launcher.write_text(f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from baton import cli, tools

def cloud(tool, *args, **kwargs):
    with Path({str(self.cloud)!r}).open("a") as log:
        print(tool, file=log)
    raise tools.ToolMissing("cloud executable disabled by isolated smoke test")

def observed(*args, **kwargs):
    cmd = original(*args, **kwargs)
    cmd[2:3] = [{str(Path(__file__).resolve())!r}, {str(self.trace)!r}]
    return cmd

original = tools.ollama_command
tools.ollama_command = observed
tools.binary = cloud
sys.exit(cli.main())
""")

    def snapshot(self):
        return {p.relative_to(self.project): (p.lstat().st_mode, p.lstat().st_mtime_ns,
                p.read_bytes() if p.is_file() and not p.is_symlink() else None)
                for p in self.project.rglob("*")}

    def report_pending_tools(self):
        # Verified turns remove their trace. A worker or chat can fail before evidence() runs.
        if not self.trace.exists():
            return
        for line in self.trace.read_text().splitlines():
            try:
                item = json.loads(line).get("event", {}).get("item", {})
            except json.JSONDecodeError:  # interrupted write
                continue
            if item.get("type") == "mcp_tool_call":
                detail = json.dumps(item["arguments"]) if "arguments" in item else item["status"]
                print("Ollama tool", item["id"], item["tool"], detail, file=sys.stderr)

    def evidence(self, label, *, read):
        rows = [json.loads(line) for line in self.trace.read_text().splitlines()]
        streams = verify_turn(self, rows, self.token, self.settings, read=read)
        print(f"{label}: {json.dumps(streams)}")
        self.trace.unlink()
        return streams

    def say(self, prompt, **body):
        chat = self.post("chat/send", text=prompt, **body)["chat"]

        def finished():
            state = self.get(f"chat?id={chat}")
            return state if not state["busy"] else None

        state = wait_for(finished, seconds=310, what="the page chat reply")
        reply = state["messages"][-1]
        self.assertEqual(reply["kind"], "chat", state)
        self.assertEqual(reply["model"], LOCAL)
        self.assertIn(self.token, reply["text"])
        return chat

    def test_worker_and_page_chat(self):
        before = self.snapshot()
        self.addCleanup(lambda: self.assertFalse(self.cloud.exists(),
                        self.cloud.read_text() if self.cloud.exists() else ""))
        self.addCleanup(lambda: self.assertEqual(self.snapshot(), before))
        worker = self.baton("run", "--route", "local", "--no-balance", TASK, wait=False)
        with worker:
            try:
                out, _ = worker.communicate(timeout=310)
            except subprocess.TimeoutExpired:
                worker.send_signal(signal.SIGINT)
                try:
                    worker.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()
                raise
        self.assertEqual(worker.returncode, 0, out)
        self.assertIn(self.token, out)
        state = self.state()
        self.assertEqual(state["status"], "done")
        [attempt] = state["attempts"]
        self.assertEqual((attempt["tool"], attempt["model_id"], attempt["files"]), ("ollama", MODEL, []))
        code, shown = self.baton("show", state["id"])
        self.assertEqual(code, 0, shown)
        self.assertIn(f"Ollama reported {MODEL}", shown)
        self.assertIn("127.0.0.1:11434/api/chat", shown)
        self.assertIn(self.token, shown)
        streams = self.evidence("worker", read=True)
        print(loaded())  # while the worker's turn still has it loaded
        self.assertEqual(attempt["responses"], streams)
        self.assertIn(f"{len(streams)} completed stream(s)", shown)
        self.assertEqual(self.snapshot(), before)

        self.open_app()
        chat = self.say(f"Use read_file to read {FILE}. Tell me its contents and do not start a job.")
        self.evidence("page chat", read=True)
        self.say("What exact value did you just report? Repeat it from this conversation.", chat=chat)
        self.evidence("page chat follow-up", read=False)
        self.assertEqual(len(self.runs()), 1)


if __name__ == "__main__":
    sys.exit(observe(sys.argv[1]))
