"""What each local attempt ran, how fast it was, how it ended and who took over.

Only names, numbers and reasons Baton wrote itself go in: never a prompt, an answer, a file or a server's own words.
"""
from . import config, local_queue

LONGEST = 300
RUNNER_HEADS = ("Qwen couldn't go on", "Qwen error")


def _fallback_fields():
    return dict(fell_back=False, fallback_to=None, fallback_reason=None)


def _thinking(plan, cfg):
    return config.local_settings(cfg, plan["model"])["thinking"]


def start(plan, cfg):
    """The local_run record of an attempt that is about to begin."""
    return dict(model=plan["model"], thinking=_thinking(plan, cfg), seconds=None, tokens_per_second=None,
                result=None, **_fallback_fields())


def finish(att):
    """Bring the record up to date with its attempt, whose outcome can still change after the worker ends."""
    if not (record := att.get("local_run")):
        return
    timing = att.get("timing") or {}
    began, ended = timing.get("started"), timing.get("ended")
    record.update(seconds=None if began is None or ended is None else round(max(0, ended - began), 1),
                  tokens_per_second=(att.get("generation") or {}).get("tokens_per_second"), result=att.get("outcome"))


def room(att, event):
    """What the runner last said of its rounds and context, on a job's attempt. A chat keeps no such record."""
    if (record := att.get("local_run")) is not None:
        record.update(rounds=event["rounds"], peak_context=event["peak"], shortened=event["shortened"])


def room_words(record):
    """'12 rounds · peak context 21,400 tokens · reading shortened once', or "" for an attempt without these numbers."""
    if "rounds" not in record:
        return ""
    rounds, times = record["rounds"], record["shortened"]
    return " · ".join((f"{rounds} round{'' if rounds == 1 else 's'}", f"peak context {record['peak_context']:,} tokens",
                       "reading " + {0: "never shortened", 1: "shortened once"}.get(times, f"shortened {times} times")))


def queued(plan, cfg):
    """What a local queue record says from the start, so one that never starts still has it, even after a restart."""
    return dict(model=plan["model"], thinking=_thinking(plan, cfg), **_fallback_fields())


def _line(text):
    return " ".join(str(text).split())[:LONGEST]


def _known(why, diagnostic):
    """A reason without the words a model, a grader or a server may have ended it with."""
    head = why.partition(": ")[0]
    if head.startswith("Qwen couldn't see the pictures"):
        return "Qwen couldn't see the pictures"
    if head in RUNNER_HEADS and diagnostic:
        return f"{head}: {diagnostic}"
    return head


def _reason(att, event, chat):
    if local_queue.LIMIT in (att.get("error"), att.get("detail")):
        return local_queue.LIMIT
    if why := att.get("rejected"):
        return why  # one of Baton's own fixed sentences
    if why := att.get("handoff") or (event or {}).get("handoff_reason"):
        return _known(why, att.get("diagnostic"))
    if chat:
        return att.get("error") or "the local model could not answer"  # the runner's diagnostic
    if att.get("outcome") == "needs_decision":
        return "Qwen stopped for a decision"
    if att.get("outcome") == "missing":
        return "the local model stopped because a requirement was missing"
    return "the local work was interrupted"


def took_over(record, plan, *, chat=False):
    """A hosted model has just started, as the last attempt of this job or chat turn."""
    attempts = record["attempts"]
    at = len(attempts) - 1
    info = local_queue.local(record)
    after = info.get("after")
    # Hosted attempts that failed to launch stay saved, so look past them for the local one.
    if (info.get("fell_back") is False and info.get("ended") is not None and "started" not in info
            and after is not None and after <= at
            and all(a.get("tool") != "ollama" and not a.get("launched") for a in attempts[after:at])):
        target = info
        why = {"queue_expired": local_queue.LIMIT, "trial_expired": "the trial ended while waiting"}.get(
            info.get("reason"), "the local model did not start")
    else:
        previous = next((a for a in reversed(attempts[:at]) if a.get("tool") == "ollama" or a.get("launched")), {})
        if (previous.get("local_run") or {}).get("fell_back") is not False:
            return
        finish(previous)
        target = previous["local_run"]
        why = _reason(previous, previous.get("trial") or record.get("qwen_trial"), chat)
    target.update(fell_back=True, fallback_to=f"{plan['model']} {plan['effort']}", fallback_reason=_line(why))


def figures(record):
    """'NAME · 42 s · 61.3 tokens/s · done', from a local_run record."""
    seconds, speed = record.get("seconds"), record.get("tokens_per_second")
    return " · ".join((record["model"], "time unknown" if seconds is None else f"{seconds:.0f} s",
                       "speed unknown" if speed is None else f"{speed:g} tokens/s",
                       (record.get("result") or "unfinished").replace("_", " ")))


def thinking_words(record):
    if not record:
        return "thinking not recorded"
    level = record.get("thinking")
    if level is None:
        return "model's default thinking"
    return f"thinking {({True: 'on', False: 'off'}[level]) if type(level) is bool else level}"


def fallback_words(record):
    return f"fell back to {record['fallback_to']}: {record['fallback_reason']}" if record.get("fell_back") else ""
