"""Big work in a chat (the plan_big_chat_work setting): a planning job first, then parts that each carry its plan.

The chat model judges what is big, and asks for a planning job. Everything after that is kept here, not left to the
model: the plan is shown to you whole, no other job of the chat starts until it's ready and you've written since, and
each part of a checklist made from it gets it. chat["plan"] is the latest one: {"run": the job that wrote it,
"list": the number of the checklist made from it, or None as long as there's none}.

A chat that keeps going doesn't wait for you in between: its plan ends with the parts once more, in a form baton can read,
and baton makes the checklist from that and starts them (see onward.py).
"""
import json
import re

from . import runs, watch

FLAG = "--plan-only"
BLOCK = re.compile(r"^[ \t]*```[ \t]*baton-plan[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.M | re.S)


def is_planning(m):
    return m["kind"] == "job" and FLAG in m["flags"]


def flags(cfg):
    """For the planning job: the route for hard work, and nothing may change."""
    return ["--route", cfg["sensitive_route"], FLAG]


def being_made(chat, found):
    """Whether a planning job of this chat is still at it, waits for your answer, or has a plan you haven't been shown."""
    for m in chat["messages"]:
        if not is_planning(m):
            continue
        run = found.get(m["job"])
        status = watch.status_of(run) if run else "running" if m["starting"] else ""
        if status in ("running", "needs_decision") or (status == "done" and not any(p["kind"] == "plan" and p.get("job") == m["job"] for p in chat["messages"])):
            return True
    return False


def not_yet(chat, found):
    """Why no job of this chat may start now, in words for you, or ""."""
    if being_made(chat, found):
        return "the plan isn't ready yet, and you see it before any part starts"
    shown = next((m["n"] for m in reversed(chat["messages"]) if m["kind"] == "plan"), 0)
    if shown and not any(m["kind"] == "you" and not m["direct"] and m["n"] > shown for m in chat["messages"]):
        return "you've only just been shown the plan. Say whether to go ahead"
    return ""


def keep(chat, run_id):
    """A plan was written. The checklist made next is its."""
    chat["plan"] = {"run": run_id, "list": None}


def for_list(chat, n):
    """The run whose plan the parts now written on checklist n carry, or None."""
    plan = chat.get("plan")
    if not plan or plan["list"] not in (None, n):
        return None  # that list was made from no plan, or the plan was for an earlier one
    plan["list"] = n
    return plan["run"]


def unused(chat):
    return bool(chat.get("plan")) and chat["plan"]["list"] is None


def in_use(chat):
    """Whether the checklist as it is now, or the one still to be written, comes from a plan."""
    plan = chat.get("plan")
    return bool(plan) and plan["list"] in (None, (chat.get("parts") or {}).get("n"))


def part_flags(run_id):
    """For a job on one part: the whole plan goes along, and it's sorted by its own task."""
    return ["--plan", str(path(run_id)), "--part"] if run_id else []


def path(run_id):
    return runs.home() / "runs" / run_id / "plan.md"


def text(run_id):
    try:
        return path(run_id).read_text().strip()
    except OSError:
        return ""


def for_baton(run):
    """The parts a finished plan gives baton to start: {'title', 'decisions', 'parts'}, or None when it gave none it can read.
    What is in each part is looked at where requests are."""
    atts = run.state["attempts"]
    found = BLOCK.findall(atts[-1]["messages"][-1]) if atts and atts[-1].get("messages") else []
    try:
        plan = json.loads(found[-1], strict=False) if found else None
    except ValueError:
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("title", ""), str) or not isinstance(plan.get("decisions") or [], list):
        return None
    parts = plan.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip() for p in parts):
        return None
    return {"title": plan.get("title", ""), "decisions": plan.get("decisions") or [], "parts": parts}
