"""Optional v1 journey records. All instants are UTC Unix seconds, like created.
Only observed boundaries are recorded. Old local-time strings aren't UTC timestamps.
"""
import json
import math
import re
import statistics
import time

from . import reviewed, runs

NUMBERS = ("input", "cached", "output")


def now():
    return time.time()


def submission(at=None, **origin):
    return dict(version=1, submitted=now() if at is None else at, **origin)


def dispatched(raw):
    """Only carry dispatch metadata across the process boundary, never arbitrary JSON."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1 or not _time(data.get("submitted")):
        return None
    timing = submission(data["submitted"])
    for key in ("queued", "dispatched", "prepared"):
        if _time(data.get(key)):
            timing[key] = data[key]
    for key in ("chat", "turn", "plan", "step"):
        if isinstance(data.get(key), str) and re.fullmatch(r"[\w-]{1,80}", data[key]):
            timing[key] = data[key]
    if data.get("preparation") in ("single", "shared"):
        timing["preparation"] = data["preparation"]
    if isinstance(data.get("prepared_by"), str) and re.fullmatch(r"[\w.:/ -]{1,80}", data["prepared_by"]):
        timing["prepared_by"] = data["prepared_by"]  # a model's name, shown on the job's card
    if isinstance(data.get("prior_dispatches"), list):
        timing["prior_dispatches"] = [i for i in data["prior_dispatches"] if isinstance(i, str) and re.fullmatch(r"[\w-]{1,80}", i)]
    if isinstance(data.get("waits"), list):
        for w in data["waits"]:
            if (isinstance(w, dict) and _time(w.get("started")) and _time(w.get("ended"))
                    and w.get("reason") in ("scheduler", "held", "refused", "you", "migration", "after", "look", "paused",
                                            "files", "room", "plans", "left")):
                timing.setdefault("waits", []).append(dict(started=w["started"], ended=w["ended"],
                                                          reason=w["reason"], human=w.get("human") is True))
    return timing


def begin(record, at=None):
    record["timing"] = dict(version=1, started=now() if at is None else at)


def end(record, at=None):
    timing = record.get("timing") or {}
    if "started" in timing and "ended" not in timing:
        timing["ended"] = now() if at is None else at


def waiting(timing, reason, at, *, human=False):
    """Transition once, even when the scheduler observes the same block on every tick."""
    waits = timing.get("waits") or []
    if waits and "ended" not in waits[-1]:
        if waits[-1]["reason"] == reason and waits[-1].get("human") == human:
            return
        waits[-1]["ended"] = at
    if reason:
        timing.setdefault("waits", []).append(dict(reason=reason, started=at, human=human))


def terminal(record, outcome, at=None):
    timing = record.setdefault("timing", {"version": 1})
    at = now() if at is None else at
    timing.update(terminal=at, outcome=outcome)
    waiting(timing, "decision" if outcome == "needs_decision" else None, at, human=True)


def resume(record, at):
    timing = record.setdefault("timing", {"version": 1})
    waiting(timing, None, at)
    if "terminal" in timing:
        timing.setdefault("pauses", []).append(dict(started=timing.pop("terminal"), ended=at,
                                                     outcome=timing.pop("outcome", None)))


def _time(value):
    return type(value) in (int, float) and 0 <= value < 10**12


def seconds(intervals):
    """Length of a union, including nested intervals only once."""
    total, last = 0, 0
    for start, stop in sorted((a, b) for a, b in intervals if _time(a) and _time(b) and b >= a):
        total += max(0, stop - max(start, last))
        last = max(stop, last)
    return total


def _human_waits(timing, start, stop):
    return [(max(start, w["started"]), min(stop, w.get("ended", stop)))
            for w in timing.get("waits", []) if w.get("human") and _time(w.get("started"))
            and _time(w.get("ended", stop))]


def elapsed(record, at=None):
    """Wall and comparison seconds since submission. Supply at for a live observation."""
    timing = record.get("timing") or {}
    start, stop = timing.get("submitted"), timing.get("terminal", at)
    if at is not None and timing.get("outcome") == "needs_decision":
        stop = at
    if not (_time(start) and _time(stop) and start <= stop):
        return None
    human = seconds(_human_waits(timing, start, stop))
    return dict(total=stop - start, human=human, elapsed=stop - start - human)


def outside_local(record):
    """Observed overhead for a replacement local interval. Never count overlapping waits twice."""
    timing = record.get("timing") or {}
    local = timing.get("local") or {}
    start, stop = timing.get("submitted"), timing.get("terminal")
    queued, ended = local.get("queued"), local.get("ended")
    if all(map(_time, (start, queued, ended, stop))) and start <= queued <= ended <= stop:
        return stop - start - seconds([*_human_waits(timing, start, stop), (queued, ended)])
    return None


def duration_summary(journeys):
    """Median and nearest-rank p90 among completed journeys with observed boundaries."""
    journeys = [j for j in journeys if j is not None]
    if not journeys:
        return dict(n=0, median=None, p90=None, human=None)
    ordered = sorted(j["elapsed"] for j in journeys)
    return dict(n=len(ordered), median=statistics.median(ordered), p90=ordered[math.ceil(.9 * len(ordered)) - 1],
                human=statistics.median(j["human"] for j in journeys))


def comparison_usage(local, hosted, completed):
    """Use the same hosted bill per journey on both sides, including failed local journeys."""
    def totals(bills):
        total = tokens()
        for bill in bills:
            add(total, bill)
        return dict(total, n=len(bills))

    spent, baseline = totals(local), totals(hosted)
    net = None
    if local and hosted and spent["complete"] and baseline["complete"]:
        amount = sum(baseline[k] for k in NUMBERS)
        net = round(amount * completed / len(hosted) - sum(spent[k] for k in NUMBERS))
    return spent, baseline, net


def phases(record):
    """Observed seconds by phase. Overlapping activities (shadow, verification) are
    useful independently. Use elapsed() for the journey, never sum these buckets."""
    spans = {}

    def include(kind, span):
        start, stop = span.get("started"), span.get("ended")
        if _time(start) and _time(stop) and start <= stop:
            spans.setdefault(kind, []).append((start, stop))

    timing = record.get("timing") or {}
    include("preparation", dict(started=timing.get("submitted"), ended=timing.get("prepared")))
    include("routing", dict(started=timing.get("routing_started"), ended=timing.get("routing_ended")))
    for wait in timing.get("waits", []):
        include(wait["reason"], wait)
    for attempt in record.get("attempts", []):
        include(attempt.get("role", "worker"), attempt.get("timing") or {})
        for check in (attempt.get("verification") or {}).get("checks", []):
            include("verification", check)
    for review in reviewed.all_of(record):
        include("review", review.get("timing") or {})
    for event in [record.get("qwen_trial"), *(a.get("trial") for a in record.get("attempts", []))]:
        grade = (event or {}).get("reviewer") or {}
        if not grade.get("review_ref"):
            include("grade", grade.get("timing") or {})
    include("shadow", (record.get("trial_shadow") or {}).get("timing") or {})
    return {kind: seconds(intervals) for kind, intervals in spans.items()}


def tokens():
    return dict(input=0, cached=0, output=0, complete=True)


def add(total, record):
    """Input already excludes cache. Preserve known amounts even in an incomplete call."""
    amounts = record.get("tokens", record) or {}
    for key in NUMBERS:
        value = amounts.get(key)
        if type(value) is int and value >= 0:
            total[key] += value
        else:
            total["complete"] = False
    if not record.get("counted", record.get("complete", "tokens" not in record)):
        total["complete"] = False
    for extra in (record.get("extra") or {}).values():
        add(total, extra)


def sorter_calls(state, entries=None):
    """A failed dispatch may have made calls before a later dispatch created a run."""
    ids = {state.get("id"), *(state.get("timing") or {}).get("prior_dispatches", [])}
    seen = set()
    for call in runs.sorter_calls() if entries is None else entries:
        if call.get("project") != state.get("project") or call.get("run") not in ids:
            continue
        identity = call.get("call_id")
        if identity and identity in seen:
            continue
        seen.add(identity)
        yield call


def _chat_calls(chat, turn):
    """The reply and failure rows hold usage. Attempts also survive a sudden stop."""
    ended = set()
    event = turn.get("qwen_trial") or {}
    found = 0
    for source in ("replies", "trial_failed"):
        for reply in chat.get(source, []):
            if reply.get("turn") != turn["id"] or (reply.get("model") or "").startswith("ollama:"):
                continue
            n = reply.get("attempt")
            if n is not None and n in ended:
                continue
            ended.add(n)
            found += 1
            yield "chat", reply
    for attempt in turn.get("attempts", []):
        if attempt.get("tool") in reviewed.NAME and attempt["n"] not in ended:
            found += 1
            yield "chat", attempt
    if not found and event.get("takeover"):
        yield "chat", event["takeover"]
    elif found < event.get("hosted_calls", 0):
        yield "chat", {"counted": False}  # an older handoff interrupted before it left usage
    by = event.get("reviewer") or {}
    if by.get("status") == "pending" and by.get("timing"):
        yield "grade", by
    yield from _grades({"messages": [turn]})  # trial_failed was already counted above


def _grades(state):
    # trial_calls resolves review_ref against ordinary reviews and deduplicates events.
    for call in reviewed.trial_calls(state):
        if call["kind"] == "reviews":
            yield "grade", dict(call, counted=not call["low"])
    pending = state.get("trial_review")
    if pending and pending.get("timing"):
        yield "grade", pending


def hosted(record, *, sorters=None, chat=None):
    """Hosted usage for a run state or a chat turn. Supply its source chat for preparation.
    Shared planning stays on the originating turn. Never add event takeover summaries to
    the actual attempts. legacy distinguishes records predating submission tracking.
    """
    total = tokens()
    calls = {}
    timing = record.get("timing") or {}

    def charge(kind, row):
        bucket = calls.setdefault(kind, dict(tokens(), n=0))
        bucket["n"] += 1
        add(bucket, row)
        add(total, row)

    if "project" in record:
        for call in sorter_calls(record, sorters):
            if call.get("tool") != "ollama":
                charge("sorter", dict(call, counted=call.get("counted", call.get("tokens") is not None)))
        for attempt in record.get("attempts", []):
            if attempt.get("tool") in reviewed.NAME and attempt.get("launched", True):
                charge("worker", attempt)
        for review in reviewed.all_of(record):
            if review.get("state") == "skipped" and not (review.get("timing") or review.get("pid")
                    or any((review.get("tokens") or {}).values()) or not review.get("counted", True)):
                continue
            charge("review", review)
        for kind, row in _grades(record):
            charge(kind, row)
        if timing.get("preparation") == "single":
            source = None
            if (chat and not chat.get("deleted") and not chat.get("cleared")
                    and chat.get("project") == record["project"] and chat.get("id") == timing.get("chat")):
                source = next((m for m in chat.get("messages", []) if m.get("id") == timing.get("turn")), None)
            if source:
                for _, row in _chat_calls(chat, source):
                    charge("preparation", row)
            else:
                total["complete"] = False
    elif chat:
        for kind, row in _chat_calls(chat, record):
            charge(kind, row)
    else:
        total["complete"] = False
    return dict(total, calls=calls, legacy="submitted" not in timing)
