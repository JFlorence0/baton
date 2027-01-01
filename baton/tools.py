"""Worker commands, executable discovery and clean environments."""
import base64
import contextlib
import fcntl
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import config, limits, pictures, reader

# Removed from every worker's environment so runs use your plans, not API billing.
API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")

# Also removed for Grok, so it can only use your Grok login. GROK_CONFIG* could point it at other settings.
GROK_KEYS = ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH", "GROK_DEPLOYMENT_KEY", "GROK_CONFIG", "GROK_CONFIG_PATH")
# No API key sign-in, memory or workflows, and none of the skills, rules, agents, MCP servers and hooks
# that Grok would otherwise load from your Claude and Cursor settings.
GROK_ENV = {"GROK_DISABLE_API_KEY_AUTH": "1", "GROK_MEMORY": "0", "GROK_WORKFLOWS": "0", "GROK_MANAGED_MCPS_ENABLED": "0",
            **{f"GROK_{who}_{what}_ENABLED": "0" for who in ("CLAUDE", "CURSOR")
               for what in ("SKILLS", "RULES", "AGENTS", "MCPS", "HOOKS")}}

# How Claude is told that its stdin holds pictures too. Without any, it reads plain text, as ever.
CLAUDE_PICTURES = ("--input-format", "stream-json")

# Baton keeps its own files private (umask 077); workers get the umask you started with.
USER_UMASK = -1


class ToolMissing(Exception):
    pass


class ProviderOff(ToolMissing):
    """A preference changed before the call started. No attempt was made."""


SWITCHABLE = ("claude", "codex")


def provider_settings(saved):
    """Only explicit boolean switches count. Older settings have neither."""
    saved = saved if isinstance(saved, dict) else {}
    return {tool: saved.get(tool) is not False for tool in SWITCHABLE}


def disabled(tool):
    """Read the app's atomically replaced settings anew, even in long-lived jobs."""
    if tool not in SWITCHABLE:
        return None
    try:
        settings = json.loads((baton_home() / "app" / "settings.json").read_text())
    except (OSError, ValueError):
        return None
    if isinstance(settings, dict) and not provider_settings(settings.get("providers"))[tool]:
        return f"{tool.title()} is switched off in the usage panel"
    return None


def require_enabled(tool):
    why = disabled(tool)
    if why:
        raise ProviderOff(why)


@contextlib.contextmanager
def provider_lock():
    """Order a switch change and the start of a call across Baton processes."""
    folder = baton_home() / "app"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "providers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def launch(tool, cmd, **options):
    """Hold the lock only through spawn. An existing process always gets to finish."""
    if tool not in SWITCHABLE:
        return subprocess.Popen(cmd, **options)
    with provider_lock():
        require_enabled(tool)
        return subprocess.Popen(cmd, **options)


def _one_shot(tool, cmd, prompt, cwd, timeout):
    with launch(tool, cmd, cwd=cwd, env=clean_env(), umask=USER_UMASK, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(prompt, timeout=timeout)
        except BaseException:
            proc.kill()
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def binary(tool, path=None):
    """BATON_CLAUDE / BATON_CODEX / BATON_GROK if set (tests use this), else PATH (or the one given), else the VS Code extension's codex."""
    variable = f"BATON_{tool.upper()}"
    if os.environ.get(variable):
        chosen = os.environ[variable]
        if not (os.path.isfile(chosen) and os.access(chosen, os.X_OK)):
            raise ToolMissing(f"{variable} is set to {chosen}, which isn't a program it can run")
        return chosen
    chosen = shutil.which(tool, path=path)
    if not chosen and tool == "codex":
        bundled = glob.glob(os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/*/codex"))
        chosen = max(bundled, key=os.path.getmtime) if bundled else None
    if not chosen:
        raise ToolMissing(f"can't find '{tool}'. Install it, or set {variable} to its path.")
    return chosen


def missing(tool):
    """None if the tool can run, else why not."""
    if tool == "ollama":
        # Bundled with Baton. Only a real attempt checks the server and tag. Failure must stop here.
        return None
    try:
        require_enabled(tool)
        binary(tool)
        return None
    except ToolMissing as e:
        return str(e)


def clean_env(tool=None):
    if tool == "ollama":
        # No cloud credentials, user Python settings, proxy or provider overrides.
        return {"PATH": "/usr/bin:/bin", "BATON_WORKER": "1"}
    env = {k: v for k, v in os.environ.items() if k not in API_KEYS}
    if tool == "grok":
        env = dict({k: v for k, v in env.items() if k not in GROK_KEYS}, **GROK_ENV)
    env["BATON_WORKER"] = "1"  # baton refuses to start when it sees this, so workers can't call it
    return env


def no_connectors(cfg):
    """Claude flags that load no MCP servers, so the user's own connectors stay out of baton's calls."""
    return ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'] if cfg["claude_strict_mcp"] else []


def shell_commands(cfg, key="claude_allowed_tools"):
    """The commands in one of the two tool lists, without the Bash( *) around them: 'git status', 'pytest'."""
    return [re.sub(r"( \*|:\*)$", "", t[5:-1]) for t in cfg[key] if t.startswith("Bash(") and t.endswith(")")]


def sees(plan):
    """False when this model can't look at pictures, by Codex's own list of its models. Every Claude and Grok model
    takes them so far; whether Grok really looked is checked while it works (GrokEvents)."""
    if plan["tool"] == "ollama":
        return False
    if plan["tool"] != "codex":
        return True
    listed = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "models_cache.json")
    try:
        with open(listed) as f:
            takes = next((m.get("input_modalities") for m in json.load(f)["models"] if m.get("slug") == plan["model"]), None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return True  # no list to go by; a worker that can't see one is told to say so
    return not isinstance(takes, list) or "image" in takes


def with_images(shown):
    """Codex's flags for these picture files. Another flag has to come after them: words there would count as a picture."""
    return [x for path in shown for x in ("--image", str(path))]


def stdin_for(plan, prompt, shown):
    """What the tool reads on stdin: the prompt, and for Claude the pictures in front of it, each under its name.
    Codex gets them with --image, and Grok opens the files itself."""
    if plan["tool"] != "claude" or not shown:
        return prompt
    parts = []
    for path in shown:
        _, data = pictures.read(path)
        parts += [{"type": "text", "text": f"{os.path.basename(path)}:"},
                  {"type": "image", "source": {"type": "base64", "media_type": pictures.media_type(path), "data": base64.b64encode(data).decode()}}]
    return json.dumps({"type": "user", "message": {"role": "user", "content": parts + [{"type": "text", "text": prompt}]}}) + "\n"


# All a Claude worker needs. Every other built-in tool costs tokens on each request, just by being described.
CORE_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
PLAN_TOOLS = ("Read", "Glob", "Grep")  # for a job that only plans. No Bash: with it, a command could change something


def core_tools(cfg):
    """CORE_TOOLS, and any other built-in tool you allowed yourself. MCP tools aren't named with --tools."""
    yours = [re.sub(r"\(.*", "", t, flags=re.S).strip() for t in cfg["claude_allowed_tools"]]
    return list(dict.fromkeys([*CORE_TOOLS, *(t for t in yours if t and t != "TodoWrite" and not t.startswith("mcp__"))]))


def baton_home():
    """runs.home(), asked for here because runs.py imports this file."""
    from . import runs
    return runs.home()


# In baton's home: your saved commands, what your terminals printed, and the page's sign-in key
CLOSED = ("commands.json", "commands.json.tmp", "terminals/**", "app/**")


def closed_to_workers():
    """Claude's deny rules for those, so no project's config can leave them out. A // path is one from the top of the disk.
    A run's own folder, in runs/, stays open. Code a worker runs isn't held by these: only a sandbox would hold it."""
    home = os.path.abspath(baton_home())
    homes = dict.fromkeys([home, os.path.realpath(home)])  # both ways of writing it, when it's behind a link
    return [f"{tool}(/{at}/{what})" for at in homes for tool in ("Read", "Edit") for what in CLOSED]


PROJECT_EDITS = object()  # ordinary worker. An explicit None is never a grant.


def worker_command(plan, project, run_dir, cfg, session=None, shown=(), plan_only=False, *,
                   worker_scope=PROJECT_EDITS, exact=None, repair=None):
    """The command for one worker step. The prompt goes in on stdin. shown is the picture files to give it now.
    plan_only is a job that writes a plan and can't change anything."""
    require_enabled(plan["tool"])
    model, effort = plan["model"], plan["effort"]
    if exact and plan["tool"] != "ollama":
        return chat_command(plan, project, "Inspect the given files and report on the exact replacement request.", cfg,
                            targets=list(exact["files"]))
    if plan["tool"] == "ollama":
        if shown:
            raise ToolMissing(f"{model} can't see pictures")
        cmd = ollama_command(model, config.local_settings(cfg, model), project)
        if plan_only:
            return cmd  # only reader.py, without a run directory or write tools
        edits = "project"
        if worker_scope is not PROJECT_EDITS:
            scope = worker_scope if isinstance(worker_scope, dict) else {}
            # Permissions always come from the project, never from the job.
            paths = (cfg.get("qwen_trial") or {}).get(config.TRIAL_PATHS.get(scope.get("task_type")), [])
            edits = {"paths": paths, "targets": scope.get("targets")}
        if exact and worker_scope is PROJECT_EDITS:
            targets = list(exact["files"])
            edits = {"paths": targets, "targets": targets}
        rules = {"allow": cfg["claude_allowed_tools"], "deny": cfg["claude_denied_tools"], "edits": edits}
        if exact:
            rules["exact"] = exact
        if repair is not None:
            from . import qwen_repair
            if (not isinstance(repair, qwen_repair.Policy) or not exact or not isinstance(worker_scope, dict)
                    or worker_scope.get("task_type") != "bulk" or worker_scope.get("targets") != list(exact["files"])):
                raise ValueError("Quick repair needs a scoped trial replacement")
            rules["quick_repair"] = repair.rules()
        return cmd + ["--worker", str(run_dir), json.dumps(rules)]
    if plan["tool"] == "claude" and plan_only:
        return [binary("claude"), "-p", *CLAUDE_PICTURES[:2 * bool(shown)], "--output-format", "stream-json", "--verbose",
                "--model", model, "--effort", effort, "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--tools", ",".join(PLAN_TOOLS), "--allowedTools", *PLAN_TOOLS, "--disallowedTools", *closed_to_workers(), "--disable-slash-commands",
                "--permission-mode", "dontAsk", "--permission-prompts", "none", *(["--resume", session] if session else [])]
    if plan["tool"] == "claude":
        # CLAUDE.md still loads by itself: only --setting-sources and --bare would leave it out.
        lean = ["--tools", ",".join(core_tools(cfg)), "--disable-slash-commands"] if cfg["savings"]["claude_core_tools"] else []
        cmd = [binary("claude"), "-p", *CLAUDE_PICTURES[:2 * bool(shown)], "--output-format", "stream-json", "--verbose",
               "--model", model, "--effort", effort, *no_connectors(cfg), *lean,
               "--permission-mode", "acceptEdits", "--permission-prompts", "none",
               "--add-dir", str(run_dir),
               "--allowedTools", *cfg["claude_allowed_tools"],
               "--disallowedTools", *cfg["claude_denied_tools"], *closed_to_workers()]
        if session:
            cmd += ["--resume", session]
        return cmd
    if plan["tool"] == "grok" and plan_only:
        raise ToolMissing("Grok can't do a job that only plans")  # engine.blind keeps these away from it
    if plan["tool"] == "grok":  # it works only in the folder it starts in, so there is no --add-dir for run_dir
        cmd = [binary("grok"), "-p", "-", "--output-format", "streaming-messages-json", "-m", model, "--effort", effort,
               "--permission-mode", "dontAsk", "--sandbox", "workspace", "--no-auto-update", "--disable-web-search",
               "--no-subagents", "--no-plan"]
        for rule in ("Read", "Edit", "Write", "Grep"):
            cmd += ["--allow", rule]
        # `Bash(pytest *)` doesn't cover a plain `pytest` in Grok, so each command goes in both ways. Grok also follows
        # the rules in .claude/settings.json; a deny here beats an allow there.
        for flag, key in (("--allow", "claude_allowed_tools"), ("--deny", "claude_denied_tools")):
            for command in shell_commands(cfg, key):
                cmd += [flag, f"Bash({command})", flag, f"Bash({command} *)"]
        return cmd + (["-r", session] if session else [])
    common = [*with_images(shown), "--json", "--model", model, "--effort", effort, "--skip-git-repo-check"]
    if session:  # resume has no --sandbox/--add-dir flags, so set the same things as config
        return [binary("codex"), "exec", "resume", *common,
                *(["-c", 'sandbox_mode="read-only"'] if plan_only else
                  ["-c", 'sandbox_mode="workspace-write"',
                   "-c", f"sandbox_workspace_write.writable_roots={json.dumps([str(run_dir)])}"]),
                session, "-"]
    return [binary("codex"), "exec", *common, "--sandbox", "read-only" if plan_only else "workspace-write",
            "--cd", str(project), *([] if plan_only else ["--add-dir", str(run_dir)]), "--color", "never", "-"]


# Everything Codex could act with, off for the chat. A name Codex doesn't know stops it, which beats guessing.
CHAT_OFF = ("shell_tool", "unified_exec", "apps", "plugins", "view_image", "image_generation", "multi_agent", "multi_agent_v2",
            "browser_use", "browser_use_external", "computer_use", "in_app_browser", "hooks", "goals", "tool_suggest",
            "sleep_tool", "shell_snapshot", "skill_mcp_dependency_install", "workspace_dependencies", "memories", "remote_plugin")
READER = Path(__file__).with_name("reader.py")
FILE_TOOLS = ("list_files", "read_file", "search")
READER_TOOLS = (*FILE_TOOLS, "git_status", "git_log", "git_show", "git_diff", "git_branches")


def ollama_command(model, settings, project=None, instructions="", files_only=False):
    """One local turn. Without an explicit project the runner has no tools."""
    cmd = [sys.executable, "-I", str(READER.with_name("ollama.py")), json.dumps(settings), model, instructions]
    if project is not None:
        cmd += [os.path.realpath(project), os.path.realpath(baton_home())]
        if files_only:
            cmd.append("--files-only")
    return cmd


def chat_command(plan, project, instructions, cfg, session=None, shown=(), files_only=False, *, targets=None, evidence=False):
    """The command for one reply in `baton app`, and for a review. The message goes in on stdin, and shown is the pictures that go with it. It has no
    tools of its own: only reader.py, which reads files and git in this one project. Your settings, skills, hooks and connectors stay out.
    files_only takes the git tools away. When the project holds baton's home, or is in it, the reader is told to keep out of it."""
    require_enabled(plan["tool"])
    if plan["tool"] == "ollama":
        if shown:
            raise ToolMissing("Ollama chat can't see pictures.")
        model = plan["model"]
        settings = config.local_settings(cfg, model)
        if targets is None:
            return ollama_command(model, settings, project, instructions, files_only=files_only)
        return ollama_command(model, settings, project, instructions) + ["--targets", json.dumps(targets)] + (["--evidence"] if evidence else [])
    if targets is not None and plan["tool"] not in ("claude", "codex"):
        raise ToolMissing("This provider has no scoped read-only Baton runner.")
    home = os.path.realpath(baton_home())
    overlap = reader.holds(home, os.path.realpath(project)) or reader.holds(os.path.realpath(project), home)
    reads = [sys.executable, "-I", str(READER), str(project), *(["--keep-out", home] if overlap else []), *(["--files-only"] if files_only else [])]
    allowed = ("read_file",) if targets is not None else FILE_TOOLS if files_only else READER_TOOLS
    if targets is not None:
        reads += ["--targets", json.dumps(targets)]
    if plan["tool"] == "claude":
        server = {"mcpServers": {"project": {"command": reads[0], "args": reads[1:]}}}
        return [binary("claude"), "-p", *CLAUDE_PICTURES[:2 * bool(shown)], "--output-format", "stream-json", "--verbose", "--model", plan["model"], "--effort", plan["effort"],
                "--tools", "", "--allowedTools", *(f"mcp__project__{t}" for t in allowed),
                "--strict-mcp-config", "--mcp-config", json.dumps(server), "--permission-mode", "dontAsk", "--permission-prompts", "none",
                "--setting-sources", "", "--disable-slash-commands", "--system-prompt", instructions, *(["--resume", session] if session else [])]

    def toml(value):  # TOML reads JSON's strings and lists, as long as no character is written as a pair of codes
        return json.dumps(value, ensure_ascii=False)
    server = f'{{command={toml(reads[0])},args={toml(reads[1:])},default_tools_approval_mode="approve"}}'
    settings = ['approval_policy="never"', 'sandbox_mode="read-only"', "skills.include_instructions=false", "include_permissions_instructions=false",
                "include_apps_instructions=false", f"developer_instructions={toml(instructions)}", f"mcp_servers.project={server}"]
    return [binary("codex"), "exec", *(["resume"] if session else ["--sandbox", "read-only", "--no-subagents", "--color", "never"]),
            *with_images(shown), "--json", "--model", plan["model"], "--effort", plan["effort"], "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "--web-search", "disabled", *(x for name in CHAT_OFF for x in ("--disable", name)), *(x for s in settings for x in ("-c", s)),
            *([session] if session else []), "-"]


def ask(plan, prompt, cfg, timeout=180):
    """A one-shot question with no tools and no project access (used by the sorter).

    Returns (answer_text, problem, tokens). problem is None, or {'limit': {...}} or {'error': '...'}. tokens is what the
    tool says it used, {'input', 'cached', 'output'}, or None when it didn't say.
    """
    require_enabled(plan["tool"])
    with tempfile.TemporaryDirectory(prefix="baton-ask-") as tmp:
        answer_file = Path(tmp, "answer.txt")
        if plan["tool"] == "codex":
            cmd = [binary("codex"), "exec", "--model", plan["model"], "--effort", plan["effort"],
                   "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                   "--color", "never", "--json", "-o", str(answer_file), "-"]
        else:
            cmd = [binary("claude"), "-p", "--model", plan["model"], "--effort", plan["effort"],
                   "--output-format", "json", "--tools", "", "--no-session-persistence", *no_connectors(cfg)]
        try:
            p = _one_shot(plan["tool"], cmd, prompt, tmp, timeout)
        except subprocess.TimeoutExpired:
            return "", {"error": f"no answer within {timeout}s"}, None
        text, error_text, tokens = "", p.stderr, None
        if plan["tool"] == "codex":
            text = answer_file.read_text() if answer_file.exists() else ""
            for line in p.stdout.splitlines():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    error_text += "\n" + line
                    continue
                if not isinstance(e, dict):
                    continue
                if e.get("type") == "turn.completed":
                    used = e.get("usage") or {}
                    cached = used.get("cached_input_tokens", 0)
                    tokens = {"input": used.get("input_tokens", 0) - cached, "cached": cached, "output": used.get("output_tokens", 0)}
                elif e.get("type") in ("error", "turn.failed"):  # only these: the model's own words are never read as an error
                    error_text += "\n" + str(e.get("message") or (e.get("error") or {}).get("message") or "")
        else:
            try:
                result = json.loads(p.stdout)
                text = result.get("result", "")
                tokens = all_models(result.get("modelUsage")) or claude_tokens(result.get("usage"))
                if result.get("is_error"):
                    error_text += "\n" + text
                    text = ""
            except json.JSONDecodeError:
                error_text += "\n" + p.stdout
        if p.returncode == 0 and text.strip():
            return text, None, tokens
        hit = limits.detect(plan["tool"], error_text)
        if hit:
            return "", {"limit": hit}, tokens
        return "", {"error": (error_text.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]}, tokens


def claude_tokens(usage):
    """Claude's `usage` in baton's three numbers, or None. It leaves out compaction and helper agents."""
    if not usage:
        return None
    return {"input": (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0),
            "cached": usage.get("cache_read_input_tokens") or 0, "output": usage.get("output_tokens") or 0}


def per_model(usage):
    """Claude's `modelUsage`, everything its session used so far: {model: {'input', 'cached', 'output'}}. {} when it's not there."""
    return {model: {"input": (u.get("inputTokens") or 0) + (u.get("cacheCreationInputTokens") or 0),
                    "cached": u.get("cacheReadInputTokens") or 0, "output": u.get("outputTokens") or 0}
            for model, u in (usage or {}).items() if isinstance(u, dict)}


def all_models(usage):
    found = per_model(usage).values()
    return {k: sum(u[k] for u in found) for k in ("input", "cached", "output")} if found else None


def grok_usage(timeout=15):
    """Ask Grok for its plan usage the way its own /usage screen does: start its agent mode, say hello, and
    call `_x.ai/billing`. No session and no prompt, so no model is asked. Grok uses its own login; baton never
    reads it. Returns (Grok's answer, None) or (None, why there is none)."""
    try:
        cmd = [binary("grok"), "agent", "--no-leader", "stdio"]
    except ToolMissing as e:
        return None, str(e)
    late = threading.Event()
    with tempfile.TemporaryDirectory(prefix="baton-usage-") as tmp:
        try:
            proc = subprocess.Popen(cmd, cwd=tmp, env=clean_env("grok"), umask=USER_UMASK, text=True, errors="replace",
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        except OSError as e:
            return None, f"Grok didn't start: {e}"

        def stop():
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # its own group, so nothing it started stays behind
            except (ProcessLookupError, PermissionError):
                pass

        def too_late():
            late.set()
            stop()

        timer = threading.Timer(timeout, too_late)
        timer.start()
        try:
            _rpc(proc, 1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            return _rpc(proc, 2, "_x.ai/billing", {}), None  # ACP puts "_" before a tool's own methods
        except (OSError, ValueError) as e:
            return None, f"no answer within {timeout:g}s" if late.is_set() else str(e)[:200]
        finally:
            timer.cancel()
            stop()
            proc.wait()
            proc.stdout.close()
            try:
                proc.stdin.close()
            except OSError:
                pass  # it had already gone


def _rpc(proc, number, method, params):
    """One JSON-RPC call over a process's stdin and stdout: its result, or ValueError with the reason."""
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
    proc.stdin.flush()
    for line in proc.stdout:
        try:
            said = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(said, dict) or said.get("id") != number or "method" in said:
            continue  # a notification, or something Grok asks of us
        if "result" in said:
            return said["result"]
        error = said.get("error")
        raise ValueError(f"Grok said: {error.get('message') if isinstance(error, dict) else error}")
    raise ValueError("Grok stopped without answering")


CHECK_PROMPT = "Reply with the single word OK."


def usage_check(plan, cfg, timeout=90):
    """One tiny Claude call with no tools and no project, made only to get Claude Code's own
    plan-usage report (its rate_limit_event). Returns a record for ~/.baton/checks.jsonl."""
    require_enabled("claude")
    record = {"at": time.time(), "tool": "claude", "model": plan["model"], "effort": plan["effort"], "model_id": None,
              "tokens": {"input": 0, "cached": 0, "output": 0}, "plan_usage": None, "outcome": "no report"}
    cmd = [binary("claude"), "-p", "--model", plan["model"], "--effort", plan["effort"],
           "--output-format", "stream-json", "--verbose", "--tools", "", "--no-session-persistence",
           *no_connectors(cfg)]
    with tempfile.TemporaryDirectory(prefix="baton-check-") as tmp:
        try:
            p = _one_shot("claude", cmd, CHECK_PROMPT, tmp, timeout)
        except subprocess.TimeoutExpired:
            record["outcome"] = f"no answer within {timeout}s"
            return record
    errors = [p.stderr]
    for line in p.stdout.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            errors.append(line)
            continue
        if not isinstance(e, dict):
            continue
        if e.get("type") == "system" and e.get("subtype") == "init":
            record["model_id"] = e.get("model")
        elif e.get("type") == "rate_limit_event" and isinstance(e.get("rate_limit_info"), dict):
            record["plan_usage"] = {"at": time.time(), "info": e["rate_limit_info"]}
        elif e.get("type") == "result":
            usage = e.get("usage") or {}
            record["tokens"] = {"input": usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0),
                                "cached": usage.get("cache_read_input_tokens", 0), "output": usage.get("output_tokens", 0)}
            if e.get("is_error"):
                errors.append(e.get("result") or "error")
    if record["plan_usage"]:
        record["outcome"] = "ok"
    elif limits.detect("claude", "\n".join(errors)):
        record["outcome"] = "usage limit"
    elif p.returncode:
        record["outcome"] = "error: " + ([x for x in "\n".join(errors).splitlines() if x.strip()] or [f"exit {p.returncode}"])[-1][:200]
    return record
