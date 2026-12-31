"""Plain text for the app, from the current call and saved attempts only."""
import re

from . import reviewed, trial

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


def first_choice(attempt, state):
    route = route_reason(state)
    route = {"named at the start of the task": "You selected this route in the task",
             "passed with --route": "You selected this route with --route"}.get(route, route)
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
