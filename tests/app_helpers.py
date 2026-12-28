"""A running `baton app` for tests, on a port of its own, and a small client that behaves like its page."""
import http.client
import json
import re
import signal
import subprocess
import time

from helpers import BatonTest


def wait_for(check, seconds=15, what="it"):
    until = time.time() + seconds
    while time.time() < until:
        got = check()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(f"waited {seconds}s for {what}")


class AppTest(BatonTest):
    def setUp(self):
        super().setUp()
        self.opened = self.tmp / "opened.txt"
        self.browser = self.tmp / "browser"
        self.browser.write_text(f"#!/bin/sh\necho \"$1\" >> '{self.opened}'\n")
        self.browser.chmod(0o755)
        self.app = None

    def tearDown(self):
        self.close_app()
        for folder in self.runs():  # nothing a test started outlives it
            state = json.loads((folder / "state.json").read_text())
            if state["status"] == "running":
                self.baton("stop", state["id"], cwd=state["project"])
        super().tearDown()

    def app_env(self):
        return {"BROWSER": str(self.browser), "BATON_APP_PORT": "0"}

    def open_app(self, cwd=None):
        self.app = self.baton("app", wait=False, env=self.app_env(), cwd=cwd)
        first = self.app.stdout.readline()
        found = re.search(r"http://(127\.0\.0\.1:(\d+))/\?key=(\S+)", first)
        self.assertTrue(found, first)
        self.host, self.port, self.key = found.group(1), int(found.group(2)), found.group(3)
        self.cookie = self.ask("GET", f"/?key={self.key}", secret=False)[1]["Set-Cookie"].split(";")[0]
        return first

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
            data = json.dumps(body).encode() if body is not None else b""
            for k, v in dict({"Content-Length": str(len(data))} if method == "POST" else {}, **send).items():
                if v is not None:
                    c.putheader(k, v)
            c.endheaders(data)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode()
        finally:
            c.close()

    def get(self, what, want=200):
        status, _, text = self.ask("GET", "/api/" + what)
        self.assertEqual(status, want, text)
        return json.loads(text)

    def post(self, what, want=200, project=None, **body):
        body["project"] = project or str(self.project.resolve())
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
