"""A pretend `claude`, `codex` or `grok`, so tests cost nothing.

FAKE_DIR/scenario.json says what each call does, per tool, in order:
    {"claude": ["limit_midway"], "codex": ["ok"]}
When the list runs out the last entry repeats. Every call is appended to
FAKE_DIR/calls.jsonl (arguments, folder, prompt, which API keys it could see).

A step is a behaviour name, or {"do": name, "write": {"file": "text"}, "note": "text",
"edit_after_note": "file"} to also write real files, a chosen handoff note, and an edit made
after the note was last written. "db": "blocked" also runs a database test that the sandbox
stops (as Codex shows it, wrapped in a shell), "db": "pass" one that passes; "db_last": true runs
it after the other test, "says_not_run": true adds a NOT_RUN: line for it, and "silent": true
finishes with no closing lines at all.

"answer": "text" ends with that text as the final message, instead of "Done." and a CHECKS line,
and "no_edit": true changes no files (a task whose result is text).

"script": [[what, ...], ...] does exactly these things in order and then ends with "answer", or with the usual limit error when it
does "limit_midway": ["tasks", text] writes the task list, ["edit", file, text], ["bytes", file, hex], ["remove", file] with rm,
["move", file, new name] with git mv,
["run", command, exit code, output], ["say", text], and ["until", name] waits for a file FAKE_DIR/<name>. "{tasks}" in a text is
the list as it was found.

What the tool reports about itself: "ran_as" is the model it says it ran (and "ran_effort", for
codex). "usage": {"five_hour": [percent used, seconds until it resets], "seven_day": [...]} makes
it report plan usage: claude as a rate_limit_event, codex as a rate_limits line in its session
file, "usage_age" seconds ago. The pretend codex writes a session file only when CODEX_HOME is set,
so it never touches a real one, and "no_session_file": true leaves it out.

Pictures: each call's log says which it was given ("pictures": name, type and size), as the real tools get them: image
blocks on Claude's stdin, --image for Codex. The pretend grok opens every picture its prompt lists, in the shape a real
one's events had; "opens": n opens only the first n. A step that does "cant_see" ends with CANT_SEE_PICTURES.

{"by": {"words": step, ...}} is the step whose words are in the prompt, for jobs that start side by side.

"seconds": n makes a call take that long, and "says": "text" is the exact error a "limit" or "too_many" gives.
The pretend grok writes FAKE_DIR/overlap if two of it ever run at once.

Claude also reports "modelUsage", everything its session used so far, helper agents and compaction too, which its "usage" leaves
out: "compacts": [tokens read each time] and "helpers": [new input, cached, output] add some. "old": true leaves modelUsage out.

Baton's usage check (a claude call with stream-json and no tools) takes its steps from the "check"
list instead, and is logged as tool "check": "ok" answers OK (with "usage" to report plan usage),
"limit" and "error" fail.

A reply in `baton app`'s chat (its only tools are reader.py's) takes its steps from the "chat" list, whichever tool it
asks. {"do": "says", "requests": [[new, cached], ...]} is the input of each request the reply took, reported as the real tools do: Claude
in every event, Codex in its session file, where the totals are the whole session's. A step is the reply's text, or {"do": "says", "text": ...}, "limit" or "error", as above, "lost": the saved
conversation is gone, "hangs" ("reads": [["read_file", {"path": ...}]] looks at files first), or "acts": it runs a command, which baton should never let happen.

The reviewer (reader.py with --files-only) takes its steps from the "review" list, and is logged as tool "review". The default
finds nothing. {"do": "finds", "findings": [...]} answers with those, {"do": "says", "text": ...} with that text, and "limit",
"error", "hangs" and "acts" are as in the chat. A Codex review can leave "requests" in its session file,
stop after its message ("cut_off"), or supply explicit "totals" for a completed turn.

Baton asking for Grok's plan usage (`grok agent --no-leader stdio`) takes its steps from the "grok_usage" list,
and is logged as tool "grok_usage": {"do": "ok", "week": [percent used, seconds until it resets]}, with "period" for
another kind of period and null for no percent; "signed_out" and "ok" without "week" are refused, "hangs" never
answers, "quits" ends at once.

Behaviours
  ok               edit a file, run a passing test, write the handoff note, finish with CHECKS: pass
  checks_fail      the same, but the test fails and it reports CHECKS: fail
  fail_then_pass   a test fails midway, then passes; no CHECKS line
  preexisting      a test fails before any edit and still fails after; no CHECKS line
  gives_up         changes nothing and says RESULT: not finished, with no failed check
  cause_not_found  ends with CAUSE_NOT_FOUND
  limit            a usage-limit error straight away
  limit_in_result  (claude) a usage limit only in the final result event, is_error true, exit 0
  limit_midway     edit a file and write the handoff note, then a usage-limit error
  error            an ordinary crash (not a limit)
  overloaded       a temporary overload error (not a limit)
  needs_decision   stop with NEEDS_DECISION and two options
  permission       finish, but report a command it wasn't allowed to run
  slow             like ok, but takes a second (for parallel runs)
  hangs            edit a file, write the handoff note, start a helper process, then do nothing for a minute. Their
                   numbers go in FAKE_DIR/hanging. "stubborn": true ignores a polite request to end
  too_many         (grok) told "too many requests" before it starts on the work
  too_many_midway  (grok) the same, after an edit and a handoff note
  refused          (grok) an edit, then a command it may not run: that cancels the turn, exit code 0
                   ("quiet": true leaves out the line on stderr that names it)
  tries            (grok) like ok, but first runs "command", if its rules let it: a deny wins, then an allow, from the
                   flags or the project's .claude/settings.json, as Grok's docs say; with neither it's "refused"
  cancelled        (grok) an edit, then the turn is cancelled for no stated reason, exit code 0
  not_oauth        (grok) says it uses an API key, then works slowly: baton should stop it first
  sort:ROUTE       answer a sorting call with ROUTE, sure
  sort:ROUTE?OTHER answer a sorting call unsure between ROUTE and OTHER (sort:ROUTE! also says refuse)
                   (a * at the end, sort:ROUTE?OTHER*, also says it's sensitive, and ~ leaves that out)
                   (sort:ROUTE@a,b also says the task is about areas a and b; sort:ROUTE@ says none)
  judge:asks       answer the refusal check: the task asks for the action (judge:mention: it only
                   mentions it; judge:unsure: can't tell; judge:junk: an answer that isn't the JSON asked for)
"""
import base64
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
CLAUDE_LIMIT = "You've hit your limit · resets 3pm (UTC)"
CODEX_LIMIT = "You've hit your usage limit. Upgrade to Pro or try again at 6:12 PM."
# Grok's own words, as seen in real runs (the team id is made up).
GROK_LIMIT = ("You\u2019ve reached your free Grok Build usage limit for now. Get SuperGrok for much higher limits, "
              "or try again later: https://grok.com/supergrok?referrer=grok-build")
GROK_TOO_MANY = ("resource-exhausted: Too many requests for team 00000000-0000-0000-0000-000000000000 and model grok...te limit "
                 "tier is determined based on your historical API spend. To learn how to increase your rate\u2026")
GROK_KEYS = ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH", "GROK_DEPLOYMENT_KEY", "GROK_CONFIG", "GROK_CONFIG_PATH")


def main(tool):
    argv = sys.argv[1:]
    if tool == "grok" and argv[:1] == ["agent"]:
        return grok_usage(argv)
    prompt = read_prompt(tool, argv)
    check = tool == "claude" and value_after(argv, "--tools") == "" and value_after(argv, "--output-format") == "stream-json"
    if any("--files-only" in a for a in argv):
        return review(tool, argv, prompt)
    if any("mcp__project__" in a or "mcp_servers.project" in a for a in argv):
        return chat(tool, argv, prompt)
    step = next_behaviour("check" if check else tool, argv, prompt)
    step = step if isinstance(step, dict) else {"do": step}
    if "by" in step:
        step = next(does for words, does in step["by"].items() if words in prompt)
    behaviour = step["do"]
    out = {"claude": Claude, "codex": Codex, "grok": Grok}[tool](argv, prompt)
    out.step = step
    if tool == "grok":
        return alone(lambda: act(tool, step, behaviour, out, prompt, check))
    return act(tool, step, behaviour, out, prompt, check)


GIVEN = []  # the pictures this call was given


def read_prompt(tool, argv):
    """The words of the prompt. Notes the pictures that came with it, and fails on a shape the real tool would refuse."""
    text = sys.stdin.read()
    for i, a in enumerate(argv):
        if a == "--image":
            assert tool == "codex" and argv[i + 2].startswith("--"), "words after --image would be read as a picture"
            GIVEN.append([Path(argv[i + 1]).name, Path(argv[i + 1]).suffix[1:], Path(argv[i + 1]).stat().st_size])
    if value_after(argv, "--input-format") != "stream-json":
        return text
    [line] = text.splitlines()
    *parts, last = json.loads(line)["message"]["content"]
    for label, image in zip(parts[::2], parts[1::2]):
        assert (image["type"], image["source"]["type"]) == ("image", "base64")
        GIVEN.append([label["text"].rstrip(":"), image["source"]["media_type"].split("/")[1], len(base64.b64decode(image["source"]["data"], validate=True))])
    return last["text"]


def chat(tool, argv, prompt):
    step = next_behaviour("chat", argv, prompt)
    step = step if isinstance(step, dict) else {"do": step} if step in ("limit", "error", "lost", "hangs", "acts") else {"do": "says", "text": step}
    out = {"claude": Claude, "codex": Codex}[tool](argv, prompt)
    out.step = step
    if step["do"] == "lost" and ("--resume" in argv or "resume" in argv):
        print("No conversation found with session ID: x" if tool == "claude" else "Error: thread/resume failed: no rollout found for thread id x", file=sys.stderr)
        return 1
    out.start()
    out.requests(step.get("requests", []))
    for name, given in step.get("reads", []):  # what it asks reader.py for, in the shapes real calls gave
        out.reads(name, given)
        time.sleep(step.get("each", 0))
    time.sleep(step.get("seconds", 0))
    if step["do"] == "hangs":
        Path(os.environ["FAKE_DIR"], "answering").write_text(str(os.getpid()))
        time.sleep(60)
    if step["do"] == "acts":
        out.command("touch ran.txt", 0, "")
        time.sleep(20)
    if step["do"] in ("limit", "error"):
        return out.fail(out.LIMIT if step["do"] == "limit" else "Error: chat crashed")
    return out.finish(step.get("text", "OK."))


def review(tool, argv, prompt):
    step = next_behaviour("review", argv, prompt)
    step = step if isinstance(step, dict) else {"do": step}
    out = {"claude": Claude, "codex": Codex}[tool](argv, prompt)
    out.step = step
    out.start()
    if tool == "codex":
        out.requests(step.get("requests"))
        if step["do"] == "cut_off" or "totals" in step:
            out.says(step["text"])
            if "totals" in step:
                emit({"type": "turn.completed", "usage": step["totals"]})
            return 0
    for name, given in step.get("reads", []):
        out.reads(name, given)
    time.sleep(step.get("seconds", 0))
    if step["do"] == "hangs":
        Path(os.environ["FAKE_DIR"], "reviewing").write_text(str(os.getpid()))
        time.sleep(60)
    if step["do"] == "acts":
        out.command("touch ran.txt", 0, "")
        time.sleep(20)
    if step["do"] in ("limit", "error"):
        return out.fail(out.LIMIT if step["do"] == "limit" else "Error: reviewer crashed")
    return out.finish(step["text"] if step["do"] == "says" else json.dumps({"findings": step.get("findings", [])}))


def grok_usage(argv):
    """Grok's agent mode, as far as baton uses it: JSON-RPC lines, in the shapes the real one gave."""
    step = next_behaviour("grok_usage", argv, "")
    step = step if isinstance(step, dict) else {"do": step}
    if step["do"] == "quits":
        return 1
    greeted = False
    for line in sys.stdin:
        call = json.loads(line)
        reply = {"jsonrpc": "2.0", "id": call["id"]}
        if call["method"] == "initialize":
            greeted = True
            emit(dict(reply, result={"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []}))
            emit({"jsonrpc": "2.0", "method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": []}})
        elif step["do"] == "hangs":
            time.sleep(60)
        elif step["do"] == "signed_out":
            emit(dict(reply, error={"code": -32000, "message": "Authentication required"}))
        elif call["method"] == "_x.ai/billing" and greeted and "week" in step:
            used, left = step["week"]
            end = datetime.fromtimestamp(time.time() + left, timezone.utc).isoformat(timespec="milliseconds")
            config = {"currentPeriod": {"type": step.get("period", "USAGE_PERIOD_TYPE_WEEKLY"), "end": end}}
            if used is not None:
                config["creditUsagePercent"] = used
            emit(dict(reply, result={"config": config, "subscription_tier": "SuperGrok Lite"}))
        else:
            emit(dict(reply, error={"code": -32601, "message": "Method not found"}))
    return 0


def alone(work):
    """Leaves a mark if another pretend grok is running at the same time."""
    fake = Path(os.environ["FAKE_DIR"])
    with open(fake / "grok.running", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (fake / "overlap").write_text("two at once")
        return work()


def act(tool, step, behaviour, out, prompt, check):
    time.sleep(step.get("seconds", 0) if behaviour != "not_oauth" else 0)
    if check:
        out.start()
        return out.fail(out.LIMIT if behaviour == "limit" else "Error: check crashed") if behaviour in ("limit", "error") \
            else out.finish("OK")
    if behaviour.startswith("sort:"):
        return out.answer(sort_answer(behaviour[5:]))
    if behaviour.startswith("judge:"):
        return out.answer(judge_answer(behaviour[6:]))
    if behaviour == "limit_in_result":  # claude only: the limit is only in the final result event, exit code 0
        out.start()
        emit({"type": "result", "subtype": "success", "is_error": True, "session_id": out.session,
              "result": "Claude AI usage limit reached|1798790400", "usage": {"input_tokens": 0, "output_tokens": 0}})
        return 0
    if behaviour == "not_oauth":
        out.start("user")
        time.sleep(step.get("seconds", 3))
    if behaviour == "too_many":
        out.start()
        return out.fail(step.get("says", GROK_TOO_MANY))
    if behaviour in ("limit", "error", "overloaded"):
        out.start()
        return out.fail({"limit": step.get("says", out.LIMIT), "error": "Error: worker crashed: TypeError in fake",
                         "overloaded": "API Error: 529 Overloaded. Please try again."}[behaviour])
    if behaviour == "gives_up":
        out.start()
        write_handoff(prompt, tool, behaviour)
        return out.finish("I couldn't complete the split.\n\nRESULT: not finished: the file is too long to move by hand\nCHECKS: none")
    if behaviour == "slow":
        time.sleep(1)
    out.start()
    if tool == "grok":
        for path in re.findall(r"^- (/.*/pictures/\S+)$", prompt.split("\nRULES\n")[0], re.M)[:step.get("opens")]:
            out.opens(path)
    if behaviour == "cant_see":
        return out.finish("I was given no picture I can look at.\nCANT_SEE_PICTURES: all of them")
    if "script" in step:
        write_handoff(prompt, tool, behaviour, step.get("note"))
        follow(out, step["script"], prompt)
        return out.fail(out.LIMIT) if behaviour == "limit_midway" else out.finish(step.get("answer", "Done.\nCHECKS: pass"))
    test = "npm test -- fake.test.ts"
    if behaviour == "preexisting":
        out.command(test, 1, "1 failed (old)")
    if "write" not in step and not step.get("no_edit"):
        out.edit(f"fake_{hashlib.sha1(prompt.encode()).hexdigest()[:6]}.txt")
    for name, text in step.get("write", {}).items():
        out.edit(name, text)
    write_handoff(prompt, tool, behaviour, step.get("note"))
    if "edit_after_note" in step:  # the note is now behind
        time.sleep(0.05)
        out.edit(step["edit_after_note"], "late change\n")
    db = step.get("db")
    if db and not step.get("db_last"):
        database_test(out, db)
    if behaviour == "hangs":
        if step.get("stubborn"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        helper = subprocess.Popen(["sleep", "60"])
        Path(os.environ["FAKE_DIR"], "hanging").write_text(f"{os.getpid()} {helper.pid}")
        time.sleep(60)
    if behaviour == "limit_midway":
        return out.fail(out.LIMIT)
    if behaviour == "too_many_midway":
        return out.fail(step.get("says", GROK_TOO_MANY))
    if behaviour in ("refused", "cancelled"):
        return out.cancelled(step.get("command", "npm run build") if behaviour == "refused" else None, step.get("quiet"))
    if behaviour == "tries" and not out.tries(step["command"]):
        return out.cancelled(step["command"])
    if behaviour == "cause_not_found":
        return out.finish("I could not find it.\nCAUSE_NOT_FOUND: checked the cache and the API client")
    if behaviour == "fail_then_pass":
        out.command(test, 1, "1 failed")
        out.command(test, 0, "1 passed")
        return out.finish("Done.")
    if behaviour == "preexisting":
        out.command(test, 1, "1 failed (old)")
        return out.finish("Done.")
    failing = behaviour == "checks_fail"
    out.command(test, 1 if failing else 0, "1 failed" if failing else "1 passed")
    if db and step.get("db_last"):
        database_test(out, db)
    if behaviour == "needs_decision":
        return out.finish("I need a decision.\nNEEDS_DECISION: Which colour should the button be?\n- A: blue\n- B: green")
    denials = [{"tool_name": "Bash", "tool_input": {"command": "npm run build"}}] if behaviour == "permission" else []
    said = f"\nNOT_RUN: `{DB_TEST}`" if step.get("says_not_run") else ""
    if "answer" in step:
        return out.finish(step["answer"], denials)
    if step.get("silent"):
        return out.finish("Done.")
    return out.finish(f"Done.\nCHECKS: {'fail' if failing else 'pass'}{said}", denials)


def follow(out, script, prompt):
    before = [json.loads(line)["prompt"] for line in Path(os.environ["FAKE_DIR"], "calls.jsonl").read_text().splitlines()]
    named = [m.group(1) for m in (re.search(r"task list for the person in (\S+)\. ", p) for p in before + [prompt]) if m]
    listed = Path(named[-1]) if named else None  # a job that only plans has no list; a session that is carried on isn't told again
    for what, *given in script:
        if what == "tasks":
            listed.write_text(given[0].replace("{tasks}", listed.read_text() if listed.exists() else ""))
        elif what == "edit":
            Path(given[0]).parent.mkdir(parents=True, exist_ok=True)
            out.edit(*given)
        elif what == "bytes":
            out.edit(given[0], "")
            Path(given[0]).write_bytes(bytes.fromhex(given[1]))
        elif what == "remove":
            os.remove(given[0])
            out.command(f"rm {given[0]}", 0, "")
        elif what == "move":
            Path(given[1]).parent.mkdir(parents=True, exist_ok=True)
            os.rename(*given)
            out.command(f"cd {os.getcwd()} && git mv {given[0]} {given[1]}", 0, "")
        elif what == "run":
            out.command(*given)
        elif what == "say":
            out.says(given[0])
        elif what == "until":
            for _ in range(1200):
                if Path(os.environ["FAKE_DIR"], given[0]).exists():
                    break
                time.sleep(0.05)


DB_TEST = "cd api && pytest tests/test_recipe_search.py"


def database_test(out, how):
    if how == "blocked":
        out.command(f"/bin/zsh -lc '{DB_TEST}'", 101,
                    "thread 'main' panicked: error connecting to 127.0.0.1:5432: Operation not permitted (os error 1)")
    else:
        out.command(DB_TEST, 0, "test result: ok. 3 passed")


def next_behaviour(tool, argv, prompt):
    fake = Path(os.environ["FAKE_DIR"])
    scenario_file = fake / "scenario.json"
    scenario = json.loads(scenario_file.read_text()) if scenario_file.exists() else {}
    with open(fake / "calls.jsonl", "a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        n = sum(1 for line in log if json.loads(line)["tool"] == tool)
        steps = scenario.get(tool) or ["ok"]
        behaviour = steps[min(n, len(steps) - 1)]
        log.write(json.dumps({"tool": tool, "behaviour": behaviour, "argv": argv, "cwd": os.getcwd(),
                              "prompt": prompt, "pictures": GIVEN, "api_keys_seen": [k for k in API_KEYS if k in os.environ],
                              "grok_keys_seen": [k for k in GROK_KEYS if k in os.environ],
                              "grok_env": {k: v for k, v in os.environ.items() if k.startswith("GROK_") and k not in GROK_KEYS},
                              "baton_worker": os.environ.get("BATON_WORKER")}) + "\n")
    return behaviour


def sort_answer(spec):
    spec, at, names = spec.partition("@")
    about = {"areas": [n for n in names.split(",") if n]} if at else {}
    refuse, sensitive = spec.endswith("!"), {} if spec.endswith("~") else {"sensitive": spec.endswith("*")}
    route, _, other = spec.rstrip("!*~").partition("?")
    return json.dumps({"route": route, "runner_up": other or route, "sure": not other,
                       **sensitive, "refuse": refuse, "reason": "the fake sorter said so", **about})


def judge_answer(verdict):
    if verdict == "junk":
        return "I think it's probably fine."
    return json.dumps({"reason": f"the fake judge said {verdict}",
                       "verdict": {"asks": "action", "mention": "mention", "unsure": "unsure"}[verdict]})


def write_handoff(prompt, tool, behaviour, note=None):
    m = re.search(r"Handoff note: (\S+)", prompt)
    if m:
        Path(m.group(1)).write_text(note or f"Goal: the task\nDone: one edit by fake {tool} ({behaviour})\n"
                                    "Decisions: none\nNext step: finish the edit\nTests to run: npm test -- fake.test.ts\n")


def value_after(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def write(path, text):
    if text is None:
        with open(path, "a") as f:
            f.write("edited\n")
    else:
        path.write_text(text)


def emit(event):
    print(json.dumps(event), flush=True)


class Claude:
    """Prints `claude -p --output-format stream-json` events."""
    LIMIT = CLAUDE_LIMIT

    def __init__(self, argv, prompt):
        self.session = value_after(argv, "--resume") or str(uuid.uuid4())
        model = value_after(argv, "--model") or "sonnet"
        self.model = f"claude-{model}-5-5" if model == "haiku" else f"claude-{model}-5-6"
        self.json_mode = value_after(argv, "--output-format") == "json"

    def start(self):
        emit({"type": "system", "subtype": "init", "session_id": self.session,
              "model": self.step.get("ran_as", self.model), "cwd": os.getcwd()})
        if "usage" in self.step:
            windows = {name: {"utilization": used / 100, "resetsAt": int(time.time() + resets_in)}
                       for name, (used, resets_in) in self.step["usage"].items()}
            emit({"type": "rate_limit_event", "session_id": self.session,
                  "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour", "unifiedWindows": windows}})

    def edit(self, name, text=None):
        path = Path(os.getcwd(), name)
        write(path, text)
        self._tool("Edit", {"file_path": str(path)}, "ok", False)

    def command(self, cmd, code, output):
        self._tool("Bash", {"command": cmd}, output, code != 0)

    def _tool(self, name, args, result, is_error):
        tid = "toolu_" + uuid.uuid4().hex[:8]
        emit({"type": "assistant", "session_id": self.session, "message": {"role": "assistant",
              "content": [{"type": "tool_use", "id": tid, "name": name, "input": args}]}})
        emit({"type": "user", "session_id": self.session, "message": {"role": "user",
              "content": [{"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": is_error}]}})

    def finish(self, text, denials=()):
        emit({"type": "assistant", "session_id": self.session,
              "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        used = getattr(self, "used", None)
        emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": self.session,
              **self.usage({k: sum(u[k] for u in used) for k in used[0]} if used else {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 5000}),
              "permission_denials": list(denials)})
        return 0

    def usage(self, own):
        """Its own requests, and the count of everything since the session began."""
        if self.step.get("old"):
            return {"usage": own}
        kept = Path(os.environ["FAKE_DIR"], f"used-{self.session}.json")
        total = json.loads(kept.read_text()) if kept.exists() else {}

        def add(model, new, made, cached, out):
            row = total.setdefault(model, {"inputTokens": 0, "cacheCreationInputTokens": 0, "cacheReadInputTokens": 0, "outputTokens": 0})
            for k, n in zip(row, (new, made, cached, out)):
                row[k] += n
        add(self.model, own.get("input_tokens", 0), own.get("cache_creation_input_tokens", 0), own.get("cache_read_input_tokens", 0), own.get("output_tokens", 0))
        for pre in self.step.get("compacts", []):
            emit({"type": "system", "subtype": "compact_boundary", "session_id": self.session, "compact_metadata": {"trigger": "auto", "pre_tokens": pre, "post_tokens": 9000}})
            add(self.model, 100, 0, pre - 100, 700)
        if "helpers" in self.step:
            self._tool("Agent", {"description": "look around", "prompt": "look"}, "found it", False)
            new, cached, out = self.step["helpers"]
            add("claude-haiku-5-5", new, 0, cached, out)
        kept.write_text(json.dumps(total))
        return {"usage": own, "modelUsage": total}

    def fail(self, message):
        emit({"type": "assistant", "session_id": self.session, "error": "unknown",
              "message": {"role": "assistant", "content": [{"type": "text", "text": message}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": self.session,
              **self.usage({"input_tokens": 100, "output_tokens": 0})})
        return 1

    def says(self, text):
        emit({"type": "assistant", "session_id": self.session, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})

    def reads(self, name, given):
        self._tool("mcp__project__" + name, given, "1\tsoup", False)

    def requests(self, each):
        self.used = [{"input_tokens": 2, "cache_creation_input_tokens": new - 2, "cache_read_input_tokens": cached, "output_tokens": 40} for new, cached in each]
        for usage in self.used:
            for _ in range(2):  # a request with two parts is two events with the same numbers
                emit({"type": "assistant", "session_id": self.session, "message": {"role": "assistant", "usage": usage, "content": [{"type": "thinking", "thinking": ""}]}})

    def answer(self, text):
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                          "session_id": self.session, **self.usage({"input_tokens": 800, "output_tokens": 60, "cache_read_input_tokens": 0})}))
        return 0


class Grok:
    """Prints Grok Build's `streaming-messages-json` events, in the shapes real runs gave."""
    LIMIT = GROK_LIMIT

    def __init__(self, argv, prompt):
        self.session = value_after(argv, "-r") or str(uuid.uuid4())
        self.model = value_after(argv, "-m")
        self.argv = argv

    def start(self, source="oauth"):
        emit({"type": "system", "subtype": "init", "session_id": self.session, "apiKeySource": source,
              "model": self.step.get("ran_as", self.model), "cwd": os.getcwd(), "permissionMode": "dontAsk"})

    def edit(self, name, text=None):
        path = Path(os.getcwd(), name)
        write(path, text)
        self._tool("write", {"file_path": str(path), "content": text or ""},
                   json.dumps({"type": "SearchReplace", "EditsApplied": {"absolute_path": str(path)}}))

    def says(self, text):
        emit({"type": "assistant", "session_id": self.session, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})

    def opens(self, path):
        data = base64.b64encode(Path(path).read_bytes()).decode()
        self._tool("read_file", {"target_file": path}, [
            {"type": "text", "text": json.dumps({"type": "ReadFile", "ImageContent": {"data": "", "mime_type": "image/png"}})},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}])

    def command(self, cmd, code, output):  # a failed command isn't an error to Grok: only exit_code tells
        self._tool("run_terminal_command", {"command": cmd, "description": "run it"},
                   json.dumps({"type": "Bash", "output": list(output.encode()), "output_for_prompt": f"exit: {code}\n{output}",
                               "exit_code": code, "command": cmd, "signal": None, "timed_out": False}))

    def _tool(self, name, args, result, is_error=False):
        tid = "call-" + uuid.uuid4().hex[:8]
        emit({"type": "assistant", "session_id": self.session, "message": {"role": "assistant",
              "content": [{"type": "tool_use", "id": tid, "name": name, "input": args}]}})
        emit({"type": "user", "session_id": self.session, "message": {"role": "user",
              "content": [{"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": is_error}]}})

    def finish(self, text, denials=()):
        emit({"type": "assistant", "session_id": self.session,
              "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        return self._result({"subtype": "success", "is_error": False, "result": text, "stop_reason": "end_turn"},
                            {"input_tokens": 1100, "output_tokens": 200, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0}, 0)

    def fail(self, message):
        print(f"Error: {message}", file=sys.stderr)
        return self._result({"subtype": "error_during_execution", "is_error": True, "stop_reason": None, "errors": [message]},
                            {"input_tokens": 0, "output_tokens": 0}, 1)

    def cancelled(self, command, quiet=False):
        if command:
            self._tool("run_terminal_command", {"command": command},
                       json.dumps([{"type": "content", "content": {"type": "text", "text":
                                    "User cancelled the execution for tool `run_terminal_command`"}}]), True)
        if command and not quiet:
            print(f"permission required: Execute `{command}` was not run, as a headless run cannot ask for approval", file=sys.stderr)
        return self._result({"subtype": "error_during_execution", "is_error": True, "stop_reason": "cancelled", "errors": ["cancelled"]},
                            {"input_tokens": 500, "output_tokens": 50}, 0)

    def tries(self, command):
        """False if no rule covers it. A denied command gives an error result, and the turn goes on."""
        def covered(rules):
            return any(fnmatch.fnmatchcase(command, r[5:-1]) for r in rules if r.startswith("Bash("))
        flags = {name: [rule for flag, rule in zip(self.argv, self.argv[1:]) if flag == name] for name in ("--allow", "--deny")}
        settings = Path(".claude/settings.json")
        theirs = json.loads(settings.read_text())["permissions"]["allow"] if settings.exists() else []
        if covered(flags["--deny"]):
            self._tool("run_terminal_command", {"command": command}, f"Denied by permission policy: {command}", True)
        elif covered(flags["--allow"] + theirs):
            self.command(command, 0, "ran")
        else:
            return False
        return True

    def _result(self, body, usage, code):
        emit(dict({"type": "result", "session_id": self.session, "usage": usage}, **body))
        return code


class Codex:
    """Prints `codex exec --json` events."""
    LIMIT = CODEX_LIMIT

    def __init__(self, argv, prompt):
        self.argv = argv
        self.thread = argv[argv.index("resume") + 1:][-2] if "resume" in argv else str(uuid.uuid4())

    def start(self):
        emit({"type": "thread.started", "thread_id": self.thread})
        emit({"type": "turn.started"})
        self.session_file()

    def session_file(self):
        """Like the real one: the model and effort it ran with, and its plan usage if asked for."""
        if not os.environ.get("CODEX_HOME") or self.step.get("no_session_file"):
            return
        folder = Path(os.environ["CODEX_HOME"], "sessions", "2026", "12", "22")
        folder.mkdir(parents=True, exist_ok=True)
        when = time.time() - self.step.get("usage_age", 0)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(when))
        lines = [{"timestamp": stamp, "type": "turn_context",
                  "payload": {"model": self.step.get("ran_as", value_after(self.argv, "--model")),
                              "effort": self.step.get("ran_effort", value_after(self.argv, "--effort"))}}]
        if "usage" in self.step:
            minutes = {"five_hour": 300, "seven_day": 10080}
            windows = [{"used_percent": used, "window_minutes": minutes[name], "resets_at": int(when + resets_in)}
                       for name, (used, resets_in) in self.step["usage"].items()]
            lines.append({"timestamp": stamp, "type": "event_msg",
                          "payload": {"type": "token_count", "info": None,
                                      "rate_limits": {"limit_id": "codex", "primary": windows[0],
                                                      "secondary": windows[1] if len(windows) > 1 else None}}})
        self.saved = next(folder.glob(f"rollout-*{self.thread}.jsonl"), folder / f"rollout-{stamp[:19].replace(':', '-')}-{self.thread}.jsonl")
        with open(self.saved, "a") as f:
            f.write("".join(json.dumps(line) + "\n" for line in lines))

    def requests(self, each):
        if not each or not hasattr(self, "saved"):
            return
        said = [json.loads(line)["payload"] for line in self.saved.read_text().splitlines()]
        total = next((p["info"]["total_token_usage"] for p in reversed(said) if p.get("info")), {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0})
        lines = [{"type": "event_msg", "payload": {"type": "task_started"}}]
        for new, cached in each:
            last = {"input_tokens": new + cached, "cached_input_tokens": cached, "output_tokens": 40}
            total = {k: total[k] + last[k] for k in total}
            lines += [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total, "last_token_usage": last}}}] * 2
        self.total = total
        with open(self.saved, "a") as f:
            f.write("".join(json.dumps(line) + "\n" for line in lines))

    def edit(self, name, text=None):
        path = Path(os.getcwd(), name)
        write(path, text)
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "file_change", "status": "completed",
                                                  "changes": [{"path": str(path), "kind": "update"}]}})

    def command(self, cmd, code, output):
        emit({"type": "item.completed", "item": {"id": "item_2", "type": "command_execution", "command": cmd,
                                                  "aggregated_output": output, "exit_code": code, "status": "completed"}})

    def says(self, text):
        emit({"type": "item.completed", "item": {"id": "item_5", "type": "agent_message", "text": text}})

    def reads(self, name, given):
        item = {"id": "item_4", "type": "mcp_tool_call", "server": "project", "tool": name, "arguments": given, "result": None, "error": None}
        emit({"type": "item.started", "item": dict(item, status="in_progress")})
        emit({"type": "item.completed", "item": dict(item, status="completed", result={"content": [{"type": "text", "text": "1\tsoup"}]})})

    def finish(self, text, denials=()):
        emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": text}})
        emit({"type": "turn.completed", "usage": getattr(self, "total", None) or self.session_total()})
        return 0

    def session_total(self):
        """Like the real one: a resumed session's total has its earlier turns in it."""
        kept = Path(os.environ["FAKE_DIR"], f"thread-{self.thread}.json")
        turns = 1 + (json.loads(kept.read_text()) if kept.exists() else 0)
        kept.write_text(json.dumps(turns))
        return {"input_tokens": 5500 * turns, "cached_input_tokens": 4000 * turns, "output_tokens": 400 * turns}

    def fail(self, message):
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1

    def answer(self, text):
        out_file = value_after(self.argv, "-o")
        if out_file:
            Path(out_file).write_text(text)
        if "--json" in self.argv:  # events then, and the answer only among them and in the file
            self.says(text)
            emit({"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 200, "output_tokens": 50}})
        else:
            print(text)
        return 0
