"""What was saved of a job's independent review (run.state["reviews"]), and the words and numbers made from it.

review.py does the review. This only reads, and imports nothing but runs, so the stats can use it too. After a run is cleared
away a review keeps numbers and no text: "numbers" stands where its findings and unseen files were.
"""
from datetime import datetime

from . import runs

NAME = {"claude": "Claude", "codex": "Codex", "grok": "Grok"}
# Why a review was skipped, when what was saved has no words of its own for it
SKIPPED = {"missing": "the reviewer isn't installed", "error": "the reviewer hit an error", "time": "the reviewer took too long",
           "unreadable": "its answer couldn't be read", "no_diff": "there were no changes it could be shown"}
NUMBERS = ("found", "fixed", "rejected", "open", "dropped", "unseen")
UNTESTED = "Tests weren't run again after the fixes"
SINCE = "first changed in the fix turn, after the review"  # why such a file is unseen
NOT_AGAIN = "The fixes weren't reviewed again"


def all_of(state):
    """Every review a run has had, oldest first: one that was cut off may be followed by another."""
    return state.get("reviews") or []


def latest(state):
    found = all_of(state)
    return found[-1] if found else None


def counts(review):
    """{"found", "fixed", "rejected", "open", "dropped", "unseen"}"""
    if "numbers" in review:
        return {key: review["numbers"].get(key, 0) for key in NUMBERS}
    findings = review.get("findings") or []
    out = {how: sum(f.get("is") == how for f in findings) for how in ("fixed", "rejected", "open")}
    return dict(out, found=len(findings), dropped=review.get("dropped", 0), unseen=len(review.get("unseen") or []))


def open_findings(review):
    return [f for f in review.get("findings") or [] if f.get("is") == "open"] if review else []


def settled(state):
    """Whether no review is unfinished and no finding was left open or rejected. Accepted fixes are fine."""
    last = latest(state)
    return (not last or last.get("state") in ("done", "skipped")) and not any(
        f.get("is") != "fixed" for r in all_of(state) for f in r.get("findings") or [])


def line(review):
    """The one line about a review, for the card and the report. "" when there is none."""
    if not review:
        return ""
    state, who = review.get("state"), review.get("model") or "another model"
    if state == "running":
        return f"Being reviewed by {who}"
    if state == "cut off":
        return "Not reviewed: the review was stopped"
    if state == "skipped":
        if review.get("skip") == "plan":
            return f"Not reviewed: {NAME.get(review.get('tool'), 'the reviewer')}'s plan is out"
        return f"Not reviewed: {review.get('why') or SKIPPED.get(review.get('skip'), 'the review was skipped')}"
    n = counts(review)
    if state == "fixing":
        said = f"{n['found']} found, being fixed"
    elif n["found"]:
        said = ", ".join(f"{n[key]} {key}" for key in ("found", "fixed", "rejected", "open") if n[key])
    else:
        said = "nothing found"
    if n["unseen"]:
        said += f", {n['unseen']} {'file' if n['unseen'] == 1 else 'files'} not seen"
    return f"Reviewed by {who}: {said}"


def shown(review, going=False):
    """What a card says of a review, or None when there is none: {"line", "open": the findings to check, "untested": UNTESTED
    or ""}. going: the job is still running."""
    if not review:
        return None
    if review.get("state") == "running" and not going and not still_going(review):
        review = dict(review, state="cut off")  # baton ended during it
    fixing = going and review.get("state") == "fixing"  # none of them has been answered yet
    return {"line": line(review), "untested": UNTESTED if review.get("untested") else "",
            "open": [] if fixing else [{k: f.get(k, "") for k in ("file", "line", "problem", "fails")} for f in open_findings(review)]}


def said(finding):
    """One finding in words."""
    problem = finding.get("problem", "")
    return f"{finding.get('file')}:{finding.get('line')}: {problem}{'' if problem.endswith(('.', '!', '?', '…')) else '.'} How it fails: {finding.get('fails', '')}"


def check_this(shown):
    """What goes under "Check this", a line each. shown is what shown() gave."""
    return ([shown["untested"]] if shown["untested"] else []) + [said(f) for f in shown["open"]] if shown else []


def lists(state):
    """What the full report says besides the line: {"line", "unseen", "rejected": a line each, "fixes": that they weren't
    reviewed again, or ""}. None when the job had no review."""
    review = latest(state)
    if not review:
        return None
    unseen = review.get("unseen") or []
    changed = [f for a in state["attempts"] if a.get("fixes") for f in a["files"]] + [u["path"] for u in unseen if u["why"] == SINCE]
    return {"line": shown(review, state.get("status") == "running")["line"],
            "unseen": [f"{u['path']}: {u['why']}" for u in unseen],
            "rejected": [f"{said(f)} Rejected: {f.get('answer', '')}" for f in review.get("findings") or [] if f.get("is") == "rejected"],
            "fixes": f"{NOT_AGAIN}: {', '.join(dict.fromkeys(changed))}" if changed else ""}


def trial_calls(state):
    """Extra usage only. A combined judgment is already paid for in reviews.
    Keep this projection safe to save after clearing, without even event IDs."""
    if state.get("cleared"):
        return state.get("trial_calls", [])
    calls, seen = [], set()
    combined = {r["trial_event_id"] for r in all_of(state) if r.get("trial_event_id")}

    def add(kind, at, record):
        tokens = record.get("tokens") or {}
        amounts = {k: tokens.get(k) for k in ("input", "cached", "output")}
        known = {k: n for k, n in amounts.items() if type(n) is int and n >= 0}
        low = not record.get("counted") or len(known) != len(amounts)
        calls.append(dict(kind=kind, at=at, low=low, tokens={k: known.get(k, 0) for k in amounts}))

    events = [a.get("trial") for a in state.get("attempts", [])]
    events.extend(m.get("qwen_trial") for m in state.get("messages", []) if isinstance(m, dict))
    events.append(state.get("trial_shadow"))
    for event in events:
        if not event or event.get("event_id") in seen:
            continue
        seen.add(event.get("event_id"))
        try:
            at = datetime.fromisoformat(event["at"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError, OverflowError):
            at = 0
        if event.get("kind") == "shadow" and "tokens" in event:
            add("sorter", at, event)
        reviewer = event.get("reviewer") or {}
        if reviewer.get("review_ref") in combined or reviewer.get("status") == "pending":
            continue
        # Provider off, plan out or cancelled before launch have no call.
        if reviewer.get("status") in ("ok", "invalid") or any((reviewer.get("tokens") or {}).values()) or (
                not reviewer.get("counted") and reviewer.get("skip") in ("time", "plan", "error", "interrupted")):
            add("reviews", at, reviewer)
    for failed in state.get("trial_failed", []):
        at = failed.get("at")
        add("chat", at if type(at) in (int, float) else 0, failed)
    return calls


def figures(state):
    """Every review of a run that has ended, as numbers only, for the stats. They're the same before and after the run is cleared
    away. "how" is reviewed, skipped, cut off or a separate trial judgment. Only reviewed has findings. "called": the reviewer was asked, so its
    tokens count as one time. "low": it was cut off before its tool gave its totals."""
    out = []
    for r in all_of(state):
        if still_going(r):
            continue
        how = {"done": "reviewed", "fixing": "reviewed", "skipped": "skipped"}.get(r.get("state"), "cut off")
        tokens = {k: (r.get("tokens") or {}).get(k) or 0 for k in ("input", "cached", "output")}
        low = not r.get("counted") or (how == "cut off" and not any(tokens.values()))
        out.append(dict(counts(r) if how == "reviewed" else dict.fromkeys(NUMBERS, 0), model=r.get("model") or "?", how=how, tokens=tokens,
                        extra=r.get("extra") or {}, called=how != "skipped" or any(tokens.values()) or low, low=low))
    for call in trial_calls(state):
        if call["kind"] == "reviews":
            out.append(dict.fromkeys(NUMBERS, 0) | dict(model="Codex trial", how="judgment", tokens=call["tokens"],
                                                       extra={}, called=True, low=call["low"]))
    return out


def evidence(state):
    """What `baton show` says of a run's reviews: each one's line, every finding with what came of it, and every file not seen.
    [] when it had no review."""
    out = []
    for review in all_of(state):
        out.append(f"  {shown(review, state.get('status') == 'running')['line']}")
        for n, f in enumerate(review.get("findings") or [], 1):
            out += [f"  {n}. {f.get('is', 'open')} ({f.get('kind', 'bug')}): {said(f)}"] + ([f"     the worker said: {f['answer']}"] if f.get("answer") else [])
        dropped = counts(review)["dropped"]
        if dropped:
            out.append(f"  left out: {dropped} {'finding' if dropped == 1 else 'findings'} without a real file, a line or how it fails")
        out += [f"  not seen: {u['path']}: {u['why']}" for u in review.get("unseen") or []]
        out += [f"  {UNTESTED}"] if review.get("untested") else []
    again = lists(state)["fixes"] if out else ""
    return (["review:"] + out + ([f"  {again}"] if again else [])) if out else []


def numbers(state):
    """The same for a run of a deleted chat: only the lines, without the words an error left in one."""
    found = [f"  {shown(dict(review, why=''))['line']}" for review in all_of(state)]
    return ["review:"] + found if found else []


def still_going(review):
    """Whether the reviewer of a review saved as running is still there."""
    pid, started = review.get("pid"), review.get("pid_started")
    return review.get("state") == "running" and runs.pid_alive(pid) and (not started or runs.started_at(pid) == started)


def final(review):
    """Whether this review is the job's one: any end but being cut off. One left "running" by a crash was cut off."""
    return review.get("state") in ("done", "skipped", "fixing") or still_going(review)
