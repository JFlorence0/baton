"""Plain text for the app, from the current call and saved attempts only."""
import re
from datetime import datetime

from . import local_queue, measurements, pilot, preferences, reviewed, router, trial

SLOTS = {"first": "First choice", "backup": "Backup choice", "third": "Third choice", "escalate": "Stronger choice"}
TRIAL_WORK = {"bulk": "bulk edit", "writing": "writing task", "blog": "blog edit", "docs": "documentation edit",
              "frontend_small": "small frontend edit", "small_code": "small code edit"}


def model(plan):
    tool, name = plan.get("tool") or "", plan.get("model") or plan.get("model_id") or ""
    if tool == "ollama" and name:
        if name.lower().startswith("qwen"):
            return f"Qwen via Ollama ({name})"
        return f"{name} via Ollama"
    return f"{tool.capitalize()} ({name})" if tool and name else name or tool.capitalize()


def route_reason(state):
    return re.sub(r"\A(gpt|claude|haiku|sonnet|opus|fable)[\w.-]*: ", "", state.get("reason") or "")


def sentences(*parts):
    return " ".join(part[0].upper() + part[1:] + ("" if part.endswith((".", "!", "?")) else ".")
                    for part in (" ".join(p.split()).strip() for p in parts if p) if part)


def slot(attempt, state):
    role, route = SLOTS.get(attempt.get("plan")), state.get("route")
    if role:
        return f"{role} on the “{route}” route" if route else role
    return f"Route “{route}”" if route else ""


def route_choice(state):
    route = route_reason(state)
    return {"named at the start of the task": "You selected this route in the task",
            "passed with --route": "You selected this route with --route"}.get(route, route)


def first_choice(attempt, state):
    route = route_choice(state)
    reason = attempt.get("dispatch_reason")
    balance = state.get("balance") or {}
    if not reason and balance.get("start") == attempt.get("plan"):
        line = (balance.get("line") or "").removeprefix("balance: ")
        reason = line.split(", so starting on ", 1)[0] if ". Stayed on the first choice" not in line else line
        if not reason and attempt.get("plan") == "backup":
            reason = balance.get("off") or ("The saved usage balance decision favored the backup" if balance.get("shifted") else "")
    if not reason and attempt.get("plan") in ("backup", "third"):
        skipped = [model(p) for p in state.get("initial_skips", [])
                   if p.get("tool") != "ollama" or not state.get("trial_hosted_start")]
        if skipped:
            reason = f"{' and '.join(skipped)} could not take this job"
    return sentences(slot(attempt, state), reason, route)


def handoff(attempt, before):
    event = before.get("trial")
    if event:
        why = event.get("handoff_reason") or before.get("handoff") or before.get("detail")
        scored = grade(event, "work")
        total = (event.get("judgment") or {}).get("total")
        repeats_score = type(total) in (int, float) and any(score in (why or "") for score in (f"{total:g}/10", f"{total:.1f}/10"))
        if repeats_score or why and why in scored:
            return sentences(why)
        return sentences(why, scored)
    if before.get("handoff"):
        return before["handoff"]
    name = model(before) or "The previous worker"
    outcome, detail = before.get("outcome"), before.get("detail")
    if outcome == "limit":
        return f"{name} reached its usage limit"
    if outcome == "too_many_requests":
        return f"{name} was still receiving too many requests after waiting"
    if outcome == "cant_see":
        return f"{name} could not see the job’s pictures"
    if outcome in ("checks_failed", "not_finished"):
        why = f"{name} failed the checks" if outcome == "checks_failed" else f"{name} stopped before finishing"
        return sentences(why, detail)
    if not attempt.get("dispatch_reason") and attempt.get("plan") and attempt["plan"] == before.get("plan"):
        return "The configuration for this route choice changed"
    return ""


def worker_choices(state):
    """The dispatched plans, in order, with repeated turns on the same plan folded together."""
    choices, before = [], {}
    exclusions = {r.get("attempt"): r for r in state.get("trial_exclusions", [])}
    for number, attempt in enumerate(state["attempts"], 1):
        name = model(attempt)
        if not name:
            continue
        if attempt.get("effort"):
            name += f" · {attempt['effort']} effort"
        exclusion = exclusions.get(attempt.get("n", number)) or {}
        excluded = trial.EXCLUSION_REASONS.get(exclusion.get("reason")) if attempt.get("tool") != "ollama" else None
        if before and all(before.get(k) == attempt.get(k) for k in ("plan", "tool", "model", "effort")):
            before = attempt
            continue
        takes_over_trial = bool(before.get("trial") and attempt.get("tool") != "ollama")
        if event := attempt.get("trial"):
            kind = TRIAL_WORK.get(event.get("task_type"))
            count = len(attempt.get("trial_targets") or [])
            scope = f"{'one' if count == 1 else count}-file " if count else ""
            reason = f"This {scope}{kind} qualified for the Qwen trial." if kind else ""
        elif not before:
            reason = first_choice(attempt, state)
        else:
            reason = sentences(slot(attempt, state), attempt.get("dispatch_reason"), handoff(attempt, before))
        if excluded:
            reason = sentences(f"Qwen trial skipped because {excluded}", reason)
        choices.append({"model": name, "reason": reason, "takes_over_trial": takes_over_trial})
        before = attempt
    return choices


# How a job ran: a short projection of what was saved, oldest first. It holds moments and lengths, never anything that
# depends on the time now, so a card only changes when the record does. What wasn't recorded is left out.
WAITS = {"scheduler": "Waited to be started", "held": "Held until you started it", "refused": "Waited for you after a refusal",
         "you": "Waited for you", "decision": "Waited for your answer", "migration": "Waited for a migration to be run",
         "after": "Waited for an earlier part", "look": "Waited for you to look", "paused": "Paused",
         "files": "Waited for another job changing the same files", "room": "Waited for a free place",
         "plans": "Waited for provider usage to be available", "left": "Waited with the work left over",
         "retry_wait": "Waited before trying again", "rate_limit": "Waited after too many requests",
         "grok": "Waited for Grok to be free", "local_queue": "Waited in the local queue"}
HUMAN = ("held", "refused", "you", "decision", "migration", "look", "paused")
ENDINGS = {"done": "Finished", "limit": "It reached its usage limit", "too_many_requests": "It was still receiving too many requests",
           "cant_see": "It could not see the job’s pictures", "checks_failed": "The checks failed",
           "not_finished": "It stopped before finishing", "needs_decision": "It asked you a question",
           "interrupted": "It was stopped before it finished", "error": "It hit an error"}
VERIFIED = {"passed": "Baton verified the exact replacement.", "failed": "Baton’s check of the exact replacement failed.",
            "interrupted": "Baton’s check of the exact replacement was interrupted."}


def spoken(sec):
    sec = max(0, int(sec))
    parts = ((sec // 3600, "hour"), (sec % 3600 // 60, "minute"), (sec % 60, "second"))
    return " ".join(f"{n} {word}{'' if n == 1 else 's'}" for n, word in parts if n) or "less than a second"


def _local_time(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def _bounds(record):
    """(started, ended) from measured timing, else from the older local-time strings."""
    timing = record.get("timing") or {}
    return tuple(timing[k] if k in timing else _local_time(record.get(k)) for k in ("started", "ended"))


def _length(start, stop):
    return stop - start if start is not None and stop is not None and stop >= start else None


def _step(at, title, *facts, seconds=None, since=None):
    return {"at": at, "title": title, "facts": [f for f in facts if f], "seconds": seconds, "since": since}


def _checks(attempt):
    """What the worker was seen to run, and what Baton verified itself."""
    tests = attempt.get("tests") or []
    blocked = [t for t in tests if t.get("blocked")]
    failed = [t for t in tests if t.get("failed") and not t.get("blocked")]
    counts = [(len(tests) - len(failed) - len(blocked), "passed"), (len(failed), "failed"), (len(blocked), "could not run"),
              (len(attempt.get("interrupted_checks") or []), "interrupted")]
    line = ", ".join(f"{n} {word}" for n, word in counts if n)
    out = [f"Checks: {line}." if line else ""]
    if outside := sum(bool(t.get("outside")) for t in tests):
        out.append(f"Baton ran {outside} of them itself, outside Codex’s sandbox, which blocks them.")
    if failed:
        out.append("Failed check: " + " ".join(str(failed[-1].get("command", "")).split())[:120])
    verification = attempt.get("verification") or {}
    if verification.get("kind") == "exact_replacement":
        independent = ((attempt.get("trial") or {}).get("pilot") or {}).get("verification") or {}
        if independent.get("outcome") in ("uncertain", "failed"):
            out.append("Baton could not verify the replacement. " + independent.get("why", "").capitalize() + ".")
        else:
            out.append(VERIFIED.get(verification.get("outcome"), ""))
        checks = verification.get("checks", [])
        if checks:
            passed = sum(c.get("outcome") == "passed" for c in checks)
            out.append(f"{passed} of {len(checks)} sandboxed checks passed.")
    exact = verification.get("kind") == "exact_replacement"  # timed on the record itself, not as a list of checks
    spent = measurements.seconds((c.get("started"), c.get("ended"))
                                 for c in ([verification] if exact else verification.get("checks") or []))
    if spent >= 1 and (exact or line):
        out.append(f"{'Verification' if exact else 'Checks'} took {spoken(spent)}.")
    return out


def _attempt_step(state, attempt, before, going):
    name = model(attempt) or "the worker"
    if attempt.get("effort"):
        name += f" · {attempt['effort']} effort"
    same = before and all(before.get(k) == attempt.get(k) for k in ("plan", "tool", "model", "effort"))
    if attempt.get("fixes"):
        title = f"Correction by {name}"
    elif not before:
        title = f"Worker: {name}"
    else:
        title = f"{name} carried on" if same else f"{name} took over"
    why = ""
    if not before:
        why = sentences(attempt.get("dispatch_reason"))  # such as why Qwen was passed over
    elif not same:
        why = sentences(attempt.get("dispatch_reason"), local_queue.LIMIT if before.get("stopped") == "timed_out" else handoff(attempt, before))
    start, stop = _bounds(attempt)
    outcome = attempt.get("outcome")
    if attempt.get("launched") is False:  # older records don't say, and count as launched
        waiting = going and not outcome and "ended" not in attempt
        return _step(start, f"Starting {name}" if waiting else f"{name} did not start", why,
                     "" if waiting else "It was never launched.", sentences(str(attempt.get("detail") or "")[:200]))
    live = going and not outcome and "ended" not in attempt
    if attempt.get("stopped") == "timed_out":
        ending = local_queue.LIMIT
    elif outcome:
        ending = ENDINGS.get(outcome, "")
    else:
        ending = "" if live else "No result was saved"
    detail = attempt.get("detail") if outcome in ("error", "not_finished", "checks_failed") and attempt.get("stopped") != "timed_out" else ""
    edited = len(attempt.get("files") or [])
    return _step(start, title, why, sentences(ending, str(detail or "")[:200]),
                 f"Edited {edited} {'file' if edited == 1 else 'files'}." if edited else "", *_checks(attempt),
                 seconds=None if live else _length(start, stop), since=start if live else None)


def _call_step(record, title, *facts, going=False, at=None):
    """A review or grading call."""
    start, stop = _bounds(record)
    live = going and start is not None and stop is None
    return _step(start if start is not None else at, title, *facts, seconds=_length(start, stop), since=start if live else None)


def queue_facts(record, identity):
    """Why a queued request is waiting, how much of its limit is left and, only when it can be told, when it may start."""
    info = local_queue.local(record)
    position, limit = info.get("position"), info.get("limit_seconds")
    facts = []
    if position:
        ahead = position - 1
        facts.append(f"Position {position}." + (f" Waiting for {'the local request' if ahead == 1 else f'{ahead} local requests'} ahead of it."
                                                if ahead else ""))
    if limit:
        facts.append(f"{spoken(limit - max(0, measurements.now() - info['queued']))} of the local time limit left.")
    if position and position > 1 and (found := preferences.start_range(identity)):
        low, high = (max(1, round(x / 60)) for x in found)
        facts.append(f"It may start in about {low if low == high else f'{low} to {high}'} {'minute' if high == 1 else 'minutes'}.")
    return facts


def chat_queue(chat_id, talk):
    """{"since", "facts"} while the reply being written waits for Qwen, else None."""
    turn = talk.get("turn") or {}
    info = local_queue.local(turn)
    if not info or "started" in info or "ended" in info:
        return None
    return {"since": info["queued"], "facts": queue_facts(turn, f"chat:{chat_id}:{turn['id']}")}


def _local_steps(state, going):
    info = local_queue.local(state)
    queued, started = info.get("queued"), info.get("started")
    if queued is None:
        return []
    if started is not None:
        waited = _length(queued, started)
        return [_step(queued, f"Qwen waited {spoken(waited)}", "In the local queue.")] if waited is not None and waited >= 1 else []
    waited = _length(queued, info.get("ended"))
    if info.get("bypass") or info.get("reason") == "queue_expired":
        return [_step(queued, "Qwen did not start" if waited is None else f"Qwen waited {spoken(waited)}",
                      local_queue.LIMIT + " before Qwen could start.")]
    if "ended" not in info:
        return [_step(queued, "Qwen is waiting in the local queue", *queue_facts(state, f"run:{state.get('id')}"), since=queued)] if going else []
    return [_step(queued, "Qwen left the local queue" if waited is None else f"Qwen waited {spoken(waited)}", "It left the queue without starting.")]


def journey(state, status, sorters=None):
    """{"steps": [{"at", "title", "facts", "seconds", "since"}], "seconds", "you", "since"}, or None when nothing is known.
    sorters is the saved sorter log's rows, read when left out."""
    if state.get("cleared"):
        return None
    going = status == "running"
    timing = state.get("timing") or {}
    attempts = state.get("attempts") or []
    reviews = list(reviewed.all_of(state))
    selected = timing.get("selected", timing.get("routing_ended", state.get("created")))
    steps = []

    if timing.get("preparation"):
        by = timing.get("prepared_by")
        start = timing.get("submitted")
        steps.append(_step(start, f"Prepared in chat by {by}" if by else "Prepared in chat",
                           "The preparation was shared with other jobs." if timing["preparation"] == "shared" else "",
                           seconds=_length(start, timing.get("prepared"))))
    for call in measurements.sorter_calls(state, sorters):
        clock = call.get("timing") or {}
        kind = {"refusal check": "Refusal check", router.CLEARING: "Checked for sensitive work"}.get(call.get("what"), "Sorted")
        answered = call.get("outcome", "ok") == "ok"
        steps.append(_step(clock.get("started", call.get("at")), f"{kind} by {model(call)}",
                           "" if answered else f"The call gave no usable answer ({call.get('outcome')}).",
                           seconds=_length(clock.get("started"), clock.get("ended"))))
    if state.get("route"):
        limit = local_queue.budget(state)
        routing = _length(timing.get("routing_started"), timing.get("routing_ended"))
        steps.append(_step(selected, f"Route “{state['route']}” selected", sentences(route_choice(state)),
                           sentences((state.get("preference") or {}).get("note")),
                           sentences((state.get("balance") or {}).get("off")),
                           f"Local time limit: {spoken(limit)}." if limit else "",
                           seconds=routing if routing is not None and routing >= 1 else None))

    for plan in state.get("initial_skips") or []:
        if plan.get("tool") != "ollama" or not state.get("trial_hosted_start"):
            steps.append(_step(selected, f"Not used: {model(plan)}", "It could not take this job when it started, so it was never launched."))
    exclusions = {}  # by the attempt each one was decided for
    for exclusion in state.get("trial_exclusions") or []:
        if why := trial.EXCLUSION_REASONS.get(exclusion.get("reason")):
            exclusions[exclusion.get("attempt")] = _step(exclusion.get("at"), "Qwen trial skipped", sentences(f"Because {why}"))
    steps += _local_steps(state, going)

    for wait in timing.get("waits") or []:
        reason, start, stop = wait.get("reason"), wait.get("started"), wait.get("ended")
        if reason == "local_queue" and local_queue.local(state):
            continue
        live = stop is None and (going or reason == "decision" and status == "needs_decision")
        length = _length(start, stop)
        if live or length is not None and length >= 1:
            steps.append(_step(start, WAITS.get(reason, "Waited"), "Time waiting for you." if wait.get("human") or reason in HUMAN else "",
                               seconds=length, since=start if live else None))
    for pause in timing.get("pauses") or []:
        if pause.get("outcome") != "needs_decision":
            steps.append(_step(pause.get("started"), "Stopped, then picked up again", seconds=_length(pause.get("started"), pause.get("ended"))))

    before = None
    for number, attempt in enumerate(attempts, 1):
        row = _attempt_step(state, attempt, before, going)
        if skipped := exclusions.pop(attempt.get("n", number), None):
            steps.append(dict(skipped, at=row["at"]))  # just ahead of its attempt, whatever second it was noted in
        steps.append(row)
        before = attempt
        event = attempt.get("trial")
        if not event:
            continue
        grader = event.get("reviewer") or {}
        if grader.get("review_ref") and any(r.get("trial_event_id") == event.get("event_id") for r in reviews):
            continue  # one call, shown with its review
        by = grader.get("model") or "Codex"
        after = _bounds(attempt)[1]
        after = row["at"] if after is None else after
        if grader.get("status") == "pending":
            call = state.get("trial_review") or {}
            if going and call.get("state") == "running" and not any(r.get("trial_event_id") == event.get("event_id") for r in reviews):
                steps.append(_call_step(call, "Codex is grading Qwen’s work", going=True, at=after))
            elif not going:
                steps.append(_step(after, "Not graded", grade(event, "work")))
        elif grader.get("timing") or grader.get("status") in ("ok", "invalid") or any((grader.get("tokens") or {}).values()):
            steps.append(_call_step(grader, f"Graded by {by}", grade(event, "work"), pilot.line(event), at=after))
        elif pilot.unsampled(event):
            title = "Mechanically verified, not graded" if pilot.kind(event) == "verified" else "Verification withdrawn"
            steps.append(_step(after, title, grade(event, "work").removeprefix("Mechanically verified. ")))
        elif grader:
            steps.append(_step(after, "Grading skipped", grade(event, "work")))

    steps += exclusions.values()  # whose attempt never began, at the time they were noted
    events = {a["trial"].get("event_id"): a["trial"] for a in attempts if a.get("trial")}
    for review in reviews:
        event = events.get(review.get("trial_event_id")) if review.get("trial_event_id") else None
        combined = event and (event.get("reviewer") or {}).get("review_ref")
        said = reviewed.shown(review, going)["line"]
        called = review.get("timing") or review.get("pid") or any((review.get("tokens") or {}).values())
        by = review.get("model") or "another model"
        if review.get("state") == "skipped" and not called:
            title = "Independent review skipped"
        elif combined:
            title = f"Review and grade by {by}, in one call"
        else:
            title = f"Independent review by {by}"
        at = _local_time(review.get("started") or review.get("ended"))
        steps.append(_call_step(review, title, said, grade(event, "work") if combined else "",
                                going=going and review.get("state") == "running", at=at))

    if shadow := state.get("trial_shadow"):
        who = shadow.get("model") or "The shadow model"
        if shadow.get("recommendation"):
            said = f"{who} suggested a route for comparison."
        elif going and shadow.get("outcome") == "pending":
            said = f"{who} is working out a suggestion."
        else:
            said = "No suggestion was recorded."
        steps.append(_call_step(shadow, "Shadow routing (advisory only)", said, "It did not choose or change anything.", at=selected))
    if not going and state.get("status") not in (None, "running", "needs_decision"):
        done = state["status"] == "done"
        why = "" if done else re.sub(r"\s*`baton continue[^`]*`[^.]*\.", "", state.get("message") or "").strip()[:300]
        steps.append(_step(timing.get("terminal", _local_time(state.get("updated"))), "The job finished" if done else "The job stopped", why))

    # Older records only know the second, so within it they keep the order above.
    last = 0
    for row in steps:
        at = row["at"] if isinstance(row["at"], (int, float)) else _local_time(row["at"])
        row["at"] = last = last if at is None else at
    steps.sort(key=lambda row: row["at"] if timing else int(row["at"]))
    if not attempts and not steps:
        return None
    total = measurements.elapsed(state)
    since = timing.get("submitted") if going else None
    return {"steps": steps, "seconds": total["total"] if total and not going else None,
            "you": total["human"] if total and not going else 0, "since": since}


def chat(talk):
    if not talk:
        return ""
    if talk.get("stopped"):
        return "Stopping the reply"
    if talk.get("grading"):
        return "Codex is grading Qwen’s answer"
    plan = talk.get("plan")
    if talk.get("takeover"):
        if not plan:
            return "Baton is choosing a hosted chat model"
        return f"Sending it to {model(plan)} in hosted chat for a fix"
    if not plan:
        return "Baton is routing your request"
    if plan["tool"] == "ollama":
        return f"Sending to {model(plan)} for a chat reply"
    return f"Hosted chat · {model(plan)} is thinking. It can prepare a job for a worker"


def worker(state):
    attempts = state["attempts"]
    if not attempts:
        return "Baton is choosing the best model for this job"
    last = attempts[-1]
    review = reviewed.latest(state) or {}
    event = last.get("trial")
    if event and (event.get("reviewer") or {}).get("status") == "pending":
        combined = review.get("trial_event_id") and review["trial_event_id"] == event.get("event_id")
        if (state.get("trial_review") or {}).get("state") == "running" or combined and review.get("state") == "running":
            return "Codex is grading Qwen’s work"
        if last.get("ended") and review.get("state") != "running":
            return "Baton is preparing Qwen’s work for grading"
    if last.get("ended") or last.get("outcome"):
        if review.get("state") == "running":
            return ""  # the review has its own line
        if (state.get("check_process") or {}).get("outside"):
            return "Baton is running a test that Codex’s sandbox blocks"
        if last.get("outcome") == "done" and not last.get("handoff"):
            return "Baton is checking the result"
        return "Baton is choosing the next worker"
    who = model(last)
    if not who:
        return ""
    if len(attempts) > 1 and attempts[-2].get("trial"):
        return f"Sending it to {who} for a fix" if not last.get("pid") else f"{who} is fixing Qwen’s work"
    if not last.get("pid") and not last.get("actions"):
        return f"Sending the job to {who}"
    return f"{who} is working on the job"


def grade(event, subject, passed=False):
    """Only the score and grading status belong here, never a draft or the judge's private text."""
    reviewer = event.get("reviewer") or {}
    status = reviewer.get("status")
    total = (event.get("judgment") or {}).get("total")
    if status in (None, "ok") and type(total) in (int, float) and 0 <= total <= 10:
        return f"Codex scored Qwen’s {subject} {total:.1f}/10." + (" It passed." if passed else "")
    if status == "unsampled":
        if pilot.kind(event) != "verified":
            return "Baton skipped grading, then withdrew acceptance of the replacement."
        return "Mechanically verified. Baton checked Qwen’s exact result itself, and this one was not picked for a sample grade."
    skip = reviewer.get("skip") or status
    why = {"plan": "Codex reached its usage limit", "off": "Codex was switched off",
           "invalid": "Codex returned an invalid grade", "interrupted": "grading was interrupted",
           "pending": "grading did not finish", "unavailable": "Codex was unavailable"}.get(skip)
    why = reviewer.get("why") or why or reviewed.SKIPPED.get(skip) or event.get("handoff_reason")
    return f"No grade for Qwen’s {subject}" + (f" because {why.rstrip('.')}." if why else ".")


def chat_result(event, active):
    if not event or event.get("outcome") == "pending":
        return ""
    line = grade(event, "answer", passed=event.get("outcome") == "answer")
    if event.get("outcome") != "handoff":
        return line
    why = event.get("handoff_reason")
    if why and why not in line:
        line += f" {why[0].upper() + why[1:].rstrip('.')}."
    if active:
        return line  # the busy line names the live call, even on a retry
    takeover = event.get("takeover") or {}
    if takeover.get("finished"):
        return line + f" {model(takeover)} took over in hosted chat."
    if takeover:
        return line + f" {model(takeover)} tried to take over in hosted chat."
    if event.get("handoff_to"):  # older chats recorded the launched model only
        return line + f" Sent to {event['handoff_to']} in hosted chat."
    return line + " No hosted chat model took over."


def job_result(state, status):
    """A trial can precede several attempts. handoff_to alone is only a candidate."""
    attempts = state["attempts"]
    for index, attempt in enumerate(attempts):
        if event := attempt.get("trial"):
            break
    else:
        return ""
    running = status == "running"
    if running and (event.get("reviewer") or {}).get("status") == "pending":
        return ""
    hosted = next((a for a in reversed(attempts[index + 1:]) if a.get("tool") and a["tool"] != "ollama"), event.get("takeover"))
    line = grade(event, "work", passed=not hosted and event.get("outcome") == "done" and status == "done")
    if hosted:
        if running and not hosted.get("ended"):
            return line  # worker() describes the live handoff, including a changed provider
        return line + f" {model(hosted)} took over."
    if event.get("outcome") == "handoff" and not running:
        why = event.get("handoff_reason") or attempt.get("handoff")
        line += " No worker took over."
        if why and why not in (state.get("message") or "") and why not in line:
            line += " " + why
    return line
