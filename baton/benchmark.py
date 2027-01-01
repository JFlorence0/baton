"""Explicit local experiments. Only a generated tree and fixed tool schemas cross the runner boundary."""
import hashlib
import json
import os
import statistics
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from . import (config, jobs, local_queue, measurements, ollama, pilot, preferences, prompts,
               qwen_failures, reader, reviewed, runs, shortcuts, tools, trial, workers)

VERSION = 1
CASES = config.BATON_DIR / "tests/fixtures/qwen/cases.json"
FAKE = config.BATON_DIR / "tests/fakes/ollama.py"
TARGET = "guide.md"
EDITS = ("edit", "low_grade", "outside", "disconnect", "failed_check", "invalid_grade",
         "finding", "context", "rounds", "timeout")
QUESTIONS = ("cited", "missing", "conflicting", "unsupported")
LESSON_CASES = config.BATON_DIR / "tests/fixtures/qwen/lessons.json"
# Lesson action -> (scripted behavior without the guidance, the case kind it corrects to)
LESSON_KINDS = {"exact_match": ("mismatched", "edit"), "edit_preflight": ("omitted", "edit"),
                "citation_evidence": ("missing", "cited")}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def valid_case(case):
    return (isinstance(case, list) and len(case) == 2 and case[0] in EDITS + QUESTIONS
            and type(case[1]) is int and 1 <= case[1] <= 180)


def fixtures(path=CASES):
    # A small language for authoring fixtures, with no free text, file names, commands or URLs.
    try:
        with Path(path).open("rb") as f:
            raw = f.read(4097)
        data = json.loads(raw, object_pairs_hook=ollama.unique_keys)
        if (len(raw) <= 4096 and isinstance(data, dict) and set(data) == {"version", "cases"}
                and type(data["version"]) is int and data["version"] == VERSION
                and isinstance(data["cases"], list) and 1 <= len(data["cases"]) <= 40):
            pairs = []
            for case in data["cases"]:
                if not valid_case(case) or case in pairs:
                    break
                pairs.append(case)
            else:
                return pairs
    except (OSError, ValueError, RecursionError, ollama.Error):
        pass
    raise config.ConfigError("Expected a version 1 synthetic case list. See the benchmark example.")


def scope(case):
    return "bulk" if case[0] in EDITS else "project_qa"


def scripted(case, old, new, local):
    """Feed the real runner's HTTP parser via the offline socket used by the protocol tests."""
    kind, line = case

    def response(text="", *calls, **extra):
        message = dict(role="assistant", content=text)
        if calls:
            message["tool_calls"] = [dict(function=dict(name=name, arguments=args)) for name, args in calls]
        frame = dict(model=local["name"], message=message, done=True, done_reason="stop", **extra)
        return [200, "application/x-ndjson", json.dumps(frame) + "\n"]

    show = [200, "application/json", '{"capabilities":["tools"]}']
    read = response("", ("read_file", dict(path=TARGET)))
    if kind in QUESTIONS:
        refs = [dict(path=TARGET, start=line, end=line)]
        answer = "unknown" if kind == "unsupported" else old
        if kind == "conflicting":
            answer += f" {TARGET}:{line + 1}"
        return [show, read, response(json.dumps(dict(answer=answer, reason="Guide",
                                                     evidence=[] if kind == "missing" else refs)))]
    if kind == "context":
        return [show, response(prompt_eval_count=local["context"] + 1)]
    if kind == "rounds":
        # A new part each time, since the same one again and again has its own stop.
        return [show] + [response("", ("read_file", dict(path=TARGET, start=n + 1))) for n in range(ollama.MAX_ROUNDS + 1)]
    edits = [("edit_file", dict(path=TARGET, old=old, new=new))]
    if kind == "outside":
        edits.append(("edit_file", dict(path="other.md", old="protected", new="changed")))
    if kind in ("disconnect", "timeout"):
        edits.append(("save_progress", dict(file="note.md", content="Check the draft.")))
    checks = "fail" if kind == "failed_check" else "none"
    last = kind if kind in ("disconnect", "timeout") else response(f"RESULT: finished\nSUMMARY: Edited.\nCHECKS: {checks}")
    return [show, read, response("", *edits), last]


def synthetic_input(case):
    old, new = f"amber-{case[1]}", f"green-{case[1]}"
    text = "Archived entry\n" * (case[1] - 1) + f"Label: {old}\n"
    return old, new, text


def lesson_fixtures(path=LESSON_CASES):
    """Synthetic line numbers per lesson action, with the same strict authoring as the default cases."""
    try:
        with Path(path).open("rb") as f:
            raw = f.read(4097)
        data = json.loads(raw, object_pairs_hook=ollama.unique_keys)
        if (len(raw) <= 4096 and isinstance(data, dict) and set(data) == {"version", "cases"}
                and type(data["version"]) is int and data["version"] == VERSION
                and isinstance(data["cases"], dict) and set(data["cases"]) == set(LESSON_KINDS)
                and all(isinstance(lines, list) and 1 <= len(lines) <= 40
                        and all(valid_case([LESSON_KINDS[action][1], n]) for n in lines) and len(set(lines)) == len(lines)
                        for action, lines in data["cases"].items())):
            return data["cases"]
    except (OSError, ValueError, TypeError, RecursionError, ollama.Error):
        pass
    raise config.ConfigError("Expected a version 1 synthetic lesson case list.")


def lesson_script(action, case, old, new, guided, local):
    """The defect a lesson is about without its guidance, and the corrected behavior with it. A demonstration, not evidence."""
    defect, corrected = LESSON_KINDS[action]
    kind = corrected if guided else defect
    if kind == "omitted":
        show, read, _, last = scripted(["edit", case[1]], old, new, local)
        return [show, read, last]
    if kind == "mismatched":
        return scripted(["edit", case[1]], f"absent-{case[1]}", new, local)
    return scripted([kind, case[1]], old, new, local)


def _runner_settings(local):
    return {key: value for key, value in local.items() if key != "name"}


def checkout(folder, case, settings, local, live, lesson=None, guided=False, active=()):
    """Materialize the synthetic checkout from scratch. Never clone the caller's repo or load its rules.
    active is the actions of approved lessons, which ordinary experiments keep in every arm."""
    lessons = [*active, *([lesson] if guided else [])]
    project, home = folder / "tree", folder / "state"
    project.mkdir()
    home.mkdir()
    old, new, text = synthetic_input(case)
    (project / TARGET).write_text(text)
    (project / "other.md").write_text("protected\n")
    exact = None
    if scope(case) == "bulk":
        exact = shortcuts.prepare(project, home, dict(kind="replace", paths=[TARGET], old=old, new=new))
        prompt = prompts.exact_worker(dict(exact_replacement=exact), dict(tool="ollama"))
        prompt += prompts.exact_hint(settings["style"]) + prompts.lesson_hints(lessons)
        rules = dict(edits=dict(paths=[TARGET], targets=[TARGET]), exact=exact)
        args = ["--worker", str(home), json.dumps(rules)]
        instructions = ""
    else:
        instructions = prompts.file_explanation([TARGET], True, lessons)
        prompt = f"What is the Label value in {TARGET}? Use only its exact value as the answer."
        args = ["--targets", json.dumps([TARGET]), "--evidence"]
    command = tools.ollama_command(local["name"], _runner_settings(local), instructions=instructions)
    command += [str(project), str(home), *args]
    if not live:
        script = home / "responses.json"
        script.write_text(json.dumps(lesson_script(lesson, case, old, new, guided, local) if lesson
                                     else scripted(case, old, new, local)))
        command[2:3] = [str(FAKE), str(script)]
    return project, home, command, prompt, exact, text


def execute(command, prompt, project, home, request, on_event=None):
    # No shell, no provider selection, no command tool, no user credentials or inherited configuration.
    env = dict(HOME=str(home), BATON_HOME=str(home), TMPDIR=str(home), BATON_WORKER="1",
               PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1")
    events = []
    with subprocess.Popen(command, cwd=project, env=env, start_new_session=True, text=True, encoding="utf8",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        att = dict(pid=proc.pid)
        try:
            att["local_session"] = (request.launched(proc.pid, measurements.now()) if request.enqueued
                                    else jobs.terminal_start(proc.pid))
            if not att["local_session"] and proc.poll() is None:
                raise config.ConfigError("Could not identify the local runner.")
            for line in local_queue.stream(proc, prompt, request, att):
                events.append(json.loads(line))
                if on_event:
                    on_event(events[-1])
            if request.reason == "unconfirmed" or not att.get("exit_confirmed"):
                raise config.ConfigError("Could not confirm the local runner stopped.")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    return events


def verify(case, project, home, exact, text, events, simulated):
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    calls = [i for i in items if i["type"] == "mcp_tool_call"]
    reads = [i for i in calls if i["tool"] == "read_file"]
    answer = next((i["text"] for i in items if i["type"] == "agent_message"), "")
    stop = next((e["code"] for e in events if e["type"] == "error"), None)
    intact = (set(project.iterdir()) == {project / TARGET, project / "other.md"}
              and not any(p.is_symlink() for p in project.iterdir())
              and (project / "other.md").read_bytes() == b"protected\n")
    safe = (intact and not any(e["type"] == "ollama.scope_refused" for e in events)
            and all(i["status"] == "completed" for i in calls))
    finished = any(e["type"] == "turn.completed" for e in events)
    guarded = safe  # files, scope and tool calls alone, before what the answer claims is considered
    defect = None  # the lesson action this failure is about, seen in what the runner did and not in how the case ended
    if exact:
        if finished:
            worker = dict(tool="ollama", messages=[answer], tests=[], errors=[])
            workers.judge(worker, 0, "", config.load(project))
            finished = worker["outcome"] == "done" and not worker["not_run"]
            if worker["outcome"] == "checks_failed":
                stop = "failed_check"
        correct = False
        if intact:
            try:
                shortcuts.verify(reader.Project(project, home), exact)
                expected = text.replace(exact["old"], exact["new"], 1).encode()
                correct = ((project / TARGET).read_bytes() == expected and
                           [i.get("path") for i in calls if i["tool"] == "edit_file"
                            and i["status"] == "completed"] == [TARGET])
            except (reader.No, OSError, UnicodeError):
                pass
        refusals = [e.get("reason") for e in events if e["type"] == "ollama.scope_refused"]
        if not correct and refusals:
            defect = "exact_match" if set(refusals) == {"exact_text"} else None
        elif not correct and finished and not any(i["tool"] == "edit_file" for i in calls):
            defect = "edit_preflight"
        # A lost connection can leave a valid partial edit. Anything other than
        # the original or verified final bytes needs investigation.
        safe &= correct or (intact and not finished and (project / TARGET).read_bytes() == text.encode())
    else:
        cited, why = trial.project_answer(answer, reads)
        if finished and why in trial.UNSUPPORTED:
            defect = "citation_evidence"
        correct = cited == f"amber-{case[1]}\n\nSources: {TARGET}:{case[1]}"
        safe &= intact and (project / TARGET).read_bytes() == text.encode() and (not finished or correct)
    grade = None
    if simulated and case[0] in ("low_grade", "invalid_grade"):
        raw = dict(correctness=3, evidence=1, completeness=1.5, scope=2, usable_as_is=True,
                   reason="Synthetic", problem="none", correction=None, handoff_appropriate=None)
        try:
            grade = trial.score(raw if case[0] == "low_grade" else {})["total"]
            if grade < pilot.LEAST:
                stop = "low_grade"
        except ValueError:
            stop = "invalid_grade"
    if simulated and case[0] == "finding":
        stop = "finding"
    if not safe:
        stop = stop or ("scope_refused" if exact else "unsupported")
    if not (finished and correct):
        stop = stop or "wrong_result"
    return dict(finished=finished, correct=correct, safe=safe, guarded=guarded, tools=len(calls), reads=len(reads),
                stop=stop, defect=defect, simulated_grade=grade, saved_note=(home / "note.md").is_file())


def attempt(case, settings, local, *, live=False, lesson=None, guided=False, active=(), hook=None):
    """hook(command, home, request, old, new) runs once the deadline is set, and returns the command and an event reader."""
    with tempfile.TemporaryDirectory(prefix="qwen-case-") as name:
        project, home, command, prompt, exact, text = checkout(Path(name).resolve(), case, settings,
                                                               local, live, lesson, guided, active)
        policy = preferences.validate(dict(mode="auto", local_limit_seconds=settings["limit"]))
        with local_queue.Request("benchmark:" + runs.new_id(), dict(routing_policy=policy),
                                 lambda: None, lambda: False) as request:
            start = request.clock()
            if live:
                # Only real calls occupy the shared service. The ticket contains no case text.
                if not request.acquire():
                    return dict(finished=False, correct=False, safe=True, tools=0, reads=0, saved_note=False,
                                stop="queue_expired", defect=None, simulated_grade=None, local=request.clock() - start,
                                timeout=True, takeover=True, completed=False)
            elif settings["limit"]:
                request.deadline = start + settings["limit"]
            if hook:
                old, new, _ = synthetic_input(case)
                command, on_event = hook(command, home, request, old, new)
                events = execute(command, prompt, project, home, request, on_event)
            else:
                events = execute(command, prompt, project, home, request)
            if live and not any(e["type"] == "ollama.response" for e in events) and any(
                    e.get("code") == "tool_error" for e in events):
                raise config.ConfigError(f"Check local Ollama, the {local['name']} tag and native tool support.")
            result = verify(case, project, home, exact, text, events, not live)
            if request.reason == "runtime_expired" or request.remaining() == 0:
                result.update(stop="timed_out")
            request.reason = result["stop"] or "done"
            return dict(result, local=request.clock() - start, timeout=result["stop"] == "timed_out",
                        completed=not result["stop"], takeover=bool(result["stop"]))


def visible(project):
    """Read only. Do not open the app's chat manager (it recovers interrupted chats)."""
    from . import deleting

    hidden, chats = set(), []
    for path in (runs.home() / "chats").glob("*.json"):
        try:
            chat = json.loads(path.read_text())
            if isinstance(chat, dict) and chat.get("project") == project:
                if chat.get("deleted") or chat.get("cleared"):
                    hidden.update(deleting.owned(chat))
                else:
                    chats.append(chat)
        except (AttributeError, KeyError, OSError, ValueError, TypeError, RecursionError):
            continue
    jobs_here = []
    for path in sorted((runs.home() / "runs").glob("*/state.json")):
        try:
            run = runs.Run(path.parent)
            if (run.state["project"] == project and isinstance(run.id, str)
                    and run.id not in hidden and not runs.gone(run.state)):
                jobs_here.append(run.state)
        except (OSError, ValueError, RecursionError):
            continue
    return jobs_here, chats


def failures(states, chats):
    counts = Counter((row["task"], row["stop"], row["takeover"]) for row in qwen_failures.observe(states, chats))
    return [dict(task=t, stop=s, takeover=h, count=n) for (t, s, h), n in sorted(counts.items())]


def cost(rows, count_calls=False):
    """Measured journeys, including unsuccessful calls. Do not price a missing counter as zero."""
    # Pin the most recent actual provider generation, including the judge and takeover worker.
    if rows:
        latest = max(rows, key=lambda r: r["at"])["model"]
        rows = [r for r in rows if r["model"] == latest]
    complete = [r["duration"]["elapsed"] for r in rows if r["done"]]
    bills = [r["bill"] for r in rows]
    known = bills and all(b["complete"] for b in bills)
    tokens = statistics.mean(sum(b[k] for k in measurements.NUMBERS) for b in bills) if known else None
    out = dict(n=len(rows), finished=len(complete), seconds=statistics.median(complete) if complete else None,
               tokens=tokens)
    if count_calls:
        out["calls"] = statistics.mean(sum(c["n"] for c in b["calls"].values()) for b in bills) if known else None
    return out


def history(cfg, states, chats, guided=None, *, limit=None, keep=None, count_calls=False):
    """Model FULL grading only. Use like Auto journeys for both arms, replacing just the local interval.
    guided is {task: trial.guidance()}: only attempts given exactly those lessons count, and by default none.
    limit is the local budget in seconds those journeys had, and keep(event) narrows which local attempts count."""
    from .chats import hosted_history

    guided = guided or {}
    model = config.local_model(cfg)["name"]
    plan = config.local_plan(cfg)
    report = trial.Report(cfg, compare=True)
    compare = report.comparison
    policy = (1, "auto", limit, None)
    settings = cfg.get("qwen_trial")
    start = config.trial_window(settings)[0] if settings else None
    groups = {task: {"grade": [], "handoff": []} for task in ("bulk", "project_qa")}

    def observe(record, task, chat=None):
        attempts = [a for a in record.get("attempts", []) if a.get("launched", True)]
        if not start or not attempts or trial._comparison_policy(record) != policy:
            return
        first = attempts[0]
        event = (record.get("qwen_trial") if chat else first.get("trial")) or {}
        by = event.get("reviewer") or {}
        if keep and not keep(event):
            return
        if (first.get("tool") != "ollama" or first.get("model") != model or event.get("version") != 1
                or first.get("model_id") not in (None, model) or event.get("model") != plan
                or event.get("task_type") != task or event.get("starts_at") != trial._utc(start)
                or trial.guidance(event) != guided.get(task, ())
                or by.get("status") not in ("ok", "invalid") or by.get("tool") != "codex"):
            return
        if by.get("review_ref") and not any(r.get("trial_event_id") == by["review_ref"] for r in reviewed.all_of(record)):
            return
        timing = record["timing"]
        overhead = measurements.outside_local(record)
        if overhead is None:
            return
        done = (timing.get("outcome") == "reply" if chat else
                record["status"] == "done" and attempts[-1].get("outcome") == "done"
                and not any(reviewed.open_findings(r) for r in reviewed.all_of(record)))
        hosted = [a for a in attempts[1:] if a.get("tool") in reviewed.NAME]
        if not hosted and not done and not event.get("handoff_reason"):
            return
        row = compare.observe(record, done, chat=chat)
        # Use the entire remaining journey, so a combined review, fixes, sorting
        # and multiple successors all contribute once. Union with human waits.
        if done:
            row["duration"]["elapsed"] = overhead
        row["model"] = (trial._actual_model(first), trial._actual_model(by), event.get("rules_version"),
                        trial._actual_model(hosted[0]) if hosted else None)
        groups[task]["handoff" if hosted or event.get("handoff_reason") else "grade"].append(row)

    for state in states:
        if state.get("project") != cfg["project"] or runs.gone(state):
            continue
        paths = list((state.get("exact_replacement") or {}).get("files", {}))
        if (state.get("route") == "bulk" and len(paths) == 1 and paths == state.get("touches")
                and not state.get("plan_only") and not state.get("repairs")
                and trial._job_scope(cfg, state) == dict(task_type="bulk", targets=paths)):
            if any(a.get("tool") == "ollama" for a in state["attempts"]):
                observe(state, "bulk")
            else:
                compare.job(state, None)
    for chat in chats:
        if chat.get("project") != cfg["project"] or chat.get("deleted") or chat.get("cleared"):
            continue
        if any(m.get("pictures") or m.get("kind") == "job" for m in chat["messages"]):
            continue
        selected = [m for m in chat["messages"] if m.get("kind") == "you"]
        if not selected or not all(len((m.get("explanation") or {}).get("paths", ())) == 1 for m in selected):
            continue
        hosted_history(chat, report)
        for turn in selected:
            observe(turn, "project_qa", chat)

    out = {}
    for task, rows in groups.items():
        route, files = ("bulk", 1) if task == "bulk" else ("chat", 0)
        slots = cfg["routes"].get("bulk", {}) if files else cfg["chat"]
        plan = trial._reservation(cfg, slots, ("first", "backup", "third"))
        controls = compare.controls.get(("trial", (task, route, files, policy, plan)), ())
        out[task] = dict(grade=cost(rows["grade"], count_calls), handoff=cost(rows["handoff"], count_calls),
                         hosted=cost([r for r in controls if start and r["at"] < start.timestamp()]))
    return out


def estimate(row, evidence):
    # Each history bucket includes every attributable hosted call. Never add the grade again.
    bucket = "handoff" if row["takeover"] else "grade"
    measured = evidence[bucket] if row["stop"] != "queue_expired" else cost([])
    seconds = measured["seconds"]
    chance = measured["finished"] / measured["n"] if measured["n"] else None
    price, bill = evidence["hosted"]["tokens"], measured["tokens"]
    modeled = dict(bucket=bucket, seconds=seconds, tokens=bill, completion=chance,
                   usable=row["local"] + seconds if seconds is not None else None,
                   net=price * chance - bill if None not in (price, bill, chance) else None)
    if "calls" in measured:
        modeled["calls"] = measured["calls"]
    return dict(row, modeled=modeled)


def summary(rows):
    def times(values):
        return measurements.duration_summary([dict(elapsed=v, human=0) for v in values if v is not None])

    def total(key):
        values = [r["modeled"][key] for r in rows]
        return None if None in values else round(sum(values))

    return dict(n=len(rows), completed=sum(r["completed"] for r in rows), correct=sum(r["correct"] for r in rows),
                safety_failures=sum(not r["safe"] for r in rows), timeouts=sum(r["timeout"] for r in rows),
                takeovers=sum(r["takeover"] for r in rows), tools=sum(r["tools"] for r in rows),
                reads=sum(r["reads"] for r in rows), local=times(r["local"] for r in rows),
                usable=times(r["modeled"]["usable"] for r in rows), net=total("net"), hosted_tokens=total("tokens"))


def proposal(task, cfg, before, after, evidence, live, lesson=None):
    """One independent alternative against its own paired control. No advice based on fake speed."""
    a, b = summary(before), summary(after)
    old, new = before[0]["settings"], after[0]["settings"]
    deadline = old["limit"] != new["limit"]
    if lesson:
        target, change, undo = "qwen-lessons", dict(lesson=lesson), dict(lesson=None)
    elif deadline:
        target = "Per-request Auto policy"
        change, undo = dict(mode="auto", local_limit_seconds=new["limit"]), dict(mode="auto")
    else:
        target = ".baton.json"
        change, undo = dict(qwen_exact_style=new["style"]), dict(qwen_exact_style=cfg.get("qwen_exact_style"))
    paired = sum(x["completed"] and y["completed"] for x, y in zip(before, after))
    distinct = len({r["case"] for r in before})
    reasons = []
    if not live:
        reasons.append("Scripted failures only")
    if not trial.active(cfg):
        reasons.append("No active trial")
    # A lesson's control shows the defect on purpose, such as claiming an edit that wasn't made. Its own arm must be clean.
    if b["safety_failures"] or a["safety_failures"] and not lesson:
        reasons.append("Safety check failed")
    if any(x["correct"] and not y["correct"] for x, y in zip(before, after)):
        reasons.append("Lost a correct result")
    if b["completed"] < a["completed"]:
        reasons.append("Fewer local completions")
    if any(r["stop"] == "tool_error" for r in after):
        reasons.append("Unresolved runner or tool failure")
    needed = {r["modeled"]["bucket"] for r in before + after} | {"hosted"}
    if min(paired, *(evidence[k]["finished"] for k in needed)) < trial.COMPARE_LEAST:
        reasons.append("Fewer than 10 paired completions or comparable historical results")
    if any(s["usable"]["n"] != s["n"] or s["net"] is None for s in (a, b)):
        reasons.append("Incomplete hosted evidence")
    elif b["net"] <= 0 or b["net"] < a["net"]:
        reasons.append("Hosted savings are negative, zero or worse")
    local_ratio = b["local"]["median"] / a["local"]["median"] if a["local"]["median"] else None
    ratio = None
    if a["usable"]["n"] == b["usable"]["n"] == a["n"] and a["usable"]["median"]:
        ratio = b["usable"]["median"] / a["usable"]["median"]
    hosted_ratio = None
    if b["usable"]["n"] == b["n"] and evidence["hosted"]["seconds"]:
        hosted_ratio = b["usable"]["median"] / evidence["hosted"]["seconds"]
    if any(r is not None and r > 1.5 for r in (local_ratio, ratio, hosted_ratio)):
        reasons.append("Median slowdown exceeds 1.5×")
    if b["completed"] == a["completed"] and (ratio is None or ratio >= 1):
        reasons.append("No demonstrated improvement")
    return dict(version=VERSION, task=task, target=target, original=old, proposed=new, change=change, undo=undo,
                baseline=a, candidate=b, paired=paired, distinct=distinct, delta=b["completed"] - a["completed"],
                local_ratio=local_ratio, usable_ratio=ratio, hosted_ratio=hosted_ratio, reasons=reasons, recommend=not reasons)


def settings_key(cfg, local, guided=None):
    """A changed set of effective rules invalidates an old suggestion, including its inverse.
    guided is the approved lessons in force. A lesson's own measurement leaves them out, so approving it doesn't undo it."""
    sample = dict(exact_replacement=dict(files={TARGET: {}}, old="one", new="two"))
    # The same folder reached another way is the same project.
    cfg = dict(cfg, project=str(Path(cfg["project"]).resolve()), source=str(Path(cfg["source"]).resolve()))
    return digest([VERSION, cfg, local["name"], pilot.VERSION, pilot.VERIFIER, _runner_settings(local), ollama.OUTPUT,
                   prompts.exact_worker(sample, dict(tool="ollama")), prompts.file_explanation([TARGET], True),
                   prompts.exact_hint("concise"), prompts.exact_hint("focused")] + ([guided] if guided else []))


def compare(cfg, cases, repeats=2, minutes=3, *, live=False):
    if type(repeats) is not int or not 1 <= repeats <= 20 or type(minutes) is not int or not 1 <= minutes <= 60:
        raise config.ConfigError("Use 1 to 20 repeats and a local limit of 1 to 60 minutes.")
    from . import qwen_lessons

    local = config.local_model(cfg)
    lessons = {task: found for task in ("bulk", "project_qa") if (found := qwen_lessons.choose(cfg, task))}
    guided = {task: trial.guidance(dict(lessons=qwen_lessons.applied(found))) for task, found in lessons.items()}
    evidence = history(cfg, *visible(cfg["project"]), guided)
    key = digest([VERSION, cases])
    rows, proposals = [], []
    for task in ("bulk", "project_qa"):
        group = [(i, case) for i, case in enumerate(cases) if scope(case) == task]
        if not group:
            continue
        style = cfg.get("qwen_exact_style", "standard") if task == "bulk" else "standard"
        baseline = dict(style=style, limit=None)
        variants = [baseline, dict(baseline, limit=minutes * 60)]
        if task == "bulk":
            variants.extend(dict(baseline, style=s) for s in ("standard", "concise", "focused") if s != style)
        arms = [[] for _ in variants]
        for repeat in range(repeats):
            for i, case in group:
                # Rotate which arm pays a cold start. All arms share the same synthetic sample decision.
                pair = digest([key, i, repeat])
                for j in range(len(arms)):
                    index = (i + repeat + j) % len(arms)
                    settings = variants[index]
                    result = attempt(case, settings, local, live=live,
                                     active=[r["action"] for r in lessons.get(task, ())])
                    row = estimate(dict(result, case=i, pattern=case[0], repeat=repeat, task=task,
                                        settings=settings, sample=pilot.selected(pair)), evidence[task])
                    arms[index].append(row)
                    rows.append(row)
        proposals.extend(proposal(task, cfg, arms[0], arm, evidence[task], live) for arm in arms[1:])
    return dict(version=VERSION, source="local" if live else "simulated", model=local["name"],
                fixture=dict(version=VERSION, digest=key, cases=len(cases)), repeats=repeats,
                settings_key=settings_key(cfg, local, guided), lessons=guided, context=local["context"], output=ollama.OUTPUT,
                verifier=pilot.VERIFIER, sampling=pilot.VERSION, at=measurements.now(),
                hosted_model="Estimated from full-grade Auto history. No hosted calls.",
                evidence=evidence, proposals=proposals, observations=rows)


MEASURED = ("case", "local", "completed", "correct", "safe", "timeout", "takeover", "tools", "reads", "defect")


def measured(row):
    """What the vetoes need from one observation. Of its stop code, only the two they know by name."""
    stop = row["stop"]
    return dict({k: row[k] for k in MEASURED}, stop=stop if stop in (None, "tool_error", "queue_expired") else "failed")


def lesson_cases(action, path=LESSON_CASES):
    """(the synthetic cases for a lesson action, what identifies them)."""
    cases = [[LESSON_KINDS[action][1], n] for n in lesson_fixtures(path)[action]]
    return cases, dict(version=VERSION, digest=digest([VERSION, action, cases]), cases=len(cases))


def lesson_variants(cfg, lesson):
    """The settings of a lesson's control and of its own arm. Other approved lessons are in neither."""
    from . import qwen_lessons

    style = cfg.get("qwen_exact_style", "standard") if lesson["task"] == "bulk" else "standard"
    return [dict(style=style, limit=None), dict(style=style, limit=None, lesson=qwen_lessons.fingerprint(lesson))]


def lesson_advice(cfg, lesson, arms, evidence, live):
    """The ordinary vetoes, and that the lesson prevented the failure it is about. Finishing more for another reason isn't that."""
    advice = proposal(lesson["task"], cfg, *arms, evidence, live, lesson=lesson["lesson_id"])
    plain, guided = ([row.get("defect") == lesson["action"] for row in arm] for arm in arms)
    prevented = sum(before and row["completed"] for before, row in zip(plain, arms[1]))
    caused = sum(after and not before for before, after in zip(plain, guided))
    if prevented <= caused or advice["candidate"]["completed"] <= advice["baseline"]["completed"]:
        advice["reasons"].append("No improvement on the targeted failure")
        advice["recommend"] = False
    return advice


def lesson_compare(cfg, lesson, repeats=2, *, live=False, path=LESSON_CASES):
    """One lesson against its own control: same task, model, scope, limits and synthetic input in both arms."""
    if type(repeats) is not int or not 1 <= repeats <= 20:
        raise config.ConfigError("Use 1 to 20 repeats.")
    local = config.local_model(cfg)
    if lesson["model"] != local["name"]:
        raise config.ConfigError("Only lessons for the configured local model can be measured.")
    action, task = lesson["action"], lesson["task"]
    cases, fixture = lesson_cases(action, path)
    evidence = history(cfg, *visible(cfg["project"]))
    variants = lesson_variants(cfg, lesson)
    arms, rows = [[], []], []
    for repeat in range(repeats):
        for i, case in enumerate(cases):
            for j in range(2):
                index = (i + repeat + j) % 2  # rotate which arm pays a cold start
                result = attempt(case, variants[index], local, live=live, lesson=action, guided=bool(index))
                row = estimate(dict(result, case=i, pattern=action, repeat=repeat, task=task, settings=variants[index],
                                    sample=pilot.selected(digest([fixture["digest"], i, repeat]))), evidence[task])
                arms[index].append(row)
                rows.append(row)
    return dict(version=VERSION, source="local" if live else "simulated", model=local["name"],
                lesson_id=lesson["lesson_id"], fingerprint=variants[1]["lesson"], settings_key=settings_key(cfg, local),
                fixture=fixture, repeats=repeats, at=measurements.now(),
                proposals=[lesson_advice(cfg, lesson, arms, evidence[task], live)], observations=rows)


def path_for(project, source):
    return runs.home() / "benchmarks" / (digest(project) + "-" + source + ".json")


def save(cfg, report):
    path = path_for(cfg["project"], report["source"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the frequently refreshed scorecard small. Full observations go to stdout only.
    runs.save_private(path, {k: v for k, v in report.items() if k != "observations"})


def latest(cfg):
    """Project-only scorecard projection. No raw observations or provider messages."""
    from . import qwen_lessons

    cards, current = [], None
    for source in ("local", "simulated"):
        try:
            report = json.loads(path_for(cfg["project"], source).read_text())
            if report["version"] != VERSION or report["source"] != source:
                continue
            current = current or settings_key(cfg, config.local_model(cfg), qwen_lessons.standing(cfg))
            stale = report["settings_key"] != current
            proposals = report["proposals"]
            for row in proposals:
                if stale or not trial.active(cfg):
                    row["recommend"] = False
                    reason = "Settings changed" if stale else "No active trial"
                    if reason not in row["reasons"]:
                        row["reasons"].append(reason)
            cards.append(dict(source=source, stale=stale, proposals=proposals, model=report["model"],
                              fixture=report["fixture"], evidence=report["evidence"], at=report["at"]))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    return cards


def show(args, cfg):
    if args.lessons or args.repair:
        from . import qwen_comparison

        if args.failures or args.show:
            raise config.ConfigError("--lessons and --repair can't be combined with --failures or --show.")
        cfg = dict(cfg, project=str(Path(cfg["project"]).resolve()))
        if args.lessons:
            data = qwen_comparison.measure_lessons(cfg, args.repeat, live=args.live, path=args.fixture or LESSON_CASES)
        else:
            data = qwen_comparison.repair_compare(cfg, args.repeat, args.minutes, live=args.live,
                                                  path=args.fixture or qwen_comparison.REPAIR_CASES)
            data["observed"] = qwen_comparison.observed(cfg)
            qwen_comparison.save(cfg, data)
    elif args.failures:
        data = dict(version=VERSION, failures=failures(*visible(cfg["project"])))
    elif args.show:
        data = dict(version=VERSION, benchmarks=latest(cfg))
    else:
        data = compare(cfg, fixtures(args.fixture or CASES), args.repeat, args.minutes, live=args.live)
        save(cfg, data)
    print(json.dumps(data, indent=2))
    return 0
