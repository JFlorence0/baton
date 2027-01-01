"""Run one attempt with one worker, read its events as they arrive, and say how it ended.

Outcomes: done, not_finished, checks_failed, needs_decision, limit, error, interrupted, and for Grok also
too_many_requests (asked too often, which passes; never a used-up plan) and refused_command (which ends its turn).
With pictures there is one more: cant_see, when the worker couldn't look at them all.
And missing: it couldn't finish because a tool, browser, database or permission isn't there. When all that is left is tests that
Codex's sandbox stopped, blocked.py makes that done, and baton runs them itself.
"""
import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import chatsize, footprint, jobs, limits, local_log, local_queue, measurements, ollama_worker, qwen_log, qwen_repair, reader, runs, shortcuts, testruns, tools

CANT_SEE = re.compile(r"^[\s*_`]*CANT_SEE_PICTURES\b[\s*_`:]*(.*)$", re.M)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
GROK_EDITS = {"search_replace", "write"}
REFUSED = re.compile(r"^permission required: (.*?) was not run\b[^\n]*", re.M | re.S)
HEREDOC = testruns.HEREDOC
SHELL_TEST = re.compile(r"(^|[;&|(]|\b(?:if|while|then|do))\s*test\s+(!\s*)?-[a-zA-Z]\b")
DENIED = re.compile(r"permission for this tool use was denied|requested permissions to use|haven't granted", re.I)
BLOCKED = re.compile(r"operation not permitted|sandbox|read-only file system|permission denied|"
                     r"could not resolve host|network is unreachable", re.I)


class UnsafeTransfer(Exception):
    """The previous attempt's files cannot be handed over safely."""


def attempt(run, key, plan, prompt, session, cfg, turn=None, shown=(), live=None, fixes=False, *,
            worker_scope=tools.PROJECT_EDITS, trial_event=None, dispatch_reason="", request=None, repair=None):
    """shown is the names of the run's pictures to give it now. live counts what changed meanwhile (changes.Live). fixes is for
    a turn on what the review found."""
    project = Path(run.state["project"])
    s = run.state
    exact = s.get("exact_replacement")
    readonly = exact and plan["tool"] != "ollama"
    if readonly:
        session = None
    files = [run.picture(name) for name in shown]
    cmd = tools.worker_command(plan, project, run.dir, cfg, session, files, bool(s.get("plan_only")), worker_scope=worker_scope,
                               **({"exact": exact} if exact else {}), **({"repair": repair} if repair else {}))
    att = {"n": len(s["attempts"]) + 1, "plan": key, "tool": plan["tool"], "model": plan["model"],
           "effort": plan["effort"], "model_id": None, "started": runs.now(), "session": session,
           "tokens": {"input": 0, "output": 0, "cached": 0}, "files": [], "tests": [], "messages": [], "said_at": [],
           "errors": [], "blocked": [], "actions": [], "not_run": [], "outcome": None, "detail": ""}
    att["launched"] = False
    previous = s["attempts"][-1] if s["attempts"] else None
    changed = previous and any(previous.get(k) != att[k] for k in ("plan", "tool", "model"))
    att["role"] = "correction" if fixes else "takeover" if changed else "retry" if previous else "worker"
    if dispatch_reason:
        att["dispatch_reason"] = dispatch_reason
    if shown:
        att["pictures"] = list(shown)
    att["savings"] = dict(cfg["savings"])  # which were on, so jobs with and without one can be compared
    if fixes:
        att["fixes"] = True
    if trial_event is not None:
        att.update(trial=trial_event, trial_targets=list(worker_scope["targets"]))
    if plan["tool"] == "ollama":
        att["stopped"] = None  # a stop code, when the runner couldn't go on
        att["local_run"] = local_log.start(plan, cfg)
        s.setdefault("timing", {"version": 1}).setdefault("local_ready", measurements.now())
    if (run.dir / "stop").exists() or request and request.cancelled():
        raise KeyboardInterrupt
    grok = plan["tool"] == "grok"
    run.keep_tasks()
    events = {"claude": ClaudeEvents, "codex": CodexEvents, "grok": GrokEvents, "ollama": OllamaEvents}[plan["tool"]](att, project, run.dir, cfg)
    if plan["tool"] == "codex":
        events.earlier = s["attempts"][:]
        events.session = session
    if plan["tool"] == "claude":
        events.before = used_before(s["attempts"], session)
    if grok:
        run.lend_note()
        events.note_dir = os.path.realpath(run.note_for("grok").parent)
        events.unseen = {os.path.realpath(run.picture(name)): name for name in shown}
    (run.dir / f"attempt-{att['n']}.prompt.txt").write_text(prompt)
    stderr_path = run.dir / f"attempt-{att['n']}.stderr"
    given = tools.stdin_for(plan, prompt, files)
    cwd = project
    if readonly:
        cwd = runs.home() / "app" / "desk"
        cwd.mkdir(parents=True, exist_ok=True)
    with open(stderr_path, "w") as stderr:
        if previous and previous["tool"] == "ollama" and plan["tool"] != "ollama":
            if problem := footprint.transfer_problem(run, previous):
                raise UnsafeTransfer(problem)
        if (run.dir / "stop").exists() or request and request.cancelled():
            raise KeyboardInterrupt
        if request and request.remaining() == 0:
            request.reason = "queue_expired"
            request.info["bypass"] = True
            return None
        s["attempts"].append(att)
        if not request:
            run.save()
        started = measurements.now()
        try:
            proc = tools.launch(plan["tool"], cmd, cwd=cwd, env=tools.clean_env(plan["tool"]), stdin=subprocess.PIPE,
                                umask=tools.USER_UMASK, stdout=subprocess.PIPE, stderr=stderr, text=True,
                                start_new_session=bool(request))
        except tools.ProviderOff:
            s["attempts"].pop()
            run.save()
            raise
        except OSError as e:
            if trial_event is None:
                if plan["tool"] == "ollama":
                    att["stopped"] = "tool_error"
                    run.save()
                raise
            att.update(outcome="error", detail=f"the local worker could not start ({e.strerror or type(e).__name__})",
                       ended=runs.now(), counted=True, stopped="tool_error")
            trial_event["stopped"] = att["stopped"]
            local_log.finish(att)
            run.save()
            return att
        measurements.begin(att, started)
        att["launched"] = True
        if plan["tool"] == "ollama":
            qwen_log.launched(att)
        if request:
            att["local_session"] = request.launched(proc.pid, started)
            att["timing"]["remaining"] = request.info["remaining_at_start"]
        att["pid"], att["pid_started"] = proc.pid, runs.started_at(proc.pid)  # so `baton stop` only ever stops this one
        if plan["tool"] != "ollama":
            local_log.took_over(s, plan)
        run.write_state()  # even a silent worker is an attempt
        if previous and plan["tool"] != "ollama":
            qwen_log.capture(s)
        if turn and grok:
            turn.worker(proc.pid)
        try:
            if not request:
                try:
                    proc.stdin.write(given)
                    proc.stdin.close()
                except BrokenPipeError:
                    pass  # it stopped before reading the task; its error output says why
            for line in local_queue.stream(proc, given, request, att) if request else proc.stdout:
                run.log_event(att["n"], line)
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    att["errors"].append(line.strip())  # a stray line on stdout is usually an error
                    continue
                if not isinstance(event, dict):
                    continue
                if repair and event.get("type") == "ollama.repair":
                    qwen_repair.receive(trial_event, event, request)
                before = len(att["actions"])
                events.feed(event)
                if readonly and (att["actions"] or more_than_reading(event, ("read_file",))):
                    att["errors"].append("The exact replacement worker attempted to use tools beyond reading the named files.")
                    att["scope_refused"] = True
                    jobs.stop_worker(att)
                    break
                edited = [x["edit"] for x in att["actions"][before:] if "edit" in x]
                footprint.saw(run, att, edited)
                footprint.began(run, att, *events.under_way())
                if live and edited:
                    live.changed.set()
                att["said_at"] += [time.time()] * (len(att["messages"]) - len(att["said_at"]))
                if events.session:
                    run.state["sessions"][key] = att["session"] = events.session
                if grok:
                    run.collect_note()
                    if ("not_on_plan" in att or "blind" in att) and proc.poll() is None:
                        proc.terminate()
                run.save()
            code = proc.wait() if not request or att.get("exit_confirmed") else -1
            measurements.end(att)
        except KeyboardInterrupt:
            jobs.stop_worker(att)  # really gone, with what it started, before anything else touches the project
            if proc.poll() is None:
                proc.kill()
            measurements.end(att)
            if plan["tool"] == "codex" and events.session and not events.totals:
                events.use(chatsize.codex_total(events.session))
                events.totals = False  # an interrupted snapshot may still omit the last request
            footprint.cut_off(run, att)
            if grok:
                run.collect_note(done=True)
            att["outcome"], att["detail"], att["ended"] = "interrupted", "stopped before it finished", runs.now()
            att["counted"] = events.totals
            qwen_repair.finish(run, att)
            local_log.finish(att)
            run.save()
            qwen_log.capture(s)
            raise
        finally:
            if request and proc.poll() is None and request.reason != "unconfirmed":
                jobs.stop_worker(att)
                proc.poll()
            proc.stdin.close()
            proc.stdout.close()
    if not request or att.get("exit_confirmed"):
        footprint.cut_off(run, att)
    if request and request.reason:
        for command, checks in events.checks.items():
            if checks:
                att.setdefault("interrupted_checks", []).append(command[:500])
                for check in checks:
                    check.update(ended=measurements.now(), outcome="interrupted")
        att.update(ended=runs.now(), counted=events.totals)
        if request.reason == "runtime_expired":
            att.update(outcome="error", stopped="timed_out", detail=local_queue.LIMIT)
        else:
            att.update(outcome="interrupted", stopped=request.reason, detail="Local work was interrupted")
        if trial_event is not None:
            trial_event["stopped"] = att["stopped"]
        qwen_repair.finish(run, att)
        local_log.finish(att)
        run.save()
        return att
    if plan["tool"] == "ollama" and not events.complete:
        if not att["errors"]:
            from . import ollama
            att["errors"].append(f"Ollama {plan['model']} at http://{ollama.HOST}:{ollama.PORT}{ollama.CHAT}: {ollama.PROTOCOL}")
        if trial_event is None:
            att["messages"], att["said_at"] = [], []
        if code >= 0:  # below zero it was ended from outside, which isn't the runner's error
            att["stopped"] = att["stopped"] or "tool_error"
        code = 1
    if plan["tool"] == "codex" and events.session:
        att["model_id"], att["confirmed_effort"] = codex_session_model(events.session)
        if not events.totals:  # a partial session snapshot doesn't establish the final usage
            events.use(chatsize.codex_total(events.session))
            events.totals = False
    att["counted"] = events.totals
    if grok:
        run.collect_note(done=True)
    judge(att, code, stderr_path.read_text(), cfg)
    if exact:
        finish_exact(run, att, exact, project, readonly)
        if request and request.remaining() == 0:
            request.reason = "runtime_expired"
            att.update(outcome="error", stopped="timed_out", detail=local_queue.LIMIT)
    if att.get("scope_refused"):
        att["stopped"] = att.get("stopped") or "outside_files"
    if trial_event is not None:
        trial_event["stopped"] = att["stopped"]
    if run.state.get("pictures"):
        look_at_sight(att, events.unseen)
    att["ended"] = runs.now()
    qwen_repair.finish(run, att)
    local_log.finish(att)
    run.save()
    if not request:  # supervised local attempts are finalized after releasing the queue
        qwen_log.capture(s)
    return att


def finish_exact(run, att, exact, project, readonly):
    """Baton owns the hosted write. Verify exact bytes before reviews, trial grades or completion."""
    if att["outcome"] != "done":
        return
    record = att["verification"] = {"version": 1, "kind": "exact_replacement", "started": measurements.now()}
    try:
        root = reader.Project(project, tools.baton_home())
        completed = {action["edit"] for attempt in run.state["attempts"] for action in attempt["actions"] if "edit" in action}
        if completed - exact["files"].keys():
            raise reader.No("The worker reported changes outside the named files.")
        if readonly:
            if att.get("fixes"):
                raise reader.No("Review findings need a separate job for changes beyond the submitted replacement.")
            for path in shortcuts.pending(root, exact, completed):
                if (run.dir / "stop").exists():
                    raise KeyboardInterrupt
                footprint.began(run, att, [path])
                ollama_worker.edit(root, path, exact["old"], exact["new"], scoped=True, expected=exact["files"][path])
                att["actions"].append({"t": time.time(), "edit": path})
                if path not in att["files"]:
                    att["files"].append(path)
                footprint.saw(run, att, [path])
                run.save()
                completed.add(path)
        if not set(exact["files"]) <= completed:
            raise reader.No("The worker did not report an exact edit for every named file.")
        shortcuts.verify(root, exact)
        record["outcome"] = "passed"
    except (reader.No, OSError, UnicodeError) as e:
        record["outcome"] = "failed"
        att.update(outcome="not_finished", detail=f"Exact replacement: {e}")
    except KeyboardInterrupt:
        record["outcome"] = "interrupted"
        att.update(outcome="interrupted", detail="stopped during the exact replacement check")
        raise
    finally:
        footprint.cut_off(run, att)
        record["ended"] = measurements.now()


def more_than_reading(event, allowed=tools.READER_TOOLS):
    """For the chat and the reviewer: whether a tool says it has, or used, anything besides reader.py's `allowed` tools. The
    command turns all of it off; this notices if a new version of the tool ever brings something back."""
    if event.get("type") == "system" and event.get("subtype") == "init":
        return bool(set(event.get("tools") or []) - {f"mcp__project__{t}" for t in allowed})
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    return item.get("type") == "web_search" or (item.get("type") == "mcp_tool_call" and
            (item.get("server") != "project" or (allowed == ("read_file",) and item.get("tool") != "read_file")))


def used_before(earlier, session):
    """What a Claude session had used when this attempt began: {model: tokens}. Claude's own count goes on over the
    whole session. None when an attempt in it didn't leave one, so what this one adds can't be told."""
    same = [a for a in earlier if session and a.get("session") == session]
    return same[-1].get("session_usage") if same else {}


RESULT = re.compile(r"^[\s*_`]*RESULT:[\s*_`]*(finished|not[ _]finished)\b[\s*_`]*[:.,-]?[ \t]*(.*)$", re.M | re.I)


def judge(att, exit_code, stderr, cfg):
    """Decide how the attempt ended. Limits are looked for only in error output, never in the model's text."""
    if att["tool"] == "grok" and stopped_early(att, exit_code, stderr):
        return
    final = att["messages"][-1] if att["messages"] else ""
    told_next(att, final)
    said = SUMMARY.findall(final)
    if said:
        att["summary"] = said[-1][:400]
    error_text = "\n".join(att["errors"] + [stderr])
    # Tests the worker couldn't run here: never counted as passed, always listed for the user.
    said = [re.sub(r"^`(.*)`$", r"\1", v) for v in closing_lines(final, "NOT_RUN")]
    blocked = [runs.plain(t["command"]) for t in att["tests"] if t.get("blocked")]
    att["not_run"] = testruns.suggestions(said + blocked, cfg["test_command_pattern"])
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
    if att["outcome"] == "done" and att.get("scope_refused"):
        att["outcome"], att["detail"] = "not_finished", "attempted an edit outside the approved files"
    gave_up = RESULT.findall(final)
    if att["outcome"] == "done" and gave_up and gave_up[-1][0].lower() != "finished":
        att["outcome"], att["detail"] = "not_finished", gave_up[-1][1].strip()[:300] or "it didn't say why"
    if att["outcome"] != "done" or not gave_up:  # one that says it finished, with nothing failing, did
        said = [x for x in re.findall(r"^[ \t*_`]*MISSING:[ \t*_]*(\S.*?)[ \t*_]*$", final, re.M) if not re.match(r"(none|nothing|n/a|no|-)?[\s.]*(\(|$)", x, re.I)]
        if not said and att["outcome"] == "not_finished" and isnt_there(att["detail"]):
            said = [att["detail"]]  # it said so in its own words
        if said:
            att["outcome"], att["detail"], att["missing"] = "missing", "; ".join(said)[:300], [x[:300] for x in said]


THING = (r"(?:browsers?|chrome|chromium|playwright|puppeteer|simulators?|emulators?|xcode|postgres(?:ql)?|mysql|redis|sqlite|databases?|docker|"
         r"containers?|pytest|node|npm|cargo|nginx|network|internet|localhost|credentials?|passwords?|log ?in|api keys?|sandbox|permissions?|tools?|commands?|scripts?)")
LACK = (r"(?:is(?:n['’]t| not) (?:there|here|installed|available|running|allowed|permitted|reachable)|(?:not|never) (?:installed|available|running|allowed|permitted|reachable)|"
        r"(?:is|was|were|are|being)? ?(?:missing|unavailable|denied|blocked)|(?:launch )?failure|(?:couldn['’]t|could not|can['’]t|cannot) (?:start|launch|be (?:started|launched|reached)))")
NOT_THERE = re.compile(rf"\b(?:no|without(?: a| an)?|missing(?: a| an)?|(?:needs?|requires?)(?: to run with)?(?: a| an)?(?: (?:local|running|real))+) (?:\w+ )?{THING}\b"
                       rf"|\b{THING}\b[^.;,]{{0,30}}?\b{LACK}|\b(?:blocked|prevented|stopped|denied) by (?:the |a )?(?:\w+ )?{THING}\b"
                       r"|\b(?:couldn['\u2019]?t|could not|can['\u2019]?t|cannot) (?:be )?(?:run|done) here\b", re.I)


def isnt_there(why):
    """Whether a worker's reason for not finishing is that something isn't there. Careful on purpose: anything else, like
    work that was too hard, still goes to a stronger model."""
    return bool(NOT_THERE.search(why)) and not re.search(r"\bstronger (?:model|worker)", why, re.I)


def look_at_sight(att, unseen):
    """A worker that didn't see the pictures hasn't done, asked or failed anything that counts."""
    if "blind" in att:  # baton stopped it
        att["outcome"], att["detail"] = "cant_see", att["blind"]
    elif att["outcome"] in ("done", "needs_decision", "not_finished", "missing", "checks_failed"):
        said = CANT_SEE.search(att["messages"][-1] if att["messages"] else "")
        if said or unseen:
            att["outcome"] = "cant_see"
            att["detail"] = f"it said it can't see them ({said.group(1).strip()[:200] or 'not which'})" if said else f"it never opened {', '.join(unseen.values())}"


def stopped_early(att, exit_code, stderr):
    """Grok only: True, with the outcome set, unless its turn really finished. Exit code 0 isn't enough,
    because a turn that a refused command cancelled ends with it too."""
    refused = list(dict.fromkeys(REFUSED.findall(stderr)))
    if not refused and att.get("stop_reason") == "cancelled" and "refused" in att:
        refused = [att["refused"]]  # it ended the turn, but stderr didn't name it
    att["blocked"] += [said for said in (f"permission denied: {what[:200]}" for what in refused) if said not in att["blocked"]]
    if "not_on_plan" in att:
        why = "; ".join(dict.fromkeys(att["errors"] + [x for x in stderr.splitlines() if x.strip()]))
        att["outcome"] = "error"
        att["detail"] = (f"Grok didn't say it was using your Grok login (it said '{att['not_on_plan']}', not 'oauth'), so baton "
                         "stopped it. Sign in with `grok login`, and take any API key out of Grok's settings"
                         + (f". Grok also said: {why}" if why else ""))[:300]
        return True
    if att.get("finished") and exit_code == 0:
        return False
    error_text = "\n".join(att["errors"] + [REFUSED.sub("", stderr)])  # not the refused command's own words
    often = limits.asked_too_often("grok", error_text)
    hit = None if often else limits.detect("grok", error_text)
    if often:
        att["outcome"], att["detail"] = "too_many_requests", often[:300]
    elif hit:
        att["outcome"], att["limit"] = "limit", hit
    elif refused:
        att["outcome"], att["detail"] = "refused_command", "; ".join(refused)[:500]
    else:
        said = [x.strip() for x in error_text.splitlines() if x.strip()]
        att["outcome"] = "error"
        att["detail"] = ("Grok's turn was cancelled before it finished" if att.get("stop_reason") == "cancelled" else
                         said[-1][:300] if said else f"Grok stopped without a result (exit code {exit_code})")
    return True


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


SUMMARY = re.compile(r"^[ \t*_`]*SUMMARY:[ \t*_]*(\S.*?)[ \t*_]*$", re.M)
BOOKKEEPING = re.compile(r"^[ \t]*(RESULT|CHECKS|ALREADY_FAILING|RUN_YOURSELF|NOT_RUN|MISSING|DECIDED|MIGRATION|CHANGES_NEXT):.*$\n?|^[ \t]*```[ \t]*baton-plan\b(?s:.*?)(?:^[ \t]*```[ \t]*$\n?|\Z)|^[ \t*_`]*SUMMARY:.*$\n?|^[ \t*_`-]*REVIEW[ \t]+\d+[ \t*_`]*:[ \t*_`]*(?i:fixed|rejected)\b.*$\n?", re.M)


def answer_text(text):
    """The worker's final answer for a person: without the closing lines baton reads and reports itself."""
    said = re.sub(r"\n{3,}", "\n\n", BOOKKEEPING.sub("", text or "")).strip()
    return said or "\n".join(SUMMARY.findall(text or "")[-1:])  # when that one sentence is all it wrote


def told_next(att, final):
    """What a worker in a chat that keeps going says besides how it went: what it chose for you, the migrations it wrote and
    didn't run, and what it found that changes the parts after it."""
    for key, label in (("decided", "DECIDED"), ("changes_next", "CHANGES_NEXT")):
        said = [v[:400] for v in closing_lines(final, label) if not re.fullmatch(r"(none|nothing)\W*", v, re.I)]
        if said:
            att[key] = said
    lines = re.findall(r"^\s*MIGRATION:\s*(.+)$", final, re.M)
    if lines:  # an empty list is its word that there is none
        att["migrations"] = [{"file": bare(name), "command": bare(command)} for name, _, command in (line.partition("|") for line in lines)
                             if not re.fullmatch(r"\W*(none|n/a|nothing)?\W*(\(.*)?", line_of(name), re.I)]


def line_of(text):
    return " ".join(text.split())


def bare(text):
    return re.sub(r"^`(.*)`$", r"\1", line_of(text))


def closing_lines(text, label):
    values = [v.strip() for v in re.findall(rf"^\s*{label}:\s*(.+)$", text, re.M)]
    return [v for v in values if not re.match(r"(none|n/a|-)?\s*(\(|$)", v, re.I)]


class Events:
    """Turns one tool's events into the same few facts: session, files, tests, messages, tokens, errors."""
    sandboxed = False  # Codex runs commands in a sandbox; Claude's commands are gated by permissions instead
    totals = False  # whether the tool gave its token totals. Without them, some of what it used isn't known
    unseen = {}  # pictures Grok still has to open: file -> name. Claude and Codex are handed theirs

    def __init__(self, att, project, run_dir, cfg):
        self.att, self.project, self.run_dir, self.session = att, project, str(run_dir), None
        self.test_pattern = re.compile(cfg["test_command_pattern"], re.I)
        self.expected = cfg.get("expected_claude_models", {})
        self.pending = {}  # calls that haven't come back yet: id -> (tool, what it was given)
        self.checks = {}

    def doing(self, name, args):
        """What the worker has just begun, for "Working". Whatever comes back from it puts an end to it."""
        args = args if isinstance(args, dict) else {}
        path = args.get("file_path") or args.get("notebook_path") or args.get("target_file") or args.get("path")
        if args.get("command"):
            command = str(args["command"])
            if self.is_test(HEREDOC.sub("", runs.plain(command))):
                check = {"started": measurements.now()}
                self.checks.setdefault(command, []).append(check)
                self.att.setdefault("verification", {"version": 1, "checks": []})["checks"].append(check)
            what = "Running " + " ".join(HEREDOC.sub("", runs.plain(str(args["command"]))).split())[:160]
        elif path:
            path = os.path.relpath(path, self.project) if os.path.isabs(str(path)) else str(path)
            if path.startswith(".."):
                return  # its note or its task list
            what = ("Editing " if name in EDIT_TOOLS | GROK_EDITS else "Reading ") + path[:160]
        else:
            what = "Searching the project" if name in ("Grep", "Glob", "grep", "list_dir") else ""
        self.att["now"] = what

    def touched(self, path):
        if path.startswith(self.run_dir):  # baton's own files, like the handoff note
            return
        path = os.path.relpath(path, self.project) if os.path.isabs(path) else path
        self.att["actions"].append({"t": time.time(), "edit": path})
        if path not in self.att["files"]:
            self.att["files"].append(path)

    def under_way(self):
        """(files that edits which haven't come back yet are changing, files that such commands are changing)."""
        edits, commands = [], []
        for name, args in self.pending.values():
            args = args if isinstance(args, dict) else {}
            if name in EDIT_TOOLS | GROK_EDITS:
                edits.append(str(args.get("file_path") or args.get("notebook_path") or "?"))
            elif name == "file_change":
                edits += [str(c.get("path", "?")) for c in args.get("changes") or []]
            elif args.get("command"):
                commands += self.writes(HEREDOC.sub("", runs.plain(str(args["command"]))))
        return edits, commands

    def writes(self, visible):
        """The files a shell command changes, as far as its words say: it leaves no edit event."""
        at = re.match(r"\s*cd\s+(['\"]?)([^\s'\";&|]+)\1\s*(?:&&|;|\n)", visible)  # paths after it start there
        at = os.path.join(self.project, os.path.expanduser(at.group(2)) if at else "")
        wrote = [p for p in shell_writes(visible) if not os.path.isdir(os.path.join(at, p))]
        return list(dict.fromkeys(os.path.normpath(os.path.join(at, p)) for p in wrote + moved(visible, at)))

    def is_test(self, visible):
        return bool(self.test_pattern.search(SHELL_TEST.sub(" ", visible)))

    def ran(self, command, failed, output, blocked=None):
        # Text inside heredocs is data (often the handoff note), not commands.
        visible = HEREDOC.sub("", runs.plain(command))
        is_test = self.is_test(visible)
        if not blocked:
            for path in self.writes(visible):
                self.touched(path)
            self.att["actions"].append({"t": time.time(), "ran": visible.strip()[:160], "failed": bool(failed), "test": is_test})
        if blocked is None:  # Only external CLIs need a guess from their output.
            blocked = bool(failed and BLOCKED.search(output or ""))
        if is_test:
            if self.checks.get(command):
                check = self.checks[command].pop(0)
            else:
                check = {}
                self.att.setdefault("verification", {"version": 1, "checks": []})["checks"].append(check)
            check.update(ended=measurements.now(), outcome="blocked" if blocked and self.sandboxed else "failed" if failed else "passed")
            test = {"command": command[:500], "failed": bool(failed),
                    "before_edits": not self.att["files"], "output_tail": (output or "")[-800:], "found": testruns.read(output)}
            if blocked and self.sandboxed:
                test["blocked"] = True  # listed as not run, never as passed or failed
            self.att["tests"].append(test)
        if blocked and not (is_test and self.sandboxed):
            self.att["blocked"].append(f"sandbox blocked: {command[:200]}")


class ClaudeEvents(Events):
    before = {}  # what its session had used already, per model; None when that isn't known

    def __init__(self, *a):
        super().__init__(*a)
        self.helped, self.squeezed = False, 0  # whether helper agents ran, and the tokens each compaction read

    def feed(self, e):
        kind = e.get("type")
        self.helped = self.helped or bool(e.get("parent_tool_use_id"))
        if kind == "system" and e.get("subtype") == "compact_boundary":
            self.squeezed += (e.get("compact_metadata") or {}).get("pre_tokens") or 0
        elif kind == "system" and e.get("subtype") == "init":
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
                    self.helped = self.helped or part.get("name") in ("Agent", "Task")
                    self.doing(*self.pending[part.get("id")])
        elif kind == "user":
            self.att["now"] = ""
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
            for k, n in (tools.claude_tokens(e.get("usage")) or {}).items():
                self.att["tokens"][k] += n
            self.beyond(tools.per_model(e.get("modelUsage")))
            if not e.get("usage") and not e.get("modelUsage"):
                self.totals = False
            text = e.get("result") or ""
            if e.get("is_error") or e.get("subtype") != "success":
                self.att["errors"].append(text or e.get("subtype", "error"))
            elif text.strip() and (not self.att["messages"] or self.att["messages"][-1] != text):
                self.att["messages"].append(text)
            for d in e.get("permission_denials") or []:
                args = d.get("tool_input") or {}
                what = args.get("command") or args.get("file_path") or ""
                self.att["blocked"].append(f"permission denied: {d.get('tool_name')}({what[:150]})")


    def beyond(self, session):
        """What Claude used and left out of its `usage`: compaction and helper agents. session is its own count of
        everything, per model, since the session began. Helpers include the small calls it makes by itself."""
        if not session:
            self.totals = not any(self.att["tokens"].values())  # it says nothing, which is right when it used nothing
            if self.totals:
                self.att["extra"] = {"compaction": dict(NOTHING), "helpers": dict(NOTHING)}
                self.att["session_usage"] = self.before
            return
        self.att["session_usage"] = session
        if self.before is None:
            return
        self.totals = True
        main = (self.att.get("model_id") or "?").split("[")[0]
        own, others = dict(NOTHING), dict(NOTHING)
        for model, now in session.items():
            was = self.before.get(model) or NOTHING
            was = was if all(now[k] >= was[k] for k in now) else NOTHING  # its count began again
            for k in now:
                (own if model.split("[")[0] == main else others)[k] += now[k] - was[k]
        own = {k: max(0, own[k] - self.att["tokens"][k]) for k in own}
        if not self.squeezed:
            compaction = dict(NOTHING)
        elif not self.helped:
            compaction = own
        else:  # both are in the same number, and each compaction said how much it read
            cached = min(own["cached"], self.squeezed)
            compaction = {"input": min(own["input"], self.squeezed - cached), "cached": cached, "output": 0}
        self.att["extra"] = {"compaction": compaction, "helpers": {k: others[k] + own[k] - compaction[k] for k in own}}


NOTHING = {"input": 0, "cached": 0, "output": 0}


class GrokEvents(ClaudeEvents):
    """Grok's events have Claude's shape, with its own tool names and results that are JSON text."""
    note_dir = None

    def __init__(self, *a):
        super().__init__(*a)
        self.first = True

    def feed(self, e):
        kind = e.get("type")
        if self.first:  # anything but your Grok login could be billed, so this comes before all else
            self.first = False
            if not (kind == "system" and e.get("subtype") == "init" and e.get("apiKeySource") == "oauth"):
                self.att["not_on_plan"] = str(e.get("apiKeySource") or "nothing")
        if "not_on_plan" in self.att:
            self.att["errors"] += [str(x) for x in e.get("errors") or []]
        elif kind == "user":
            self.att["now"] = ""
            content = e.get("message", {}).get("content", [])
            for part in content if isinstance(content, list) else []:
                if part.get("type") == "tool_result":
                    self.used(*self.pending.pop(part.get("tool_use_id"), (None, {})), part)
        elif kind == "result":
            usage = e.get("usage") or {}
            for ours, theirs in (("input", "input_tokens"), ("input", "cache_creation_input_tokens"),
                                 ("cached", "cache_read_input_tokens"), ("output", "output_tokens")):
                self.att["tokens"][ours] += usage.get(theirs) or 0
            self.totals = bool(usage)
            self.att["stop_reason"] = e.get("stop_reason")
            if e.get("subtype") == "success" and not e.get("is_error"):
                self.att["finished"] = time.time()
                text = e.get("result") or ""
                if text.strip() and (not self.att["messages"] or self.att["messages"][-1] != text):
                    self.att["messages"].append(text)
            else:
                self.att["errors"] += [str(x) for x in e.get("errors") or [e.get("subtype") or "error"]]
        else:
            super().feed(e)
            if kind == "assistant" and self.unseen:
                for part in e.get("message", {}).get("content", []):
                    path = os.path.realpath(str((part.get("input") or {}).get("file_path") or "?"))
                    if part.get("name") in GROK_EDITS and not (self.note_dir and path.startswith(self.note_dir)):
                        self.att["blind"] = f"it began editing before it had opened {', '.join(self.unseen.values())}"

    def used(self, name, args, part):
        if name == "read_file" and isinstance(part.get("content"), list) and any(c.get("type") == "image" for c in part["content"] if isinstance(c, dict)):
            seen = self.unseen.pop(os.path.realpath(os.path.join(self.project, str(args.get("target_file") or ""))), None)
            if seen:  # the picture itself was in the answer, so the model really had it in front of it
                self.att.setdefault("pictures_seen", []).append(seen)
            return
        text = as_text(part.get("content"))
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        data = data if isinstance(data, dict) else {}
        failed = part.get("is_error", False) or "error" in data
        if name in GROK_EDITS:
            if failed or (data.get("type") == "SearchReplace" and "EditsApplied" not in data):
                return
            self.touched(args.get("file_path") or "?")
        elif name == "run_terminal_command":
            if "exit_code" not in data and re.search("cancelled the execution|denied by permission policy", text, re.I):
                self.att["refused"] = f"Execute `{args.get('command', '')}`"  # so it never ran
                if "cancelled the execution" not in text:  # a deny rule: Grok is told, its turn goes on, stderr says nothing
                    self.att["blocked"].append(f"permission denied: {self.att['refused'][:200]}")
                return
            # Grok calls a failed command a success ("is_error": false). Only the exit code inside tells.
            failed = failed or data.get("exit_code") != 0 or bool(data.get("timed_out")) or bool(data.get("signal"))
            self.ran(args.get("command", ""), failed, data.get("output_for_prompt") or text)

    def touched(self, path):
        if not (self.note_dir and os.path.realpath(path).startswith(self.note_dir)):
            super().touched(path)


class CodexEvents(Events):
    sandboxed = True
    earlier = ()  # the run's attempts before this one

    def feed(self, e):
        kind = e.get("type")
        if kind == "thread.started":
            self.session = e.get("thread_id")
        elif kind == "item.started":
            item = e.get("item") or {}
            if item.get("type") == "command_execution":
                cmd = item.get("command")
                given = {"command": " ".join(cmd) if isinstance(cmd, list) else cmd}
                self.pending[item.get("id")] = ("shell", given)
                self.doing("shell", given)
            elif item.get("type") == "file_change":
                self.pending[item.get("id")] = ("file_change", item)
        elif kind == "item.completed":
            self.att["now"] = ""
            item = e.get("item") or {}
            self.pending.pop(item.get("id"), None)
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
            self.use(e.get("usage"))
        elif kind == "turn.failed":
            self.att["errors"].append((e.get("error") or {}).get("message", "turn failed"))
        elif kind == "error":
            self.att["errors"].append(e.get("message", ""))

    def use(self, usage):
        if not isinstance(usage, dict):
            return
        cached = usage.get("cached_input_tokens", 0 if isinstance(self, OllamaEvents) else None)
        new, output = usage.get("input_tokens"), usage.get("output_tokens")
        total = {}
        if type(cached) is int and cached >= 0 and (new is None or type(new) is int and new >= cached):
            total["cached"] = cached
            if new is not None:
                total["input"] = new - cached
        if type(output) is int and output >= 0:
            total["output"] = output
        # Codex reports cumulative counters. Never charge a whole session when a counter regresses.
        same = [a for a in self.earlier if self.session and a.get("session") == self.session]
        before = {k: sum(a["tokens"].get(k) or 0 for a in same) for k in total}
        delta = {k: n - before[k] for k, n in total.items() if n >= before[k]}
        self.totals = len(delta) == 3 and all(a.get("counted") for a in same)
        self.att["tokens"].update(delta)


class OllamaEvents(CodexEvents):
    """Native streams have no thread. Only the local dispatcher reports effects."""
    complete = False
    request_size = None

    def __init__(self, att, project, run_dir, cfg):
        super().__init__(att, project, run_dir, cfg)
        self.speed()

    def speed(self):
        """What all of this attempt's responses generated, and how fast. Unknown if any of them didn't say."""
        responses = self.att.get("responses", ())
        tokens = seconds = rate = None
        if responses and all(type(r.get(k)) is int and r[k] >= 0
                             for r in responses for k in ("eval_count", "eval_duration")):
            try:
                tokens = sum(r["eval_count"] for r in responses)
                duration = sum(r["eval_duration"] for r in responses)
                seconds = duration / 1_000_000_000
                rate = round(tokens * 1_000_000_000 / duration, 1) if duration else None
            except OverflowError:  # An out-of-range duration or rate cannot be saved as a JSON number.
                pass
        self.att["generation"] = dict(tokens=tokens, seconds=seconds, tokens_per_second=rate)

    def feed(self, e):
        kind, item = e.get("type"), e.get("item") or {}
        if kind == "error":
            self.att["stopped"] = e.get("code") or "tool_error"
            if e.get("diagnostic"):
                self.att["diagnostic"] = e["diagnostic"]
        if kind == "ollama.response":
            self.att["model_id"] = e["model"]
            qwen_log.response(self.att, e)
            self.att.setdefault("responses", []).append(e)
            self.speed()
        elif kind == "ollama.context":
            local_log.room(self.att, e)
        elif kind == "ollama.usage":
            self.use(e["usage"])
        elif kind == "ollama.scope_refused":
            self.att["scope_refused"] = True
            self.att.setdefault("refusals", []).append("exact_text" if e.get("reason") == "exact_text" else "scope")
        elif kind == "ollama.command":
            command = e["command"]
            if e["blocked"] and (not command.strip() or not re.fullmatch(r"[\w./:= -]+", command)):
                self.att["blocked"].append("command not run: " + repr(command)[:200])
            else:
                self.ran(command, e["failed"], e["output"], blocked=e["blocked"])
        elif item.get("type") == "mcp_tool_call":
            name = item["tool"]
            if kind == "item.started":
                args = item["arguments"]
                if name == "edit_file":
                    self.pending[item["id"]] = ("Edit", {"file_path": args["path"]})
                if name in ("list_files", "search"):
                    self.att["now"] = "Searching the project"
                else:
                    self.doing("Edit" if name == "edit_file" else name, args)
            elif kind == "item.completed":
                self.pending.pop(item["id"], None)
                self.att["now"] = ""
                if name == "edit_file" and item["status"] == "completed":
                    self.touched(item["path"])
                elif item["status"] == "failed" and name != "run_command":
                    self.att["blocked"].append(f"{name} failed: {item.get('path', '')[:150]}".strip())
        elif kind in ("turn.completed", "error") or (kind == "item.completed" and item.get("type") == "agent_message"):
            tokens = self.att["tokens"]
            before = tokens["input"] + tokens["cached"]
            super().feed(e)
            if kind == "turn.completed":
                self.request_size = (tokens["input"] + tokens["cached"] - before) or None
                self.complete = bool(self.att.get("responses") and self.att["messages"] and not self.att["errors"])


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


def moved(command, at):
    """Files that `rm`, `mv` and `cp` took away or put down, from the folder `at`: every name, also into a folder."""
    out = []
    for words in testruns.parts(command):
        words = words[1:] if words[0] == "git" else words
        if not words or words[0] not in ("rm", "mv", "cp"):
            continue
        names = [w for w in words[1:] if not re.search(r"^-|[*?\[<>$`]", w)]
        if words[0] == "rm":
            out += names
        elif len(names) > 1:
            *sources, to = names
            into = [os.path.join(to, os.path.basename(s.rstrip("/"))) for s in sources]
            out += sources if words[0] == "mv" else []
            out += [p if os.path.lexists(os.path.join(at, p)) else to for p in into]
    return out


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
