"""How much a chat's model re-reads with each message, and when a new chat is the better idea.

The size is what the model was sent on the last request of its last reply, as the tool itself reported it, never the
total of a reply that took several requests. Claude reports every request in its events; Codex does in its session file.
It belongs to the session now in use, so after a switch, or a session that was lost, it isn't known until the next reply.
Each reply's numbers are kept in its chat, without any text: {"at", "model", "size", "input", "cached", "output",
"minutes" since the message before, "showing": whether the tip was there, "used": whether its button began this chat}.
"""
import glob
import json
import os
import re

from . import runs


# Measuring
def of_request(event):
    """The size of the request behind one of Claude's events, or 0 when it isn't about one."""
    if event.get("type") != "assistant" or event.get("parent_tool_use_id"):
        return 0
    usage = (event.get("message") or {}).get("usage") or {}
    return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def codex_reply(thread_id):
    """{'size', 'input', 'cached', 'output'} of the last reply in a Codex session, or None. The totals there, and in
    Codex's own last event, are the whole session's, so what was there before the reply is taken off."""
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    files = glob.glob(os.path.join(home, "sessions", "*", "*", "*", f"rollout-*{thread_id}.jsonl")) if thread_id else []
    before, total, last = {}, {}, None
    try:
        with open(max(files, key=os.path.getmtime), "rb") as f:
            for raw in f:
                if b'"token_count"' not in raw and b'"task_started"' not in raw:
                    continue
                said = json.loads(raw).get("payload") or {}
                if said.get("type") == "task_started":
                    before, last = total, None
                elif said.get("type") == "token_count" and said.get("info"):
                    total, last = said["info"]["total_token_usage"], said["info"]["last_token_usage"]
        if not last or not last["input_tokens"]:
            return None
        new = {k: total[k] - before.get(k, 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
        return {"size": last["input_tokens"], "input": new["input_tokens"] - new["cached_input_tokens"],
                "cached": new["cached_input_tokens"], "output": new["output_tokens"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # no file, or a shape this version doesn't know: then the size isn't known


def codex_total(thread_id):
    """Everything a Codex session has used, as its last event would have said, or None."""
    home, last = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), None
    files = glob.glob(os.path.join(home, "sessions", "*", "*", "*", f"rollout-*{thread_id}.jsonl")) if thread_id else []
    try:
        with open(max(files, key=os.path.getmtime), "rb") as f:
            for raw in f:
                if b'"total_token_usage"' in raw:
                    last = json.loads(raw)["payload"]["info"]["total_token_usage"]
        return last if last and last["input_tokens"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


# Suggesting
def last_said(chat):
    """When you or the chat last said something. A job's report doesn't count: no model reads the chat for it."""
    return next((m["at"] for m in reversed(chat["messages"]) if m["kind"] in ("you", "chat")), None)


def asks(text):
    """Whether an answer ends by asking you something, maybe with the choices listed under it."""
    lines = [x.strip(" \t*_`\"”)") for x in text.splitlines() if x.strip()]
    while len(lines) > 1 and re.match(r"([-*•]|\w{1,2}[.):])\s", lines[-1]) and not lines[-1].endswith("?"):
        lines.pop()
    return bool(lines) and lines[-1].endswith("?")


def reason(size, limits, going, finished, away):
    """Why to start a new chat now, in words, or None. going is how many jobs run; away is whether you've been."""
    late = f"ou've been away over {spell(limits['away_minutes'])}, so your next message re-reads all of it"
    then = "this job finishes" if going == 1 else "these jobs finish"
    if size > limits["firm_over"]:
        if going:
            return f"This chat is far too long. Start a new one as soon as {then}"
        return (f"This chat is far too long, and y{late}" if away else "This chat is far too long") + ". Start a new one now"
    if size > limits["warn_over"]:
        return f"Start a new chat when {then}" if going else f"Y{late}" if away else "This chat is very long"
    if size < limits["tip_from"]:
        return None
    return f"Y{late}" if away else "This work is done" if finished else None


def still(going):
    """What a tip that is there already says while none of its reasons holds any more: you carried on, say."""
    return f"Start a new chat when {'this job finishes' if going == 1 else 'these jobs finish'}" if going else "This chat is getting long"


def spell(minutes):
    if minutes % 60 == 0:
        return "an hour" if minutes == 60 else f"{minutes // 60:g} hours"
    return f"{minutes:g} minutes"


# `baton stats`
def stats(project, everywhere, away_minutes):
    """The averages over every saved reply of this project's chats, as lines."""
    chats = []
    for path in (runs.home() / "chats").glob("*.json"):
        try:
            chat = json.loads(path.read_text())
            if everywhere or chat["project"] == str(project):
                chats.append(chat)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # damaged, as in the app
    replies = [r for c in chats for r in c.get("replies", [])]
    if not replies:
        return []
    sizes = [r["size"] for r in replies if r["size"]]
    late = [r["input"] for r in replies if r["input"] is not None and (r["minutes"] or 0) > away_minutes]
    soon = [r["input"] for r in replies if r["input"] is not None and r["minutes"] is not None and r["minutes"] <= away_minutes]
    used, showing = sum(bool(c.get("from")) for c in chats), sum(r["showing"] for r in replies)
    lines = [f"chats in baton app: {len(replies)} {'reply' if len(replies) == 1 else 'replies'}"
             + (f", chat size {k(average(sizes))} on average, {k(max(sizes))} at most" if sizes else ", chat size not known")]
    lines.append(f"  after a break over {spell(away_minutes)}: " + (f"{len(late)} {'reply' if len(late) == 1 else 'replies'}, {k(average(late))} new input each on average" if late else "no replies")
                 + (f" ({k(average(soon))} without such a break)" if soon else ""))
    lines.append(f"  \"Start a new chat\": used {used} {'time' if used == 1 else 'times'}; the tip was showing for {showing} of {len(replies)} messages")
    return lines


def average(numbers):
    return sum(numbers) / len(numbers)


def k(n):
    return f"{n / 1000:.0f}k" if n >= 1000 else f"{n:.0f}"
