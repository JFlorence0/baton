"""The one dot that says how something is going: a job, a chat with its jobs, or a whole project. The page only draws it.

A dot is {"kind", "at"}, with the moment it finished for one that has. The kinds:
  asks  needs you, failed or didn't finish
  live  is running
  new   finished, and you haven't opened it yet
  seen  finished, and you have
  off   stopped, dismissed, or seen to by baton itself: nothing to look at
"""
import time

from . import watch

URGENT = ("asks", "live", "new")  # the ones a chat or a project shows, the most urgent first


def dot(kind, at=None):
    return {"kind": kind, "at": at}


def of(job, opened):
    """The dot of a job as the page's list has it. opened: whether you've opened it since it finished."""
    status = job["status"]
    if status in ("running", "starting"):
        return dot("live")
    if status == "done":
        if job.get("unproven") == "unfinished":  # an older baton ended it as done. Nothing can be done with it, so it asks only until you've opened it
            return dot("off" if opened else "asks", job["ended"])
        return dot("seen" if opened else "new", job["ended"])
    if status in watch.NEEDS_YOU and not job["dismissed"] and not job.get("handled"):
        return dot("asks", job["ended"])
    return dot("off", job["ended"])


def of_chat_itself(asks, busy, going):
    """What a chat has to show besides its jobs: it asks you something, answers, or is between two jobs."""
    return [dot(kind) for kind, on in (("asks", asks), ("live", busy or going)) if on]


def first(several):
    """The most urgent of these, or None when none needs a look. Of those that finished, the last one."""
    several = list(several)
    for kind in URGENT:
        same = [d for d in several if d["kind"] == kind]
        if same:
            return max(same, key=lambda d: d["at"] or 0)
    return None


# What you've opened, kept in the app's settings: the jobs, each with when it had finished, so one that's picked up again and
# finishes again is new again. Whatever finished before baton first kept this counts as opened.
def saved(was):
    if isinstance(was, dict) and isinstance(was.get("since"), (int, float)) and isinstance(was.get("jobs"), dict):
        return {"since": was["since"], "jobs": was["jobs"]}
    return {"since": time.time(), "jobs": {}}


def opened(seen, run_id, ended):
    return ended is not None and (ended <= seen["since"] or seen["jobs"].get(run_id) == ended)
