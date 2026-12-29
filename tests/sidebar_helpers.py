"""Made-up chats and jobs on disk, for tests of the lists: no tool is called for them, not even a pretend one."""
import json
import subprocess
import time
from datetime import datetime, timezone

HOUR = 3600


class Made:
    """For an AppTest: writes chats and runs the way baton saves them, `ago` seconds old. Make them before the app opens; it reads chats once."""
    asleep = None  # what stands in for the baton of a job that runs

    def tearDown(self):
        for path in self.home.glob("runs/*/state.json"):  # none of these has a worker to stop
            state = json.loads(path.read_text())
            if self.asleep and state.get("pid") == self.asleep.pid:
                path.write_text(json.dumps(dict(state, status="stopped")))
        if self.asleep:
            self.asleep.kill()
            self.asleep.wait()
        super().tearDown()

    def make_run(self, run_id, task, status="done", ago=HOUR, title="", project=None, **more):
        if status == "running" and not self.asleep:
            self.asleep = subprocess.Popen(["sleep", "600"])
        at = time.time() - ago
        began, ended = (datetime.fromtimestamp(t).isoformat(timespec="seconds") for t in (at - 240, at))
        attempt = {"n": 1, "plan": "first", "tool": "claude", "model": "sonnet", "effort": "medium", "model_id": None, "started": began, "ended": None if status == "running" else ended,
                   "session": "s", "tokens": {"input": 0, "output": 0, "cached": 0}, "files": [], "tests": [], "messages": ["Done."], "said_at": [at], "errors": [], "blocked": [],
                   "actions": [], "not_run": [], "outcome": None if status == "running" else status, "detail": ""}
        state = {"id": run_id, "project": str(project or self.project.resolve()), "task": task, "route": "feature", "reason": "", "plan_text": "", "status": status,
                 "pid": self.asleep.pid if status == "running" else 0, "started": began, "updated": ended, "created": at - 240, "current": "first", "sessions": {}, "out": [], "failed_checks": {},
                 "attempts": [attempt], "limits": [], "warnings": [], "decision": None, "message": "", "tasks": {"title": title, "list": []}}
        folder = self.home / "runs" / run_id
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(json.dumps(dict(state, **more)))
        return run_id

    def make_chat(self, chat_id, title, ago=HOUR, says=(), jobs=(), project=None, **more):
        """says: (kind, text) or (kind, {fields}). jobs: ids of runs that were made already."""
        at, messages, reported = time.time() - ago, [], {}
        for job in jobs:
            s = json.loads((self.home / "runs" / job / "state.json").read_text())
            reported[job] = f"{s['status']} {s['updated']} {len(s['attempts'])}"  # so the app has nothing to add to the chat
            says = [*says, ("job", {"job": job, "task": s["task"], "touches": [], "flags": ["--secret-flag"], "starting": False})]
        for n, (kind, what) in enumerate(says, 1):
            own = {"you": {"direct": False}, "chat": {"model": "sonnet medium", "by": "secret-session"}, "note": {"tell": "secret-tell"}}.get(kind, {})
            messages.append(dict(own, id=f"m{n}", n=n, kind=kind, at=at + n / 1000, **(what if isinstance(what, dict) else {"text": what})))
        chat = {"id": chat_id, "project": str(project or self.project.resolve()), "title": title, "created": at, "updated": at, "count": len(messages), "messages": messages,
                "sessions": {}, "reported": reported, "busy": None, "first_back": 0, "keep": False}
        folder = self.home / "chats"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{chat_id}.json").write_text(json.dumps(dict(chat, **more)))
        return chat_id

    def make_usage(self, claude=(42, 61), codex=(18, 83)):
        """How much of each plan is used, (5-hour, weekly) in percent, saved where the tools leave it."""
        now = time.time()
        ends = (now + 2 * HOUR, now + 60 * HOUR)
        folder = self.home / "app"
        folder.mkdir(parents=True, exist_ok=True)
        windows = {name: {"utilization": used / 100, "resetsAt": end} for name, used, end in zip(("five_hour", "seven_day"), claude, ends)}
        (folder / "claude-usage.json").write_text(json.dumps({"at": now - 60, "info": {"unifiedWindows": windows}}))
        folder = self.tmp / "user" / ".codex" / "sessions" / "2026" / "01" / "01"
        folder.mkdir(parents=True, exist_ok=True)
        limits = {name: {"window_minutes": minutes, "used_percent": used, "resets_at": end} for name, minutes, used, end in zip(("primary", "secondary"), (300, 10080), codex, ends)}
        (folder / "rollout-made-up.jsonl").write_text(json.dumps({"timestamp": datetime.fromtimestamp(now - 60, timezone.utc).isoformat(), "payload": {"rate_limits": limits}}) + "\n")
