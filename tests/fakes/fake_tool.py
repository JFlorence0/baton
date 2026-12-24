"""A pretend `claude` or `codex`, so tests cost nothing.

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

What the tool reports about itself: "ran_as" is the model it says it ran (and "ran_effort", for
codex). "usage": {"five_hour": [percent used, seconds until it resets], "seven_day": [...]} makes
it report plan usage: claude as a rate_limit_event, codex as a rate_limits line in its session
file, "usage_age" seconds ago. The pretend codex writes a session file only when CODEX_HOME is set,
so it never touches a real one, and "no_session_file": true leaves it out.

Baton's usage check (a claude call with stream-json and no tools) takes its steps from the "check"
list instead, and is logged as tool "check": "ok" answers OK (with "usage" to report plan usage),
"limit" and "error" fail.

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
  sort:ROUTE       answer a sorting call with ROUTE, sure
  sort:ROUTE?OTHER answer a sorting call unsure between ROUTE and OTHER (sort:ROUTE! also says refuse)
                   (sort:ROUTE@a,b also says the task is about areas a and b; sort:ROUTE@ says none)
  judge:asks       answer the refusal check: the task asks for the action (judge:mention: it only
                   mentions it; judge:unsure: can't tell; judge:junk: an answer that isn't the JSON asked for)
"""
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

API_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")
CLAUDE_LIMIT = "You've hit your limit · resets 3pm (UTC)"
CODEX_LIMIT = "You've hit your usage limit. Upgrade to Pro or try again at 6:12 PM."


def main(tool):
    argv = sys.argv[1:]
    prompt = sys.stdin.read()
    check = tool == "claude" and "--tools" in argv and value_after(argv, "--output-format") == "stream-json"
    step = next_behaviour("check" if check else tool, argv, prompt)
    step = step if isinstance(step, dict) else {"do": step}
    behaviour = step["do"]
    out = Claude(argv, prompt) if tool == "claude" else Codex(argv, prompt)
    out.step = step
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
    if behaviour in ("limit", "error", "overloaded"):
        out.start()
        return out.fail({"limit": out.LIMIT, "error": "Error: worker crashed: TypeError in fake",
                         "overloaded": "API Error: 529 Overloaded. Please try again."}[behaviour])
    if behaviour == "gives_up":
        out.start()
        write_handoff(prompt, tool, behaviour)
        return out.finish("I couldn't complete the split.\n\nRESULT: not finished: the file is too long to move by hand\nCHECKS: none")
    if behaviour == "slow":
        time.sleep(1)
    out.start()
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
    if behaviour == "limit_midway":
        return out.fail(out.LIMIT)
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
                              "prompt": prompt, "api_keys_seen": [k for k in API_KEYS if k in os.environ],
                              "baton_worker": os.environ.get("BATON_WORKER")}) + "\n")
    return behaviour


def sort_answer(spec):
    spec, at, names = spec.partition("@")
    about = {"areas": [n for n in names.split(",") if n]} if at else {}
    refuse = spec.endswith("!")
    route, _, other = spec.rstrip("!").partition("?")
    return json.dumps({"route": route, "runner_up": other or route, "sure": not other,
                       "sensitive": False, "refuse": refuse, "reason": "the fake sorter said so", **about})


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
        emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": self.session,
              "usage": {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 5000},
              "permission_denials": list(denials)})
        return 0

    def fail(self, message):
        emit({"type": "assistant", "session_id": self.session, "error": "unknown",
              "message": {"role": "assistant", "content": [{"type": "text", "text": message}]}})
        emit({"type": "result", "subtype": "success", "is_error": True, "result": message, "session_id": self.session,
              "usage": {"input_tokens": 100, "output_tokens": 0}})
        return 1

    def answer(self, text):
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                          "session_id": self.session}))
        return 0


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
        with open(folder / f"rollout-{stamp[:19].replace(':', '-')}-{self.thread}.jsonl", "a") as f:
            f.write("".join(json.dumps(line) + "\n" for line in lines))

    def edit(self, name, text=None):
        path = Path(os.getcwd(), name)
        write(path, text)
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "file_change", "status": "completed",
                                                  "changes": [{"path": str(path), "kind": "update"}]}})

    def command(self, cmd, code, output):
        emit({"type": "item.completed", "item": {"id": "item_2", "type": "command_execution", "command": cmd,
                                                  "aggregated_output": output, "exit_code": code, "status": "completed"}})

    def finish(self, text, denials=()):
        emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": text}})
        emit({"type": "turn.completed", "usage": {"input_tokens": 5500, "cached_input_tokens": 4000, "output_tokens": 400}})
        return 0

    def fail(self, message):
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1

    def answer(self, text):
        out_file = value_after(self.argv, "-o")
        if out_file:
            Path(out_file).write_text(text)
        print(text)
        return 0
