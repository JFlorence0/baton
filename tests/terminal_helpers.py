"""Shared setup for tests that start saved commands through a running app. Nothing they start outlives its test."""
import json
import os
import signal
import sys

from app_helpers import AppTest, wait_for
from helpers import ROOT

sys.path.insert(0, str(ROOT))
from baton import jobs, keeper  # noqa: E402


class TerminalTest(AppTest):
    def setUp(self):
        super().setUp()
        self.user = self.tmp / "user"
        self.user.mkdir(exist_ok=True)
        (self.user / ".zshrc").write_text("export FROM_ZSHRC=yes\n")
        self.noted = {}  # every process seen, so that none outlives its test
        self.open_app()

    def tearDown(self):
        for folder in self.folders():
            self.note(folder)
            try:
                state = json.loads((folder / "state.json").read_text())
            except (OSError, ValueError):
                continue
            keeper.Family(state["group"], state["processes"]).stop(0)
        for pid, started in self.noted.items():
            if jobs.alive({"pid": pid, "started": started}):
                os.kill(pid, signal.SIGKILL)
        super().tearDown()

    def folders(self):
        every = self.home / "terminals"
        return list(every.iterdir()) if every.exists() else []

    def note(self, folder):
        try:
            state = json.loads((folder / "state.json").read_text())
        except (OSError, ValueError):
            return {}
        self.noted.update({p["pid"]: p["started"] for p in [*state["processes"], state["helper"]]})
        return state

    def save(self, name, command, was="", ready="", folder=None):
        self.post("commands/save", was=was, name=name, command=command, folder=folder or str(self.project.resolve()), ready=ready)

    def start(self, name, command=None, **more):
        if command is not None:
            self.save(name, command, **more)
        return self.post("terminals/start", name=name)["started"]

    def card(self, terminal):
        for folder in self.folders():
            self.note(folder)
        return next(t for t in self.get("terminals")["terminals"] if t["id"] == terminal)

    def until(self, terminal, line, seconds=15):
        def look():
            card = self.card(terminal)
            return card["line"] == line and card
        return wait_for(look, seconds, f'"{line}"')

    def printed(self, terminal, words):
        return wait_for(lambda: words in self.get(f"terminals/output?id={terminal}")["output"] and self.get(f"terminals/output?id={terminal}"), what=words)

    def state_of(self, terminal):
        return self.note(self.home / "terminals" / terminal)
