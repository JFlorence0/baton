"""A running `baton app` for tests, on a port of its own, and a small client that behaves like its page."""
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from unittest import mock

from helpers import ROOT, BatonTest

sys.path.insert(0, str(ROOT))
from baton import signin  # noqa: E402


def wait_for(check, seconds=15, what="it"):
    until = time.time() + seconds
    while time.time() < until:
        got = check()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(f"waited {seconds}s for {what}")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class AppTest(BatonTest):
    fixed = "0"  # the app's port; 0 is any
    keep = False  # whether new chats keep going. Off is how chats worked before, and what most tests are about; test_onward.py has it on

    def setUp(self):
        super().setUp()
        self.opened = self.tmp / "opened.txt"
        self.browser = self.tmp / "browser"
        self.browser.write_text(f"#!/bin/sh\necho \"$1\" >> '{self.opened}'\n")
        self.browser.chmod(0o755)
        self.played = self.tmp / "played.txt"  # what the pretend player was asked to play: no test makes a sound
        self.player = self.tmp / "player"
        self.player.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.played}'\n")
        self.player.chmod(0o755)
        self.app = None

    def tearDown(self):
        self.close_app()
        for folder in self.runs():  # nothing a test started outlives it
            state = json.loads((folder / "state.json").read_text())
            if state["status"] == "running":
                self.baton("stop", state["id"], cwd=state["project"])
        super().tearDown()

    def app_env(self):
        return {"BROWSER": str(self.browser), "BATON_APP_PORT": str(self.fixed), "BATON_PLAYER": str(self.player)}

    def open_app(self, cwd=None):
        self.app = self.baton("app", wait=False, env=self.app_env(), cwd=cwd)
        first = self.app.stdout.readline()
        self.signed_in(first)
        return first

    def signed_in(self, first):
        """Sign this client in to the app that printed this line."""
        found = re.search(r"http://(127\.0\.0\.1:(\d+))/", first)
        self.assertTrue(found, first)
        self.host, self.port = found.group(1), int(found.group(2))
        self.cookie = self.ask("GET", f"/?code={self.sign_in_code()}", secret=False)[1]["Set-Cookie"].split(";")[0]

    def tries(self, cookie=None):
        """What the app says to a browser with this cookie: 200 or 403."""
        return self.ask("GET", "/api/state", secret=False, headers={"Cookie": cookie or self.cookie})[0]

    def sign_in_code(self):
        """A sign-in code, made the way `baton app` makes one."""
        with mock.patch.dict(os.environ, BATON_HOME=str(self.home)):
            return signin.new_code()

    def link(self, where=""):
        """An address that signs a browser in, once."""
        return f"http://{self.host}/?code={self.sign_in_code()}" + (f"#{where}" if where else "")

    def close_app(self, how=signal.SIGINT):
        if self.app and self.app.poll() is None:
            self.app.send_signal(how)
            try:
                self.app.wait(15)
            except subprocess.TimeoutExpired:
                self.app.kill()
                raise
        if self.app:
            self.app.stdout.close()
            self.app = None

    def ask(self, method, path, body=None, secret=True, headers=None):
        """One raw request: (status, headers, text). headers replace the ones the page would send; None drops one."""
        send = {"Host": self.host}
        if secret:
            send["Cookie"] = self.cookie
        if method == "POST":
            send.update({"Origin": f"http://{self.host}", "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
        send.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
            for k, v in dict({"Content-Length": str(len(data))} if method == "POST" else {}, **send).items():
                if v is not None:
                    c.putheader(k, v)
            c.endheaders(data)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode(errors="replace")
        finally:
            c.close()

    def get(self, what, want=200):
        status, _, text = self.ask("GET", "/api/" + what)
        self.assertEqual(status, want, text)
        return json.loads(text)

    def post(self, what, want=200, project=None, **body):
        body["project"] = project or str(self.project.resolve())
        if what == "chat/send":
            body.setdefault("keep", self.keep)
        status, _, text = self.ask("POST", "/api/" + what, body)
        self.assertEqual(status, want, text)
        return json.loads(text)

    def other_project(self, name="planner"):
        folder = self.tmp / name
        folder.mkdir()
        (folder / ".baton.json").write_text((self.project / ".baton.json").read_text())
        return folder

    def start_outside(self, task="feature: add a timer to each step", cwd=None):
        """A background run as VS Code's chat would start it. Returns its id once its worker is going."""
        _, out = self.baton("run", "--background", task, cwd=cwd)
        run_id = re.search(r"started (\S+) in", out).group(1)
        wait_for(lambda: (self.home / "runs" / run_id / "events.jsonl").exists(), what="the run to start")
        return run_id

    def saved(self, run_id):
        return json.loads((self.home / "runs" / run_id / "state.json").read_text())

    def ended(self, run_id):
        return wait_for(lambda: self.saved(run_id)["status"] != "running" and self.saved(run_id), what=f"{run_id} to end")
