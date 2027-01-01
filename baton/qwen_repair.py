"""A single omitted exact edit. Only the supervisor imports the rest of Baton.

The isolated runner receives a policy, never a new grant or a new budget.
The trial event owns the allocation even if settings change during recovery.
"""
import json
import math
import re
import time
from dataclasses import asdict, dataclass
from typing import Optional

VERSION = 1
MINIMUM, MAXIMUM = 5, 20
FAILURE = "missing_exact_edit"
INSTRUCTION = ("Baton recorded no edit. The submitted replacement is still pending. "
               "Call edit_file once using the original path and literal old and new arguments. "
               "Use no other tools. After success reply RESULT: finished. If refused, stop.")


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True)
class Policy:
    enabled: bool
    deadline: float
    trial_end: float

    def __post_init__(self):
        if type(self.enabled) is not bool or not finite(self.deadline) or not finite(self.trial_end):
            raise ValueError("Invalid quick repair policy")

    def rules(self):
        return asdict(self)

    def until(self, start):
        return min(self.deadline, self.trial_end, start + MAXIMUM)


def allocation(event):
    """D4 uses every eligible case while enabled and historical controls while off."""
    saved = event.get("quick_repair") or {}
    if (saved.get("version") == VERSION and type(saved.get("enabled")) is bool
            and saved.get("eligible", True) is True):
        return "repair" if saved["enabled"] else "control"


def decide(run, cfg, key, plan, event, scope, request) -> Optional[Policy]:
    from . import config, local_queue, pilot, shortcuts, trial

    state = run.state
    settings = cfg.get("qwen_trial") or {}
    exact = state.get("exact_replacement")
    local = config.local_plan(cfg)
    if (not event or not isinstance(exact, dict) or type(exact.get("version")) is not int
            or key != "trial" or state["attempts"] or state.get("reviews") or state.get("sensitive") is not False
            or type(event.get("attempt")) is not int or event.get("stopped") or event.get("turn") is not None
            or not local_queue.budget(state) or not finite(request.deadline) or request.cancelled()
            or settings.get("sampled_review", False) is not False
            or type(settings.get("quick_repair", False)) is not bool
            or plan != config.plan(local, cfg) or event.get("model") != local
            or event.get("outcome") != "pending" or event.get("task_type") != "bulk"
            or event.get("reviewer", {}).get("status") != "pending" or event.get("judgment") is not None
            or "pilot" in event or "quick_repair" in event or not event.get("event_id")):
        return None
    try:
        shortcuts.decode(json.dumps(exact, ensure_ascii=False))
    except (TypeError, ValueError):
        return None
    if (not isinstance(scope, dict) or scope != trial.worker_scope(cfg, state)[0]
            or scope.get("task_type") != "bulk" or pilot.replacement_scope(run, cfg, event, scope.get("targets"))):
        return None
    # Convert the remaining trial window once into the queue clock's domain.
    start = request.clock()
    left = (config.trial_window(settings)[1] - trial.now()).total_seconds()
    if left <= 0 or request.deadline <= start:
        return None
    policy = Policy(settings.get("quick_repair", False), request.deadline, start + left)
    event["quick_repair"] = dict(version=VERSION, **policy.rules())
    return policy


CLAIM = re.compile(r"\b(?:done|finished|completed?|updated|replaced|changed|edited|made|applied|corrected|revised|modified|"
                   r"swapped|rewrote|now)\b", re.I)
DOUBT = re.compile(r"\?|n['’]t\b|\b(?:not|no|none|nothing|never|neither|nor|cannot|can|be|without|unable|fail\w*|refus\w*|declin\w*|"
                   r"error\w*|denied|blocked|skip\w*|pending|remain\w*|unchanged|untouched|already|partial\w*|partly|tried|attempt\w*|"
                   r"but|however|although|though|unless|except|instead|if|could|would|should|will|may|might|need\w*|must|unsure|"
                   r"unclear|uncertain|sorry|please|decision|permission|again)\b", re.I)
# Quoted wording and file names are about the document, not about what the worker did.
QUOTED = re.compile(r"""(?<!\w)(?:"[^"]*"|'[^']*'|`[^`]*`|“[^”]*”|‘[^’]*’)(?!\w)|\S*/\S+|\S+\.(?:md|markdown|rst|txt)\b""", re.I)


def closing(text):
    """The summary of an answer with exactly the closing lines the exact-edit prompt asks for ("" without one), or None."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines.pop(0) != "RESULT: finished":
        return None
    summary = lines.pop(0).removeprefix("SUMMARY:").strip() if lines and lines[0].startswith("SUMMARY:") else ""
    return summary if lines in ([], ["CHECKS: none"]) else None


def finished(text):
    """Whether it plainly claims the edit was made. A summary is free prose, so it could contradict the result or refuse the
    task: any sign of that means no correction."""
    summary = closing(text)
    if not summary:
        return summary == ""
    said = QUOTED.sub(" ", summary)
    return bool(CLAIM.search(said)) and not DOUBT.search(said)


class Exchange:
    """Lives for one invocation of the native worker, in its monotonic clock domain."""
    def __init__(self, policy, pending, stopped, *, clock=None, arm=None):
        self.policy, self.pending, self.stopped = policy, pending, stopped
        self.clock, self.arm = clock or time.monotonic, arm
        self.clean, self.refused = True, False
        self.hard_end = policy.deadline
        self.started = self.deadline = None
        self.edited = False

    def guard(self):
        if self.stopped():
            raise InterruptedError("Local work stopped")
        if self.clock() >= (self.deadline if self.started is not None else self.hard_end):
            raise TimeoutError

    def consider(self, answer, fits, send):
        if self.started is not None or not self.clean or not finished(answer) or self.stopped() or not self.pending():
            return False
        start = self.clock()
        until = min(self.hard_end, self.policy.until(start))
        if self.stopped() or until <= start:
            return False
        eligible = fits and until - start >= MINIMUM
        send(dict(type="ollama.repair", stage="initial", failure=FAILURE, eligible=eligible,
                  allocation=("repair" if self.policy.enabled else "control") if eligible else None))
        if not eligible or not self.policy.enabled:
            return False
        self.started, self.deadline = start, until
        self.guard()
        if self.arm:
            self.arm(until)
        send(dict(type="ollama.repair", stage="started", started=start, deadline=until))
        return True


def receive(event, message, request):
    """Store only known fields from the runner, in order, without any edit data."""
    saved = event.get("quick_repair")
    if not saved or "outcome" in saved:
        raise ValueError("Unexpected repair event")
    stage = message.get("stage")
    if stage == "initial" and "initial_failure" not in saved:
        eligible = message.get("eligible")
        arm = allocation(event) if eligible else None
        if (type(eligible) is bool and message.get("failure") == FAILURE and message.get("allocation") == arm):
            saved.update(initial_failure=FAILURE, eligible=eligible, allocation=arm)
            return
    if stage == "started" and saved.get("allocation") == "repair" and "started" not in saved:
        start = message.get("started")
        end = message.get("deadline")
        if finite(start) and finite(end):
            if start + MINIMUM <= end <= min(request.deadline, saved["trial_end"], start + MAXIMUM):
                saved.update(started=start, correction_deadline=end)
                request.correction_deadline = end
                return
    raise ValueError("Invalid repair transition")


def finish(run, att):
    """Only the parent can say whether the acknowledged edit passed verification."""
    saved = (att.get("trial") or {}).get("quick_repair")
    if not saved or "initial_failure" not in saved or "outcome" in saved:
        return
    if saved.get("allocation") == "control":
        outcome = "control"
    elif not saved.get("eligible"):
        outcome = "ineligible"
    elif (not att.get("exit_confirmed") or att.get("outcome") in (None, "interrupted")
          or att["outcome"] != "done" and (run.dir / "stop").exists()):
        outcome = "interrupted"  # the runner can see a stop, and end with an error, before the supervisor does
    elif att.get("stopped") == "timed_out":
        outcome = "timed_out"
    elif ("started" in saved and att["outcome"] == "done" and not att.get("scope_refused")
          and (att.get("verification") or {}).get("outcome") == "passed"):
        outcome = "verified"
    else:
        outcome = "failed"
    saved["outcome"] = outcome
    run.log_event(att["n"], json.dumps(dict(type="ollama.repair", stage="result", outcome=outcome)))
