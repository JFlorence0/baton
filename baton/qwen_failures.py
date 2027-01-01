"""Read-only failure evidence from saved attempts. Only structured fields cross this boundary."""
import hashlib
import json
import re
from datetime import datetime, timezone

from . import config, qwen_repair, reviewed, trial

CHAT_TASKS = trial.TASKS["chat"] + ("chat",)
WORKER_TASKS = trial.TASKS["worker"] + ("worker",)
HOSTED = tuple(reviewed.NAME)
STOPS = ("out_of_room", "too_many_steps", "going_in_circles", "tool_error", "timed_out", "interrupted",
         "stopped", "not_finished", "error", "failed_check", "scope_refused", "invalid_grade",
         "low_grade", "finding", "wrong_result", "queue_expired", "unsupported", "outside_files", "checks_failed")
PRECEDENCE = ("cancelled", "scope_refused", "infrastructure", "failed_check", "invalid_grade",
              "rejected_grade", "missing_grade", "finding", "failed_outcome", "takeover")
FAILED = ("error", "not_finished", "checks_failed", "missing", "cant_see", "limit", "blind", "lost",
          "unconfirmed", "interrupted", "unsupported", "no_reply")
STOP_CODES = STOPS + ("unconfirmed", "runtime_expired", "deleted", "trial_expired", "already_used")
SUCCESS = {"chat": ("said", "answer"), "worker": ("done",)}


def model_tag(value):
    """Read a saved tag or Ollama plan without resolving it against today's settings."""
    if not isinstance(value, str):
        return None
    if value.startswith("ollama:") and value.endswith(" default"):
        value = value.removeprefix("ollama:").removesuffix(" default")
    return value if len(value) <= 128 and config.OLLAMA_MODEL.fullmatch(value) else None


def attempt_model(attempt):
    """Only a local attempt with a consistent identity can supply failure evidence."""
    if attempt.get("tool") != "ollama":
        return None
    model = model_tag(attempt.get("model"))
    reported = attempt.get("model_id")
    return model if reported in (None, "") or model_tag(reported) == model else None


def _record(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _identity(value):
    return value if isinstance(value, str) and 0 < len(value) <= 4096 else None


def _number(value):
    return value if type(value) is int and 0 < value <= 2**31 - 1 else None


def _hex(value, length):
    return value if isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) else None


def _event_id(event):
    value = event.get("event_id")
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
        return value
    return None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _time(value):
    if type(value) in (int, float) and 0 < value < 253402300800:
        return value
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value).timestamp()
            return parsed if 0 < parsed < 253402300800 else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _started(record):
    return _time(_record(record.get("timing")).get("started")) or _time(record.get("started"))


def _launched(attempt, kind):
    if "launched" in attempt:
        return attempt["launched"] is True
    # The chat writer appends attempts after launch. Older workers lack
    # a launch flag and need durable evidence that the process existed.
    return kind == "chat" or bool(_number(attempt.get("pid")) or
                                  _time(_record(attempt.get("timing")).get("started")))


def _trial_event(event, kind, source, turn, number, model):
    attempt = number if kind == "worker" else None
    if (not model or model_tag(event.get("model")) != model or event.get("kind", kind) != kind
            or event.get("task_type") not in trial.TASKS[kind]
            or event.get("source_id", source) != source or event.get("turn", turn) != turn
            or event.get("attempt", attempt) != attempt):
        return {}
    return event


def _reviews(state, event, attempt, successor):
    """Combined reviews name the event. Older reviews were timestamped between attempts."""
    event_id = _event_id(event)
    start, end = _started(attempt), _started(successor)
    seen = set()
    for review in reversed(_rows(state.get("reviews"))):
        if review.get("state") not in ("done", "fixing"):
            continue
        ref = review.get("trial_event_id")
        if ref is not None:
            if event_id and ref == event_id and event_id not in seen:
                seen.add(event_id)
                yield review
        elif (at := _started(review)) is not None and start is not None and at >= int(start):
            if (end is not None and at < end) or not successor:
                yield review


def _grade(event, reviews, kind, task, citation):
    reviewer = _record(event.get("reviewer"))
    status, raw, ref = reviewer.get("status"), event.get("judgment"), reviewer.get("review_ref")
    grade = dict(status="not_applicable", total=None, usable=None, accepted=None, below_eight=None,
                 evidence=None, problem=None, combined=False, handoff_appropriate=None)
    if not event:
        return grade
    linked = _event_id(event)
    grade["combined"] = bool(linked and ref in (None, linked) and any(r.get("trial_event_id") == linked for r in reviews))
    if (status == "unsampled" and kind == "worker") or status == "pending":
        grade["status"] = status
        return grade
    if status in ("interrupted", "unavailable"):
        grade["status"] = status
        return grade
    grade["status"] = "missing"
    if status == "invalid" or status == "ok" or raw is not None:
        grade["status"] = "invalid"
        if status not in (None, "ok") or (ref is not None and not grade["combined"]):
            return grade
        try:
            judgment = trial.score(raw, saved=True)
        except (TypeError, ValueError):
            return grade
        below = judgment["total"] < 8
        project = task in ("project_qa", "script_qa")
        accepted = trial.accepts_grade(judgment, task, kind=kind)
        if project and accepted:
            accepted = True if citation == "passed" else False if citation == "failed" else None
        if kind == "worker" and _record(_record(event.get("pilot")).get("verification")) and (
                judgment.get("problem") not in (None, "none")):
            accepted = False
        problem = trial.problem(judgment)
        if problem == "handoff" and accepted is False:
            problem = judgment.get("problem", "none")
        if project and judgment["evidence"] < 2 and judgment["usable_as_is"]:
            problem = "evidence"
        grade.update(status="valid", total=judgment["total"], usable=judgment["usable_as_is"], accepted=accepted,
                     below_eight=below, evidence=judgment["evidence"],
                     problem=problem if problem in trial.MAXIMUM else None,
                     handoff_appropriate=judgment["handoff_appropriate"])
    return grade


def _chat_metadata(chat, turn, event, legacy, number, next_local):
    """Legacy trial takeovers were written at process launch. A destination alone is a reservation."""
    takeover = _record(event.get("takeover"))
    saved_launch = (takeover.get("tool") in HOSTED and type(takeover.get("finished")) is bool
                    or _number(event.get("hosted_calls")))
    saved_finish = takeover.get("finished") is True and (saved_launch or legacy)
    def matches(reply):
        n = _number(reply.get("attempt"))
        return (reply.get("turn") == turn and _hosted_reply(reply)
                and (legacy and n is None or n is not None and n > number and (next_local is None or n < next_local)))

    # Older ledgers may only name the turn. The legacy trial had one local invocation.
    replies, failures = (_rows(chat.get(key)) for key in ("replies", "trial_failed"))
    if any(matches(r) for r in replies):
        return True, True
    saved_launch = saved_launch or any(matches(r) for r in failures)
    return bool(saved_launch or saved_finish), saved_finish


def _hosted_reply(reply):
    # A ledger entry records a launched call, but only recognize Baton provider names.
    name = reply.get("model")
    return isinstance(name, str) and re.fullmatch(
        r"(?:(?:gpt|claude|grok|opus|sonnet|haiku)-[a-z0-9.\-]+|opus|sonnet|haiku) (?:low|medium|high|xhigh|max)", name)


def _version(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}", value) else None


def _classify(record, att, later, event, kind, chat, turn, legacy, number, next_local, model):
    local = _record(_record(record.get("timing")).get("local"))
    if local.get("bypass") is True and not _time(local.get("started")) and att.get("launched") is not True:
        return None
    task = event.get("task_type") or (record.get("route") if kind == "worker" else None)
    if task not in (WORKER_TASKS if kind == "worker" else CHAT_TASKS):
        task = ("project_qa" if _record(record.get("explanation")) or att.get("plan") == "project"
                else "simple_chat" if att.get("plan") == "simple" else kind)
    status = record.get("status") if kind == "worker" else _record(record.get("timing")).get("outcome")
    outcome, trial_outcome = att.get("outcome"), event.get("outcome")
    queue_stop = local.get("reason") if _time(local.get("started")) == _started(att) else None
    stop = next((code for code in (att.get("stopped"), event.get("stopped"), queue_stop)
                 if code in STOP_CODES), None)
    if stop in ("queue_expired", "already_used", "trial_expired", "deleted"):
        return None
    successor = next((a for a in later if _launched(a, kind)), {})
    hosted = [a for a in later if a.get("tool") in HOSTED and _launched(a, kind)]
    took, saved_finish = bool(hosted), False
    if kind == "chat":
        saved_launch, saved_finish = _chat_metadata(chat, turn, event, legacy, number, next_local)
        took = took or saved_launch
    if hosted and hosted[-1].get("outcome") not in SUCCESS[kind]:
        saved_finish = False
    final = ("finished" if status == ("done" if kind == "worker" else "reply") or saved_finish
             or (legacy and trial_outcome == "answer") else
             "cancelled" if status == "stopped" else
             "interrupted" if status == "interrupted" else
             "unfinished" if status in FAILED + ("needs_decision", "limit_stopped", "paused") else None)
    hosted_finished = took and (final == "finished" and hosted[-1].get("outcome") in SUCCESS[kind]
                                if hosted else saved_finish)
    reviews = list(_reviews(record, event, att, successor)) if kind == "worker" else []
    findings = {"open": 0, "fixed": 0, "rejected": 0}
    for review in reviews:
        for finding in _rows(review.get("findings")):
            for state in findings:
                findings[state] += finding.get("is") == state
    project_question = task in ("project_qa", "script_qa")
    citation = trial.saved_citation_check(event) if project_question else None
    answered = False
    if project_question and not event and kind == "chat" and _record(record.get("explanation")):
        if outcome == "said":
            citation = "passed"
        elif outcome == "error" and any(r.get("turn") == turn and r.get("attempt") == att.get("n")
                                       and model_tag(r.get("model")) == model for r in _rows(chat.get("replies"))):
            # Ordinary explanations save successful runner usage before validating citations.
            # Their general tool_error is then the rejection itself, not a broken runner.
            citation, answered = "failed", stop == "tool_error"
    grade = _grade(event, reviews, kind, task, citation)
    if (outcome in (None, "pending") and trial_outcome in (None, "pending")
            and not (legacy and stop and trial_outcome is None) and status not in ("interrupted", "stopped")):
        return None
    if grade["status"] == "pending" and not took and final is None:
        return None
    requested = bool(trial_outcome == "handoff" or _identity(event.get("handoff_to")) or _identity(att.get("handoff"))
                     or att.get("handoff_requested") is True)
    check = _record(att.get("verification"))
    exact = _record(_record(event.get("pilot")).get("verification"))
    failed_checks = []
    repair = _record(event.get("quick_repair"))
    repair_result = None
    if (kind == "worker" and task == "bulk" and repair.get("version") == qwen_repair.VERSION
            and repair.get("initial_failure") == qwen_repair.FAILURE):
        failed_checks.append(qwen_repair.FAILURE)
        if repair.get("outcome") in ("verified", "failed", "timed_out", "interrupted", "control", "ineligible"):
            repair_result = repair["outcome"]
    if citation == "failed":
        failed_checks.append("citations")
    if (check.get("outcome") == "failed" and check.get("kind") == "exact_replacement") or exact.get("outcome") == "failed":
        failed_checks.append("exact_replacement")
    if outcome == "checks_failed" or stop in ("checks_failed", "failed_check") or any(
            c.get("outcome") == "failed" for c in _rows(check.get("checks"))):
        failed_checks.append("tests")
    cancelled = (outcome == "stopped" or stop == "stopped" or (
        not successor and not took and
        (status == "stopped" or record.get("stop_requested") is True)))
    interrupted = ("interrupted" in (stop, outcome, trial_outcome)
                   or (not successor and not took and status == "interrupted"))
    signals = dict(
        cancelled=cancelled,
        scope_refused=att.get("scope_refused") is True or stop in ("scope_refused", "outside_files"),
        infrastructure=stop in ("tool_error", "timed_out", "runtime_expired", "unconfirmed") and not answered or
        outcome == "unconfirmed" or (interrupted and not cancelled),
        failed_check=bool(failed_checks),
        invalid_grade=grade["status"] == "invalid",
        rejected_grade=grade["accepted"] is False,
        missing_grade=grade["status"] in ("missing", "unavailable", "interrupted") and
        (trial_outcome in SUCCESS[kind] or requested or took),
        finding=bool(findings["open"] or findings["fixed"]),
        failed_outcome=outcome in FAILED and outcome not in ("interrupted", "unconfirmed") or
        stop in ("out_of_room", "too_many_steps", "going_in_circles", "not_finished", "error", "wrong_result", "unsupported") or
        (kind == "worker" and outcome == "done" and not successor and status == "not_finished"),
        takeover=took,
    )
    flags = [name for name in PRECEDENCE if signals[name]]
    if not flags and requested:
        flags = ["failed_outcome"]
    if not flags:
        return None
    category = flags[0]
    aggregate_stop = {
        "cancelled": "stopped", "scope_refused": "scope_refused", "infrastructure": "interrupted",
        "failed_check": "checks_failed" if outcome == "checks_failed" else "failed_check",
        "invalid_grade": "invalid_grade", "rejected_grade": "low_grade", "finding": "finding",
    }.get(category, outcome if outcome in STOPS else "other")
    if stop in STOPS and category not in ("cancelled", "scope_refused"):
        aggregate_stop = stop
    elif stop == "runtime_expired" and category == "infrastructure":
        aggregate_stop = "timed_out"
    elif stop == "outside_files" and category == "scope_refused":
        aggregate_stop = stop
    problem = (failed_checks[0] if category == "failed_check" else grade["problem"]
               if category == "rejected_grade" else aggregate_stop if category in ("infrastructure", "failed_outcome")
               else "exact_text" if category == "scope_refused" and isinstance(att.get("refusals"), list) and
               att["refusals"] and all(r == "exact_text" for r in att["refusals"]) else None)
    at = _time(event.get("at")) or _started(att)
    return dict(task=task, category=category, signals=flags[1:] + (["below_eight"] if grade["below_eight"] else []),
                stop=aggregate_stop, check=failed_checks[0] if failed_checks else None, citation_check=citation,
                grade=grade, findings=findings, handoff_requested=requested, takeover_launched=took,
                repair_outcome=repair_result or ("fixed" if findings["fixed"] else None),
                takeover="finished" if hosted_finished else "unfinished" if took else "none", final_result=final,
                local_result=outcome if outcome in SUCCESS[kind] + FAILED + ("stopped", "needs_decision") else
                trial_outcome if trial_outcome in ("answer", "handoff", "interrupted") else None,
                requested_model=model, confirmed_model=model if att.get("model_id") else None,
                date=datetime.fromtimestamp(at, timezone.utc).date().isoformat() if at else None,
                baton_fingerprint=_hex(att.get("baton_fingerprint") or event.get("baton_fingerprint"), 16),
                runner_version=_number(att.get("runner_version") or event.get("runner_version")),
                verifier_version=_number(exact.get("version")) or _number(check.get("version")),
                ollama_version=_version(att.get("ollama_version") or event.get("ollama_version")),
                pattern_id=_digest([1, model, task, category, problem]))


def observe(states, chats, origins=None):
    """Return one safe failure observation per launched Qwen occurrence in visible history.

    origins, when given, is filled with (saved record, attempt number) by occurrence ID, for private use only.

    Pass snapshots oldest first when their saved update times are equal or absent.
    A later snapshot can revise an occurrence or remove failure evidence after a correction.
    """
    observations = {}

    def collect(owner, record, kind):
        project, source = _identity(owner.get("project")), _identity(owner.get("id"))
        if not project or not source:
            return
        candidates = record.get("attempts")
        candidates = candidates if isinstance(candidates, list) else []
        event = _record(record.get("qwen_trial"))
        turn = (_identity(record.get("id")) or _identity(event.get("turn"))) if kind == "chat" else None
        if kind == "chat" and not turn:
            return
        legacy = kind == "chat" and record.get("attempts") in (None, [])
        if legacy and event.get("launched", True) is True:
            if (event.get("outcome") in ("answer", "handoff", "interrupted") or
                    event.get("stopped") in STOP_CODES):
                candidates = [dict(n=1, tool="ollama", model=event.get("model"))]
        # A saved attempt number remains the same across repeat snapshots.
        attempts = {(_number(a.get("n")) or i): a for i, a in enumerate(candidates, 1) if isinstance(a, dict)}
        ordered = sorted(attempts.items())
        for i, (number, att) in enumerate(ordered):
            model = attempt_model(att)
            if not model or not _launched(att, kind):
                continue
            attached = event if kind == "chat" else _record(att.get("trial"))
            # Only the first local call owns the turn-level trial event.
            if kind == "chat" and any(a.get("tool") == "ollama" and _launched(a, kind) for _, a in ordered[:i]):
                attached = {}
            attached = _trial_event(attached, kind, source, turn, number, model)
            if legacy and not attached:
                continue
            later, next_local = [], None
            for n, a in ordered[i + 1:]:
                if a.get("tool") == "ollama" and _launched(a, kind):
                    next_local = n
                    break
                later.append(a)
            saved = _event_id(attached)
            occurrence = _digest([1, project, kind, source, turn, saved or number])
            version = _time(owner.get("updated")) or _time(_record(record.get("timing")).get("terminal")) or 0
            if occurrence not in observations or version >= observations[occurrence][0]:
                row = _classify(record, att, later, attached, kind, owner if kind == "chat" else {}, turn,
                                legacy, number, next_local, model)
                observations[occurrence] = version, dict(row, occurrence_id=occurrence, kind=kind) if row else None
                if origins is not None:
                    origins[occurrence] = record, number

    for state in _rows(list(states)):
        if not (state.get("plan_only") or state.get("binned") or state.get("cleared")):
            collect(state, state, "worker")
    for chat in _rows(list(chats)):
        if not (chat.get("deleted") or chat.get("cleared")):
            for turn in _rows(chat.get("messages")):
                if turn.get("kind") == "you":
                    collect(chat, turn, "chat")
    return [row for _, row in (observations[key] for key in sorted(observations)) if row is not None]
