"""Big work in a chat (the plan_big_chat_work setting): a planning job first, then parts that each carry its plan.

The chat model judges what is big, and asks for a planning job. Everything after that is kept here, not left to the
model: the plan is shown to you whole, no other job of the chat starts until it's ready and you've written since, and
each part of a checklist made from it gets it. chat["plan"] is the latest one: {"run": the job that wrote it,
"list": the number of the checklist made from it, or None as long as there's none}.
"""
from . import runs, watch

FLAG = "--plan-only"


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
