"""Harmless interactive commands in disposable folders. Exercise the handlers without a server."""
import io
import json
import os
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from baton import app, jobs, keeper, shells


class ProjectShell(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.a, self.b = [str(root / name) for name in ("apple pie", "bread")]
        for folder in (self.a, self.b):
            Path(folder).mkdir()
        self.site = site = app.App.__new__(app.App)
        site.lock, site.gate = threading.RLock(), threading.Lock()
        site.closing, site.doing, site.moved = False, 0, threading.Event()
        site.watch = mock.Mock()
        site.watch.runs.return_value = []
        site.settings = dict(project=self.a, added=[self.a, self.b], picked=[self.a, self.b])
        site.settings_file = root / "settings.json"
        site.shells = shells.Sessions()
        for patch in (mock.patch.dict(os.environ, BATON_WORKER=""),
                      mock.patch.object(keeper, "environment", return_value=dict(
                          HOME=str(root), SHELL="/bin/sh", PATH="/usr/bin:/bin", LANG="en_US.UTF-8"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(site.close_shells)

    def post(self, route, status=200, signed=True, origin="http://127.0.0.1:8377", **fields):
        data = json.dumps(dict({"project": self.site.project}, **fields)).encode()
        h = app.Handler.__new__(app.Handler)
        h.server = SimpleNamespace(host="127.0.0.1:8377", cookie="test", app=self.site)
        h.headers = Message()
        h.headers["Host"] = h.server.host
        h.headers["Origin"] = origin
        h.headers["Content-Type"] = "application/json"
        h.headers["Content-Length"] = str(len(data))
        if signed:
            h.headers["Cookie"] = "test=valid"
        h.path, h.rfile, h.wfile = "/api/" + route, io.BytesIO(data), io.BytesIO()
        h.request_version = h.protocol_version = "HTTP/1.1"
        with mock.patch.object(app.signin, "fits", return_value=True), mock.patch.object(h, "log_request"):
            h.do_POST()
        head, body = h.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(head.split()[1]), status, body)
        return json.loads(body) if status == 200 else None

    def start(self):
        self.key = self.post("shell/open", rows=22, cols=100)["id"]
        return self.site.shells.active[self.key]

    def until(self, wanted, data="", **size):
        text = ""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            reply = self.post("shell/exchange", id=self.key, input=data, **size)
            data, size = "", {}
            text += reply["output"]
            if reply["ended"] or (wanted and wanted in text):
                self.assertEqual(reply["ended"], wanted is None, text)
                return text
            time.sleep(0.02)
        self.fail(f"Waiting for {wanted!r}, got {text!r}")

    def test_signed_in_same_origin_current_project_only(self):
        for route in ("open", "test", "exchange", "close"):
            path = "shell/" + route
            self.post(path, 403, signed=False)
            self.post(path, 403, origin="http://other.test")
            self.post(path, 400, project=self.b)
            self.assertNotIn("api/" + path, app.App.READS)
        self.post("shell/open", 400, rows=10, cols=40, command="pwd")
        self.post("shell/open", 400, rows=True, cols=40)
        with mock.patch.dict(os.environ, BATON_WORKER="1"):
            self.post("shell/open", 400, rows=10, cols=40)
            self.post("shell/test", 400, rows=10, cols=40, command="pwd")
        self.assertFalse(self.site.shells.active)

    def test_test_terminal_accepts_only_one_line_as_a_process_argument(self):
        for command in (None, "", " \u00a0 ", "echo\nnext", "echo\rnext", "echo\x1b", "echo\t", "echo\x85", "echo\u2028", "é" * 8001):
            with self.subTest(command=repr(command[:20]) if isinstance(command, str) else command):
                self.post("shell/test", 400, rows=10, cols=40, command=command)
        self.assertFalse(self.site.shells.active)

        command = "  printf  '%s' \"a b\" | grep 'a b'  "
        with mock.patch.object(shells.subprocess, "Popen") as spawn:
            key = self.post("shell/test", rows=10, cols=40, command=command)["id"]
            session = self.site.shells.active.pop(key)
            self.addCleanup(os.close, session.fd)
        args, options = spawn.call_args
        self.assertEqual(args[0][-2:], [shells.LOGIN, command])
        self.assertEqual(options["cwd"], self.a)
        self.assertEqual(session.pending, b"")

    def test_folder_tty_read_resize_interrupt_and_exit(self):
        shell = self.start()
        text = self.until("22 100", "pwd -P; test -t 0 && test -t 1 && test -t 2 && stty size\r")
        self.assertIn(self.a, text)
        self.until("17 53", "stty size\r", rows=17, cols=53)
        self.until("ready>", "printf 'ready%s' '>'; read answer; echo \"heard-$answer\"\r")
        self.until("heard-pear", "pear\r")
        self.until("waiting>", "printf 'waiting%s' '>'; sleep 30\r")
        self.until("back-again", "\x03echo back-'again'\r")
        self.assertIn("last-line", self.until(None, "echo last-'line'; exit\r"))
        self.assertClosed(shell)

    def assertClosed(self, shell):
        self.assertNotIn(self.key, self.site.shells.active)
        self.assertIsNotNone(shell.proc.returncode)
        with self.assertRaises(OSError):
            os.fstat(shell.fd)

    def test_multibyte_output_split_across_polls_and_drained_on_exit(self):
        shell = self.start()
        self.until("begin>", "stty -echo; printf 'begin%s' '>'\r")
        command = "awk 'BEGIN {for(i=0;i<17000;i++)printf \"\\342\\230\\203\"}'; exit\r"
        text = self.until(None, command)
        self.assertIn("☃" * 17000, text)
        self.assertClosed(shell)

    def test_change_project_back_again_and_unpick(self):
        old = self.start()
        self.until(self.a, "pwd -P\r")
        self.post("project", path=self.b)
        self.assertClosed(old)
        self.post("shell/exchange", 400, project=self.a, id=self.key, input="echo stale\r")
        self.post("shell/exchange", 400, project=self.b, id=self.key, input="echo stale\r")
        key = self.key
        new = self.start()
        self.until(self.b, "pwd -P\r")
        self.post("project/pick", path=self.b, on=False)
        self.assertClosed(new)
        self.assertEqual(self.site.project, self.a)
        self.post("shell/exchange", 400, id=key, input="echo stale\r")

    def test_close_with_foreground_job_and_expiry_of_another_tab(self):
        one = self.start()
        first = self.key
        two = self.start()
        self.until("asleep>", "printf 'asleep%s' '>'; sleep 30\r")
        family = keeper.Family(two.proc.pid, child=two.proc)
        children = [(pid, start) for pid, start in family.look().items() if pid != two.proc.pid]
        self.assertTrue(children)
        self.post("shell/close", id=self.key)
        self.assertClosed(two)
        for pid, start in children:
            end = time.monotonic() + 2
            while jobs.terminal_start(pid) == start and time.monotonic() < end:
                time.sleep(0.02)
            self.assertNotEqual(jobs.terminal_start(pid), start)
        self.key = first
        self.until(self.a, "pwd -P\r")
        one.contact -= shells.CONTACT + 1
        self.site.shells.clean()
        self.assertClosed(one)

    def test_close_while_opening_and_invalid_input(self):
        shell = self.start()
        self.post("shell/exchange", 400, id=[], input="x")
        self.post("shell/exchange", 400, id=self.key, input={})
        self.post("shell/exchange", 400, id=self.key, input="x" * 65537)
        self.post("shell/exchange", 400, id=self.key, rows=0, cols=80)
        self.site.close_shells()
        self.assertClosed(shell)
        self.post("shell/open", 400, rows=24, cols=80)
