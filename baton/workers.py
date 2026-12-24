"""Run one attempt with one worker, read its events as they arrive, and say how it ended.

Outcomes: done, not_finished, checks_failed, needs_decision, limit, error, interrupted.
"""
import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import limits, runs, tools

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n\s*\1\b", re.S)
SHELL_TEST = re.compile(r"(^|[;&|(]|\b(?:if|while|then|do))\s*test\s+(!\s*)?-[a-zA-Z]\b")
DENIED = re.compile(r"permission for this tool use was denied|requested permissions to use|haven't granted", re.I)
BLOCKED = re.compile(r"operation not permitted|sandbox|read-only file system|permission denied|"
                     r"could not resolve host|network is unreachable", re.I)


def attempt(run, key, plan, prompt, session, cfg):
    project = Path(run.state["project"])
    att = {"n": len(run.state["attempts"]) + 1, "plan": key, "tool": plan["tool"], "model": plan["model"],
           "effort": plan["effort"], "model_id": None, "started": runs.now(), "session": session,
           "tokens": {"input": 0, "output": 0, "cached": 0}, "files": [], "tests": [], "messages": [],
           "errors": [], "blocked": [], "actions": [], "not_run": [], "outcome": None, "detail": ""}
    run.state["attempts"].append(att)
    run.save()
    events = (ClaudeEvents if plan["tool"] == "claude" else CodexEvents)(att, project, run.dir, cfg)
    (run.dir / f"attempt-{att['n']}.prompt.txt").write_text(prompt)
    stderr_path = run.dir / f"attempt-{att['n']}.stderr"
    cmd = tools.worker_command(plan, project, run.dir, cfg, session)
    with open(stderr_path, "w") as stderr:
        proc = subprocess.Popen(cmd, cwd=project, env=tools.clean_env(), stdin=subprocess.PIPE, umask=tools.USER_UMASK,
                                stdout=subprocess.PIPE, stderr=stderr, text=True)
        att["pid"] = proc.pid
        proc.stdin.write(prompt)
        proc.stdin.close()
        try:
            for line in proc.stdout:
                run.log_event(att["n"], line)
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    att["errors"].append(line.strip())  # a stray line on stdout is usually an error
                    continue
                if not isinstance(event, dict):
                    continue
                events.feed(event)
                if events.session:
                    run.state["sessions"][key] = att["session"] = events.session
                run.save()
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            att["outcome"], att["detail"] = "interrupted", "stopped with Ctrl-C"
            run.save()
            raise
    if plan["tool"] == "codex" and events.session:
        att["model_id"], att["confirmed_effort"] = codex_session_model(events.session)
    judge(att, code, stderr_path.read_text(), cfg)
    att["ended"] = runs.now()
    run.save()
    return att


def judge(att, exit_code, stderr, cfg):
    """Decide how the attempt ended. Limits are looked for only in error output, never in the model's text."""
    final = att["messages"][-1] if att["messages"] else ""
    error_text = "\n".join(att["errors"] + [stderr])
    # Tests the worker couldn't run here: never counted as passed, always listed for the user.
    said = [re.sub(r"^`(.*)`$", r"\1", v) for v in closing_lines(final, "NOT_RUN")]
    att["not_run"] = list(dict.fromkeys(said + [runs.plain(t["command"]) for t in att["tests"] if t.get("blocked")]))
    hit = limits.detect(att["tool"], error_text) if (exit_code or att["errors"]) else None
    if hit:
        att["outcome"], att["limit"] = "limit", hit
        return
    if "NEEDS_DECISION" in final:
        att["outcome"], att["detail"] = "needs_decision", final[final.index("NEEDS_DECISION"):].strip()
        return
    if exit_code != 0 or not final:
        last = (att["errors"] or [line for line in stderr.splitlines() if line.strip()] or [f"exit code {exit_code}"])[-1]
        att["outcome"], att["detail"] = "error", last[:300]
        return
    att["already_failing"] = closing_lines(final, "ALREADY_FAILING")
    att["run_yourself"] = closing_lines(final, "RUN_YOURSELF")
    att["outcome"], att["detail"] = checks(att, final)
    gave_up = re.findall(r"^[\s*_`]*RESULT:[\s*_`]*(finished|not[ _]finished)\b[\s*_`]*[:.,-]?[ \t]*(.*)$", final, re.M | re.I)
    if att["outcome"] == "done" and gave_up and gave_up[-1][0].lower() != "finished":
        att["outcome"], att["detail"] = "not_finished", gave_up[-1][1].strip()[:300] or "it didn't say why"


def checks(att, final):
    """Judge only the last test run or the final CHECKS line; a test that failed midway then passed is fine."""
    if re.search(r"^\s*CAUSE_NOT_FOUND\b", final, re.M):
        return "checks_failed", "the worker couldn't find the cause"
    said = re.findall(r"^\s*CHECKS:\s*(pass|fail|none)", final, re.M | re.I)
    if said:
        return ("checks_failed", "the worker reported CHECKS: fail") if said[-1].lower() == "fail" else ("done", "")
    ran = [t for t in att["tests"] if not t.get("blocked")]  # a test the sandbox stopped never ran
    if not ran:
        return "done", ""
    last = ran[-1]
    if not last["failed"]:
        return "done", ""
    if any(t["before_edits"] and t["failed"] and t["command"] == last["command"] for t in ran):
        att["already_failing"] = att.get("already_failing") or [last["command"] + " (failed before any edit)"]
        return "done", ""
    return "checks_failed", f"last test run failed: {last['command']}"


BOOKKEEPING = re.compile(r"^[ \t]*(RESULT|CHECKS|ALREADY_FAILING|RUN_YOURSELF|NOT_RUN):.*$\n?", re.M)


def answer_text(text):
    """The worker's final answer for a person: without the closing lines baton reads and reports itself."""
    return re.sub(r"\n{3,}", "\n\n", BOOKKEEPING.sub("", text or "")).strip()


def closing_lines(text, label):
    values = [v.strip() for v in re.findall(rf"^\s*{label}:\s*(.+)$", text, re.M)]
    return [v for v in values if not re.match(r"(none|n/a|-)?\s*(\(|$)", v, re.I)]


class Events:
    """Turns one tool's events into the same few facts: session, files, tests, messages, tokens, errors."""
    sandboxed = False  # Codex runs commands in a sandbox; Claude's commands are gated by permissions instead

    def __init__(self, att, project, run_dir, cfg):
        self.att, self.project, self.run_dir, self.session = att, project, str(run_dir), None
        self.test_pattern = re.compile(cfg["test_command_pattern"], re.I)
        self.expected = cfg.get("expected_claude_models", {})

    def touched(self, path):
        if path.startswith(self.run_dir):  # baton's own files, like the handoff note
            return
        path = os.path.relpath(path, self.project) if os.path.isabs(path) else path
        self.att["actions"].append({"t": time.time(), "edit": path})
        if path not in self.att["files"]:
            self.att["files"].append(path)

    def ran(self, command, failed, output):
        # Text inside heredocs is data (often the handoff note), not commands.
        visible = HEREDOC.sub("", runs.plain(command))
        checks_only = SHELL_TEST.sub(" ", visible)  # `test -e file` is a shell check, not a test run
        for path in shell_writes(visible):  # files changed by the shell leave no edit event
            self.touched(path if os.path.isabs(path) else os.path.join(self.project, path))
        self.att["actions"].append({"t": time.time(), "ran": visible.strip()[:160], "failed": bool(failed)})
        blocked = bool(failed and BLOCKED.search(output or ""))
        is_test = bool(self.test_pattern.search(checks_only))
        if is_test:
            test = {"command": command[:500], "failed": bool(failed),
                    "before_edits": not self.att["files"], "output_tail": (output or "")[-800:]}
            if blocked and self.sandboxed:
                test["blocked"] = True  # listed as not run, never as passed or failed
            self.att["tests"].append(test)
        if blocked and not (is_test and self.sandboxed):
            self.att["blocked"].append(f"sandbox blocked: {command[:200]}")


class ClaudeEvents(Events):
    def __init__(self, *a):
        super().__init__(*a)
        self.pending = {}

    def feed(self, e):
        kind = e.get("type")
        if kind == "system" and e.get("subtype") == "init":
            self.session = e.get("session_id")
            self.att["model_id"] = e.get("model")
            want = self.expected.get(self.att["model"])
            if want and e.get("model") and not e["model"].startswith(want):
                self.att["warning"] = (f"{self.att['model']} ran as {e['model']}, expected {want}. "
                                       "Update Claude Code (claude update).")
        elif kind == "rate_limit_event" and isinstance(e.get("rate_limit_info"), dict):
            # Claude Code's own plan-usage report. It doesn't say when it was made, so note when it arrived.
            self.att["plan_usage"] = {"at": time.time(), "info": e["rate_limit_info"]}
        elif kind == "assistant":
            for part in e.get("message", {}).get("content", []):
                if part.get("type") == "text" and part.get("text", "").strip():
                    (self.att["errors"] if e.get("error") else self.att["messages"]).append(part["text"])
                elif part.get("type") == "tool_use":
                    self.pending[part.get("id")] = (part.get("name"), part.get("input") or {})
        elif kind == "user":
            content = e.get("message", {}).get("content", [])
            for part in content if isinstance(content, list) else []:
                if part.get("type") != "tool_result":
                    continue
                name, args = self.pending.pop(part.get("tool_use_id"), (None, {}))
                failed = part.get("is_error", False)
                if name in EDIT_TOOLS and not failed:
                    self.touched(args.get("file_path") or args.get("notebook_path") or "?")
                elif name == "Bash":
                    output = as_text(part.get("content"))
                    if failed and DENIED.search(output):
                        continue  # never ran; listed from permission_denials instead
                    self.ran(args.get("command", ""), failed, output)
        elif kind == "result":
            usage = e.get("usage") or {}
            self.att["tokens"]["input"] += usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
            self.att["tokens"]["cached"] += usage.get("cache_read_input_tokens", 0)
            self.att["tokens"]["output"] += usage.get("output_tokens", 0)
            text = e.get("result") or ""
            if e.get("is_error") or e.get("subtype") != "success":
                self.att["errors"].append(text or e.get("subtype", "error"))
            elif text.strip() and (not self.att["messages"] or self.att["messages"][-1] != text):
                self.att["messages"].append(text)
            for d in e.get("permission_denials") or []:
                args = d.get("tool_input") or {}
                what = args.get("command") or args.get("file_path") or ""
                self.att["blocked"].append(f"permission denied: {d.get('tool_name')}({what[:150]})")


class CodexEvents(Events):
    sandboxed = True

    def feed(self, e):
        kind = e.get("type")
        if kind == "thread.started":
            self.session = e.get("thread_id")
        elif kind == "item.completed":
            item = e.get("item") or {}
            sort = item.get("type") or item.get("item_type")
            if sort == "agent_message" and item.get("text", "").strip():
                self.att["messages"].append(item["text"])
            elif sort == "command_execution":
                cmd = item.get("command")
                cmd = " ".join(cmd) if isinstance(cmd, list) else (cmd or "")
                failed = item.get("exit_code") not in (0, None) or item.get("status") == "failed"
                self.ran(cmd, failed, item.get("aggregated_output"))
            elif sort == "file_change" and item.get("status", "completed") == "completed":
                for change in item.get("changes") or []:
                    self.touched(change.get("path", "?"))
            elif sort == "error":
                self.att["errors"].append(item.get("message", ""))
        elif kind == "turn.completed":
            usage = e.get("usage") or {}
            cached = usage.get("cached_input_tokens", 0)
            self.att["tokens"]["input"] += usage.get("input_tokens", 0) - cached
            self.att["tokens"]["cached"] += cached
            self.att["tokens"]["output"] += usage.get("output_tokens", 0)
        elif kind == "turn.failed":
            self.att["errors"].append((e.get("error") or {}).get("message", "turn failed"))
        elif kind == "error":
            self.att["errors"].append(e.get("message", ""))


WRITES = [re.compile(p) for p in (
    r"(?<![0-9&<>=-])>>?(?!=)\s*['\"]?([^\s'\";&|<>()=]+)",      # > file, >> file
    r"\btee\s+(?:-a\s+)?['\"]?([^\s'\";&|<>()]+)",          # tee file
    r"\bsed\s+-i(?:\s*''|\s+\S*)?\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s+([^\s;&|<>()]+)",  # sed -i '...' file
    r"\b(?:cp|mv)\s+(?:-\w+\s+)*\S+\s+([^\s;&|<>()]+)",       # cp/mv src dest
    r"\b(?:touch|rm)\s+(?:-\w+\s+)*([^\s;&|<>()]+)",          # touch file, rm file
)]


QUOTED = re.compile(r"""(>\s*|\s)?('[^']*'|"(?:[^"\\]|\\.)*")""")


def shell_writes(command):
    # A > inside quotes is text (an awk comparison, a search for "<b>x"), unless the quotes are the file name.
    bare = QUOTED.sub(lambda m: m.group(0) if (m.group(1) or "").startswith(">") else (m.group(1) or "") + "''", command)
    found = [m.group(1) for i, pattern in enumerate(WRITES) for m in pattern.finditer(command if i else bare)]
    return [f for f in found if not f.startswith(("/dev/", "&", "-"))]


def as_text(content):
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    return content or ""


def codex_session_model(thread_id):
    """Codex's events don't name the model, but its saved session does. Returns (model, effort)."""
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    for path in glob.glob(f"{codex_home}/sessions/*/*/*/rollout-*{thread_id}.jsonl"):
        with open(path) as f:
            for line in f:
                if '"turn_context"' in line:
                    payload = json.loads(line).get("payload", {})
                    return payload.get("model"), payload.get("effort")
    return None, None
