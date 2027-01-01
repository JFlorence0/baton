"""Shared test setup: a throwaway project, the fake tools, and a way to run baton."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from baton import config

os.environ.pop("BATON_LOCAL_MODEL", None)
os.environ["BATON_LOCAL_CHECK"] = os.devnull  # the startup check answers "no problem" and never asks the real Ollama
_DEFAULTS = json.loads(config.EXAMPLE.read_text())
LOCAL = config.local_plan(_DEFAULTS)
LOCAL_MODEL = config.local_model(_DEFAULTS)["name"]
OLD_MODEL = "old-local:27b"
OTHER_MODEL = "another-local:8b"
FAKES = ROOT / "tests" / "fakes"
BATON = ROOT / "bin" / "baton"

# Routes like a real project's, so the tests exercise stop-backups and escalation too.
PROJECT_CONFIG = {
    "routes": {
        "hard":    {"use_for": "sync, auth, payments, hard bugs", "first": "opus high", "backup": "gpt-6.3-astra high", "cost": 5},
        "art":     {"use_for": "new illustrations in one style", "first": "opus medium", "backup": "stop", "cost": 4},
        "feature": {"use_for": "features", "first": "sonnet medium", "backup": "gpt-6.2-sol medium", "cost": 3, "escalate": "opus medium"},
        "small":   {"use_for": "scoped fixes, tests", "first": "gpt-6.2-sol medium", "backup": "sonnet low", "cost": 2},
        "bulk":    {"use_for": "renames, bulk edits", "first": "gpt-6-luna medium", "backup": "haiku medium", "cost": 1},
    },
    "refuse": [{"name": "recipe photos", "pattern": "publish\\w*.{0,20}photos?", "command": "cd app && npm run photos:publish"}],
    "review": {"on": False},  # the review tests turn it on
}


class BatonTest(unittest.TestCase):
    launcher = BATON  # a test that changes baton's code runs a copy of it

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.project = self.tmp / "project"
        self.project.mkdir()
        (self.project / ".git").mkdir()
        (self.project / ".baton.json").write_text(json.dumps(PROJECT_CONFIG))
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        self.home = self.tmp / "home"

    def scenario(self, **steps):
        (self.fake / "scenario.json").write_text(json.dumps(steps))

    def env(self):
        env = dict(os.environ)
        for inherited in ("BATON_WORKER", "BATON_RUN_ID", "BATON_JOB", "BATON_LOCAL_MODEL"):  # isolate test configuration
            env.pop(inherited, None)
        env.update(BATON_CLAUDE=str(FAKES / "claude"), BATON_CODEX=str(FAKES / "codex"),
                   BATON_GROK=str(FAKES / "grok"), BATON_GROK_WAIT="0.1",
                   FAKE_DIR=str(self.fake), BATON_HOME=str(self.home), HOME=str(self.tmp / "user"),
                   BATON_LAUNCHCTL="/usr/bin/false",  # never this Mac's real launchd
                   BATON_LOCAL_CHECK=str(self.fake / "local_check"),  # nor its Ollama. A test writes the problem to find in this file
                   CODEX_HOME=str(self.tmp / "user" / ".codex"),
                   ANTHROPIC_API_KEY="sk-test", ANTHROPIC_AUTH_TOKEN="t", OPENAI_API_KEY="sk-test", CODEX_API_KEY="c")
        return env

    def baton(self, *args, wait=True, env=None, stdin=None, cwd=None):
        cmd = [sys.executable, str(self.launcher), *args]  # the Python running the tests runs baton too
        full_env = dict(self.env(), **(env or {}))
        if not wait:
            return subprocess.Popen(cmd, cwd=cwd or self.project, env=full_env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True)
        p = subprocess.run(cmd, cwd=cwd or self.project, env=full_env, input=stdin,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def shell(self, script):
        """Run a script through sh, the way a chat runs a command. `baton` in it means this checkout."""
        env = dict(self.env(), PATH=f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}")
        (self.tmp / "bin").mkdir(exist_ok=True)
        launcher = self.tmp / "bin" / "baton"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{BATON}" "$@"\n')
        launcher.chmod(0o755)
        p = subprocess.run(["sh", "-c", script], cwd=self.project, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def runs(self):
        folder = self.home / "runs"
        return sorted(folder.iterdir(), key=lambda d: json.loads((d / "state.json").read_text())["created"]) \
            if folder.exists() else []

    def state(self, i=-1):
        return json.loads((self.runs()[i] / "state.json").read_text())

    def set_config(self, **changes):
        cfg = json.loads((self.project / ".baton.json").read_text())
        cfg.update(changes)
        (self.project / ".baton.json").write_text(json.dumps(cfg))

    def calls(self, tool=None):
        log = self.fake / "calls.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if tool is None or r["tool"] == tool]
