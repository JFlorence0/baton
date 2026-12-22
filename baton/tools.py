"""How to call Claude Code and Codex: where they are, a clean environment, and the exact commands."""
import glob
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import limits

# Removed from every worker's environment so runs use your plans, not API billing.
API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")

# Baton keeps its own files private (umask 077); workers get the umask you started with.
USER_UMASK = -1


class ToolMissing(Exception):
    pass


def binary(tool):
    """BATON_CLAUDE / BATON_CODEX if set (tests use this), else PATH, else the VS Code extension's codex."""
    variable = f"BATON_{tool.upper()}"
    if os.environ.get(variable):
        chosen = os.environ[variable]
        if not (os.path.isfile(chosen) and os.access(chosen, os.X_OK)):
            raise ToolMissing(f"{variable} is set to {chosen}, which isn't a program it can run")
        return chosen
    chosen = shutil.which(tool)
    if not chosen and tool == "codex":
        bundled = glob.glob(os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/*/codex"))
        chosen = max(bundled, key=os.path.getmtime) if bundled else None
    if not chosen:
        raise ToolMissing(f"can't find '{tool}'. Install it, or set {variable} to its path.")
    return chosen


def missing(tool):
    """None if the tool can run, else why not."""
    try:
        binary(tool)
        return None
    except ToolMissing as e:
        return str(e)


def clean_env():
    env = {k: v for k, v in os.environ.items() if k not in API_KEYS}
    env["BATON_WORKER"] = "1"  # baton refuses to start when it sees this, so workers can't call it
    return env


def worker_command(plan, project, run_dir, cfg, session=None):
    """The command for one worker step. The prompt goes in on stdin."""
    model, effort = plan["model"], plan["effort"]
    if plan["tool"] == "claude":
        cmd = [binary("claude"), "-p", "--output-format", "stream-json", "--verbose",
               "--model", model, "--effort", effort,
               "--permission-mode", "acceptEdits", "--permission-prompts", "none",
               "--add-dir", str(run_dir),
               "--allowedTools", *cfg["claude_allowed_tools"],
               "--disallowedTools", *cfg["claude_denied_tools"]]
        if session:
            cmd += ["--resume", session]
        return cmd
    common = ["--json", "--model", model, "--effort", effort, "--skip-git-repo-check"]
    if session:  # resume has no --sandbox/--add-dir flags, so set the same things as config
        return [binary("codex"), "exec", "resume", *common,
                "-c", 'sandbox_mode="workspace-write"',
                "-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(run_dir)])}",
                session, "-"]
    return [binary("codex"), "exec", *common, "--sandbox", "workspace-write",
            "--cd", str(project), "--add-dir", str(run_dir), "--color", "never", "-"]


def ask(plan, prompt, timeout=180):
    """A one-shot question with no tools and no project access (used by the sorter).

    Returns (answer_text, problem). problem is None, or {'limit': {...}} or {'error': '...'}.
    """
    with tempfile.TemporaryDirectory(prefix="baton-ask-") as tmp:
        answer_file = Path(tmp, "answer.txt")
        if plan["tool"] == "codex":
            cmd = [binary("codex"), "exec", "--model", plan["model"], "--effort", plan["effort"],
                   "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                   "--color", "never", "-o", str(answer_file), "-"]
        else:
            cmd = [binary("claude"), "-p", "--model", plan["model"], "--effort", plan["effort"],
                   "--output-format", "json", "--tools", "", "--no-session-persistence"]
        try:
            p = subprocess.run(cmd, input=prompt, cwd=tmp, env=clean_env(), umask=USER_UMASK,
                               capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "", {"error": f"no answer within {timeout}s"}
        text, error_text = "", p.stderr
        if plan["tool"] == "codex":
            text = answer_file.read_text() if answer_file.exists() else ""
            error_text += "\n" + p.stdout
        else:
            try:
                result = json.loads(p.stdout)
                text = result.get("result", "")
                if result.get("is_error"):
                    error_text += "\n" + text
                    text = ""
            except json.JSONDecodeError:
                error_text += "\n" + p.stdout
        if p.returncode == 0 and text.strip():
            return text, None
        hit = limits.detect(plan["tool"], error_text)
        if hit:
            return "", {"limit": hit}
        return "", {"error": (error_text.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]}
