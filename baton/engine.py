"""Drive a run from attempt to attempt until it's done or needs you.

After each attempt:
  done            -> finished, unless baton saw its tests fail or it marked a task as failed: then not_finished,
                     without another try, because the worker thinks there's nothing left to do
  needs_decision  -> stop; `baton continue <id> "answer"` resumes the same session
  error           -> stop; ordinary errors never switch models
  limit           -> switch to the backup with the handoff (or stop, if the backup is 'stop'); when both
                     are out, to the route's 'third' if it has one; with nothing left, save everything
                     and show reset times
  not_finished    -> the worker says it gave up: move up once, to the route's 'escalate' plan or else the
                     next stronger route's first choice; stop if it was already moved up
  missing         -> a tool, browser, database or permission isn't there: stop and name it (the run is
                     not_finished). No retry and no stronger model, because neither would find it there either
  too_many_requests -> Grok only: wait a minute and carry on, up to three times, then switch like a limit,
                     but never recorded as one
  refused_command -> Grok only: tell it what was refused and carry on, once; the second time it stops, like missing
  cant_see        -> the worker couldn't look at the job's pictures: that model is left out of this run, and
                     the route's next choice that can see them takes over; stop if there is none
  checks_failed   -> retry in the same session; after failed_checks_before_escalate failures (2),
                     move up to the route's 'escalate' plan if it has one, otherwise stop.

Qwen (an Ollama worker) gets one attempt per job. Weak or unfinished work, and anything a review finds in it, goes to
the route's Codex choice, or its Claude choice only if Codex is off or out, and never straight to Opus: with nothing
else left the job pauses with its work saved.

A job that would be called done may first be reviewed (review.py). What that finds goes back to the same worker once,
in the same session: the fix turn. In it there is no retry, no stronger model and no handover. Failed tests end the job
as checks_failed or not_finished. A limit or an error ends it as done, with the findings open, unless files were
edited: then it stops, and `baton continue` carries the turn on.
"""
import contextlib
import os
import re
import time

from . import blocked, changes, config, footprint, jobs, local_log, local_queue,measurements, pilot, preferences, prompts, qwen_lessons, qwen_log, qwen_repair, review, reviewed, runs, test_commands, testruns, tools, trial, workers
from .config import describe

QWEN_FINDINGS = "the independent review found problems in Qwen's work"
WAITS = 3  # how many times one run waits when Grok says it's asked too often
WAIT_SECONDS = float(os.environ.get("BATON_GROK_WAIT") or 60)  # tests set it shorter


def start(cfg, project, choice, plan_text="", balanced=None, loaded=(), plan_only=False, plan_from=None, keep_going=False, repairs=None):
    """loaded is the task's pictures, from pictures.load. plan_only is a job that writes a plan and changes nothing.
    plan_from is the run whose plan this is one part of: its id, or "a file". keep_going is a job of a chat that keeps going:
    it decides what is small itself. repairs is the failed run this one has another try at."""
    timing = choice.get("timing") or measurements.submission()
    want = {"pictures": [name for name, _ in loaded], "plan_only": plan_only,
            "exact_replacement": choice.get("exact_replacement"), "sensitive": choice.get("sensitive")}
    blocked = None
    skipped_reasons = []
    try:
        key = startable(cfg, choice["route"], want, skipped_reasons)
    except tools.ProviderOff as e:
        # Save the routed task, plan and pictures with a Retry button, without a fake attempt.
        key, blocked = "first", str(e)
    # Record only choices that couldn't run. Balancing may deliberately pick a usable backup below.
    route = cfg["routes"][choice["route"]]
    slots = ("first", "backup", "third")
    skipped = [config.plan(route[slot], cfg) for slot in slots[:slots.index(key)]]
    if not blocked and balanced and balanced["start"] == "backup" and key == "first":
        why = unfit(config.plan(route["backup"], cfg), want, cfg)
        if why:
            print(f"baton: staying on the first choice after all: {why}.")
            balanced = dict(balanced, start="first", shifted=False, line=f"{balanced['line']}. Stayed on the first choice after all: {why}")
            balanced.pop("gap_tool", None)
        else:
            key = "backup"  # balancing: decided once, here, and never again while the run lasts
    preference = None
    if not blocked:
        # After every check above: a preference only picks between what's already permitted.
        key, preference = preferences.for_job(cfg, project, choice, want, key, plan_text, bool(plan_from))
        if preference:
            print(f"baton: {preference['note']}.")
    timing["selected"] = measurements.now()
    run = runs.Run.create(project, choice["task"], choice["route"], choice["reason"], plan_text, timing=timing)
    run.state["routing_policy"] = choice.get("routing_policy") or {"version": 1, "mode": "auto"}
    run.state["current"] = key
    if preference:
        run.state["preference"] = preference
    if not blocked and trial.active(cfg) and config.plan(route[key], cfg)["tool"] != "ollama":
        run.state["trial_hosted_start"] = key
    run.state["touches"] = choice.get("touches", [])  # None means an unusable declaration, never infer from text
    if want["exact_replacement"]:
        run.state["exact_replacement"] = want["exact_replacement"]
    run.state["areas"] = choice.get("areas", [])  # kept with the run, so a backup gets the same map
    run.state["savings"] = dict(cfg["savings"])  # which were on when it started
    if "sensitive" in choice:
        run.state["sensitive"] = choice["sensitive"]  # which is reviewed, whatever its route
        # The sorter's own answer, for the trial: `sensitive` is also true for a task that only names a word like "sync".
        # None when the route was named and no sorter was asked.
        run.state["sorter_sensitive"] = choice.get("sorter_sensitive")
    if choice.get("unsure"):
        run.state["unsure"] = choice["unsure"]  # what the sorter hesitated between, and what kept it on the stronger one
    if plan_only:
        run.state["plan_only"] = True
    if plan_from:
        run.state["part_of_plan"] = plan_from
    if keep_going:
        run.state["keep_going"] = True
    if repairs:  # kept with the run, so a backup is told the same
        run.state["repairs"], run.state["repair"] = repairs.id, prompts.repair(repairs)
        run.state["repair_failed_checks"] = [{"command": t["command"][:500], "failed": True, "output_tail": t.get("output_tail", "")[-900:]}
                                             for t in prompts.recent_failures(repairs.tests())]
    if choice.get("notes"):
        run.state["refusal_check"] = choice["notes"]  # why a refuse match was let through, for `baton show`
    if balanced:
        run.state["balance"] = {k: v for k, v in balanced.items() if k != "hold"}
    if skipped:
        run.state["initial_skips"] = skipped
    if loaded:
        run.add_pictures(loaded)
        for plan in skipped:
            left_out(run, blind(plan, run.state))
    if blocked:
        return paused(run, blocked)
    with run.claim() as claimed:
        if not claimed:
            return 1
        return drive(run, cfg, prompts.worker(run, config.plan(route[key], cfg), cfg), resume=False,
                     dispatch_reason=". ".join(skipped_reasons))


def blind(plan, s):
    """Why this plan can't take a run with these pictures, or None. s is the run's state: a model that turned out
    not to see them is noted there, for this run only."""
    if plan and s.get("exact_replacement"):
        if plan["tool"] == "grok":
            return "Grok has no scoped read-only Baton runner for exact replacements"
        if plan["tool"] == "ollama" and s.get("sensitive"):
            return "this exact replacement needs a hosted worker"
    if plan and s.get("plan_only") and plan["tool"] == "grok":
        return "Grok can't do a job that only plans"  # nothing here can promise that it wouldn't change a file
    if not plan or not s.get("pictures"):
        return None
    if f"{plan['tool']} {plan['model']}" in s.get("blind", []):
        return f"{plan['model']} couldn't see this job's pictures"
    return None if tools.sees(plan) else f"{plan['model']} can't see pictures"


def unfit(plan, s, cfg=None):
    """None if this plan can take the run, else why not."""
    if cfg is not None and plan["tool"] == "ollama" and trial.active(cfg):
        return "the trial uses a bounded local attempt and a hosted route choice"
    return tools.missing(plan["tool"]) or restricted(plan, s)


def restricted(plan, s):
    """Constraints that also apply to a handoff the user asks for."""
    attempts = s.get("attempts") or []
    if attempts and attempts[-1].get("tool") == "ollama" and trial.opus(plan):
        return "Opus never takes over straight from Qwen"
    if plan["tool"] == "ollama" and (local_queue.local(s).get("bypass") or any(a.get("tool") == "ollama" for a in attempts)):
        return "Qwen has had its one attempt at this job"
    fixing = review.fixing(s)
    if fixing and fixing["tool"] == plan["tool"]:
        return "the independent reviewer can't take over its own fixes"
    return blind(plan, s)


def took_over(s):
    """Whether someone else has worked on the job since Qwen did."""
    attempts = s.get("attempts") or []
    return bool(attempts) and attempts[-1].get("tool") != "ollama" and any(a.get("tool") == "ollama" for a in attempts)


def qwen_successor(cfg, s, rejected=None):
    """The route's slot that takes over from Qwen now, or None."""
    def problem(plan):
        tool = plan["tool"]
        if tool in s["out"]:
            why = "its usage limit was reached"
        elif tool in s.get("too_busy", []):
            why = "the provider was still busy after waiting"
        elif review.plan_out(None, tool, cfg):
            why = "its usage limit was reached"
        else:
            why = unfit(plan, s, cfg)
        if why and rejected is not None and plan["tool"] == "codex":
            rejected.append(why)
        return why

    return trial.takeover_slot(cfg, cfg["routes"][s["route"]], problem)


def handover_reason(att):
    """Why the job has to move on from this attempt of Qwen's, or None."""
    if att.get("tool") != "ollama":
        return None
    if att.get("handoff"):
        return att["handoff"]
    if event := att.get("trial"):
        return event["handoff_reason"] or "the local work was interrupted"
    # Continuing after a stop, crash, missing requirement or question still counts as the same job.
    if att.get("outcome") == "needs_decision":
        return "Qwen stopped for a decision"
    return att.get("detail") or "the local work was interrupted"


def weak(run, cfg, att):
    """Questions and missing requirements still wait for the person. Other failures need a takeover."""
    outcome, detail = att["outcome"], short(att.get("detail") or "", 300)
    if outcome == "not_finished":
        return f"Qwen didn't finish: {detail}"
    if outcome == "checks_failed":
        return f"Qwen's result failed the checks: {detail}"
    if outcome == "cant_see":
        return f"Qwen couldn't see the pictures ({detail}), so don't rely on anything it said about them"
    if outcome == "error":
        return f"Qwen couldn't go on: {detail}"
    return (unfinished(run, cfg) or None) if outcome == "done" else None


def qwen_changes(run):
    """The job's changes so far, for the prompt of the one taking over. They're not put in state.json."""
    try:
        got = review.job_changes(run)
    except Exception:  # the files are still there to read
        return ""
    finally:
        footprint.resumed(run)
    return got["diff"] if got else ""


def note_of(run):
    try:
        return run.note_path.read_text().strip()
    except (OSError, ValueError):
        return ""


def left_out(run, why):
    """Say in the report that a model was skipped because of the pictures."""
    said = why and f"{why}, so it was skipped for this job"
    if said and said not in run.state["warnings"]:
        run.state["warnings"].append(said)


def already_shown(s, session):
    """The pictures a session has, from its saved attempts, so it's right after a stop or a crash too. One that ended
    before the worker did anything doesn't count, and for Grok only a picture it opened does."""
    out = []
    for a in s["attempts"]:
        if a.get("session") == session:
            began = a["actions"] or a["messages"] or any(a["tokens"].values())
            out += a.get("pictures_seen", []) if a["tool"] == "grok" else a.get("pictures", []) if began else []
    return out


def alternative(cfg, s, key):
    """An eligible handoff on this route, respecting limits, pictures and planning."""
    route = cfg["routes"][s["route"]]
    if route["backup"] == "stop":
        return None
    for other in ("first", "backup", "third"):
        plan = config.plan(route.get(other), cfg)
        if plan and other != key and plan["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(plan, s, cfg):
            return other
    return None


def paused(run, why):
    run.state["provider_blocked"] = True
    # An answer saved during the pause isn't in the old session. Retry it from the handoff.
    attempts = run.state["attempts"]
    if attempts and attempts[-1].get("outcome") == "needs_decision" and run.state.get("answers"):
        run.state["sessions"].pop(run.state["current"], None)
    return finish(run, "error", f"{why.rstrip('.')}. Work saved. Check the usage switches and retry.")


def startable(cfg, name, s=None, skipped=None):
    """Which of the route's choices can run here: 'first', else 'backup', else 'third', if its tool is
    installed. Raises ToolMissing, before any run exists, when none can. s holds the task's pictures, if any."""
    route, s = cfg["routes"][name], s or {}
    if trial.active(cfg):
        return hosted_slot(cfg, name, s, skipped)
    first, backup, third = (config.plan(route.get(key), cfg) for key in ("first", "backup", "third"))
    why = unfit(first, s)
    if not why:
        return "first"
    off = any(p and tools.disabled(p["tool"]) for p in (first, backup, third))
    if off or any(blind(p, s) for p in (first, backup, third)):
        reasons = [why]
        for key, p in (("backup", backup), ("third", third)):
            if not p:
                continue
            problem = unfit(p, s)
            if not problem:
                if skipped is not None:
                    skipped.extend(dict.fromkeys(reasons))
                print(f"baton: {why}, so using {describe(p)} instead.")
                return key
            reasons.append(problem)
        reasons = "; ".join(dict.fromkeys(reasons))
        if off:
            stop = "" if backup else "; its backup is 'stop'"
            raise tools.ProviderOff(f"No model on the {name} route can take this job: {reasons}{stop}")
        raise tools.ToolMissing(f"no model on the {name} route can take this job{'' if s.get('plan_only') else ' with its pictures'}: {reasons}. {'Change' if s.get('plan_only') else 'Send it without them, or change'} the route.")
    if backup and not tools.missing(backup["tool"]):
        if skipped is not None:
            skipped.append(f"{first['tool'].title()} is unavailable")
        print(f"baton: {first['tool']} isn't available, so using {describe(backup)} instead" + ("." if third else " (no backup for this run)."))
        return "backup"
    if third and not tools.missing(third["tool"]):
        if skipped is not None:
            skipped.append(f"{first['tool'].title()} and {backup['tool'].title()} are unavailable")
        print(f"baton: {first['tool']} and {backup['tool']} aren't available, so using {describe(third)} instead.")
        return "third"
    other = f"its backup {describe(backup)} can't run either" if backup else "its backup is 'stop'"
    other = f"neither its backup {describe(backup)} nor its third choice {describe(third)} can run either" if third else other
    raise tools.ToolMissing(f"can't run the {name} route: {describe(first)} needs {first['tool']} ({why}), and {other}.")


def hosted_slot(cfg, name, state, skipped=None):
    """Use a configured starting slot, including when a trial replaces a legacy Ollama slot."""
    reasons = []
    for key in config.hosted_slots(cfg, cfg["routes"][name]):
        plan = plan_for(cfg, name, key)
        problem = unfit(plan, state)
        if plan["tool"] in state.get("out", []) + state.get("too_busy", []):
            problem = problem or "this plan is out of usage or busy"
        if not problem:
            if skipped is not None:
                skipped.extend(reasons)
            return key
        reasons.append(f"{describe(plan)}: {problem}")
    raise tools.ProviderOff(f"No hosted worker on the {name} route can take this job now ({'; '.join(reasons)})")


def resume(cfg, run, answer=None, switch=False, loaded=(), stronger=False, on=None):
    with run.claim() as claimed:
        if not claimed:
            print(f"baton: run {run.id} has already been picked up or changed.")
            return 1
        return _resume(cfg, run, answer, switch, loaded, stronger, on)


def _resume(cfg, run, answer, switch, loaded, stronger, on):
    """Pick a stopped run back up: same session, the user's answer, or (switch) another of the route's choices,
    or (stronger) the route's own 'escalate' plan, or (on) the choice that is named, because its plan is back.
    loaded is the pictures that came with the answer, from pictures.load."""
    s = run.state
    if loaded:
        run.add_pictures(loaded)
    route = cfg["routes"][s["route"]]
    stopped = s["status"]
    if stronger and not stronger_plan(cfg, s):
        up = plan_for(cfg, s["route"], "escalate", s.get("balance"))
        why = up and tools.disabled(up["tool"])
        print(f"baton: the {s['route']} route has no stronger model that can take this run now." + (f" {why}." if why else ""))
        return 2
    (run.dir / "stop").unlink(missing_ok=True)
    if s["attempts"]:
        last = s["attempts"][-1]
        found = jobs.stop_worker(last)
        if last.get("local_session") and not jobs.local_gone(last):
            return finish(run, "interrupted", "Cannot confirm that the old local worker stopped. Work saved.",
                          handoff_blocked=True)
        if found:
            measurements.end(last)
            print("baton: its last worker was still running without baton, so it was stopped first.")
            footprint.cut_off(run, last)
            footprint.end(run)
        if last.get("local_session"):
            last["exit_confirmed"] = True
            qwen_repair.finish(run, last)
            if last.get("qwen_log_version") and last.get("outcome") is None and not last.get("trial"):
                last["outcome"] = "interrupted"
            if last.get("under_way"):
                last["uncertain_edits"] = list(last["under_way"])
                footprint.cut_off(run, last)
            # Onward never retries a safety pause. An explicit continuation
            # acknowledges just the versions shown at that pause, once.
            run.reviewed_files = last.pop("pending_files", {}) if s.get("handoff_blocked") else {}
            local_queue.interrupted(s)
    if jobs.stop_reviewer(s):
        print("baton: its reviewer was still running without baton, so it was stopped first.")
    trial.interrupt_shadow(run)
    asked = answer or switch or stronger or on  # for more than the grade that finished work still lacks
    if not needs_grade(s) or asked and s["attempts"][-1]["outcome"] == "done":
        trial.interrupt_worker(run)
    if bypassed(s):
        # A paused provider may have reset. Check the current limits again
        # while keeping the expired local ticket spent.
        s["out"] = []
        s.pop("too_busy", None)
        return drive(run, cfg, "", resume=False, allow_trial=False)
    if not s["attempts"] and s.get("provider_blocked") and not (switch or stronger or on):
        # No worker started. Recheck all slots, including picture support, from scratch.
        skipped = []
        try:
            s["current"] = startable(cfg, s["route"], s, skipped)
        except tools.ProviderOff as e:
            return paused(run, str(e))
        s["current"], preference = preferences.for_job(cfg, s["project"], s, s, s["current"], s.get("plan_text", ""),
                                                       bool(s.get("part_of_plan")))
        if preference:
            s["preference"] = preference
        return drive(run, cfg, prompts.worker(run, current_plan(cfg, s), cfg), resume=False,
                     dispatch_reason=". ".join(skipped))
    fixing = review.fixing(s)  # whoever carries the run on is told again what there is to fix
    again = "\n\n" + prompts.review_fix(fixing["findings"]) if fixing else ""
    were_out = s["out"]
    s["out"] = []  # plans may have reset since it stopped; a new limit will show up again if not
    s["failed_checks"].pop(s["current"], None)
    for spent in ("waits", "refused", "too_busy"):
        s.pop(spent, None)
    lacked = s.pop("missing", None)
    on = on if on in route and on != s["current"] and config.plan(route[on], cfg) and not unfit(config.plan(route[on], cfg), s, cfg) else None
    if answer:
        s.setdefault("answers", []).append({"asked": last_message(s) or s.get("decision") or "", "answer": answer, "at": time.time()})
    if stopped == "needs_decision" and not (answer or switch or stronger or on):
        print(f"baton: run {run.id} is waiting for your decision:\n{last_message(s) or s['decision']}")
        print(f'Answer with: baton continue {run.id} "your answer"')
        return 10
    if s["attempts"] and s["attempts"][-1]["tool"] == "ollama":
        # Use the same selection as an automatic takeover, even if the route changed while paused.
        if switch:
            s["out"] = were_out
        return drive(run, cfg, "", resume=False, allow_trial=False)
    if switch or stronger or on:
        other = "escalate" if stronger else on or switch_to(cfg, route, s["current"], were_out, s)
        if other is None:
            print(f"baton: the {s['route']} route has no other hosted choice that can take this run now.")
            return 2
        before = current_plan(cfg, s) if s["current"] in ("escalate", *route) else s["attempts"][-1]
        target = plan_for(cfg, s["route"], other, s.get("balance"))
        if target is None:
            print(f"baton: the {s['route']} route never switches models (its backup is 'stop').")
            return 2
        why = tools.disabled(target["tool"])
        if why:
            print(f"baton: {why}. Run {run.id} is saved. Switch it on to hand over.")
            return 2
        why = restricted(target, s)
        if why:
            print(f"baton: {why}, so run {run.id} can't be handed to it.")
            return 2
        named = {"first": ", the route's first choice", "backup": ", the route's backup", "third": ", the route's third choice", "escalate": ", the route's stronger model"}
        print(f"baton: handing run {run.id} from {describe(before)} to {describe(target)}{named[other] if 'third' in route or stronger else ''}.")
        s["current"] = other
        why = "every plan it could use ran out, and this one is back" if on else f"it stopped before finishing ({stopped}) and the user asked baton to switch"
        selected = "This provider had usage available again" if on else "You requested a handover"
        return drive(run, cfg, prompts.takeover(run, target, cfg, describe(before), why) + again,
                     resume=False, allow_trial=False, dispatch_reason=selected)
    now = current_plan(cfg, s)
    if now and f"{now['tool']} {now['model']}" in s.get("blind", []):  # its session never saw the pictures, so don't carry on in it
        to = alternative(cfg, s, s["current"])
        if to:
            s["current"] = to
        else:
            s["blind"] = []  # nobody else can take it: another try, from the start
        s["sessions"].pop(s["current"], None)
        target = current_plan(cfg, s)
        print(f"baton: continuing run {run.id} from the start with {describe(target)}, because {now['model']} couldn't see its pictures.")
        return drive(run, cfg, prompts.takeover(run, target, cfg, describe(now), "it couldn't see the pictures, so don't rely on anything it said about them") + again, resume=False)
    if answer:
        return drive(run, cfg, prompts.answer(answer) + again, resume=True)
    print(f"baton: continuing run {run.id} ({stopped}) with {describe(current_plan(cfg, s))}.")
    why = f"this was missing: {'; '.join(lacked)}. The person wants you to carry on, so first check whether it's there now" if lacked else f"it stopped: {stopped}"
    return drive(run, cfg, prompts.carry_on(why) + again, resume=True)


def stronger_plan(cfg, s):
    """The route's own 'escalate' plan, if this run isn't on it already and it can run now. Else None."""
    route = cfg["routes"].get(s["route"], {})
    if "escalate" not in route or s["current"] == "escalate":
        return None
    up = plan_for(cfg, s["route"], "escalate", s.get("balance"))
    if not up:
        return None
    last = s["attempts"][-1] if s["attempts"] else {}
    if last.get("tool") == "ollama":
        slot = qwen_successor(cfg, s)
        return up if slot and up == config.plan(route[slot], cfg) else None
    same = (up["model"], up["effort"]) == (last.get("model"), last.get("effort"))
    return None if same or up["tool"] in s["out"] or unfit(up, s, cfg) else up


def switch_to(cfg, route, current, were_out, s=None):
    """The choice `--switch` hands to: the next one after this, in the order first, backup, third, first.
    It skips a choice that can't run here or was out when the run stopped, unless they all are."""
    if s and s.get("attempts") and s["attempts"][-1].get("tool") == "ollama":  # away from Qwen: Codex first, as always
        return qwen_successor(cfg, dict(s, out=were_out))
    order = [key for key in ("first", "backup", "third") if key in route]
    if current == "escalate" and ((s or {}).get("balance") or {}).get("gap_tool"):
        current = s["balance"]["start"]
    active = trial.active(cfg)
    if len(order) == 2 and not active:  # two choices: always the other one
        return "first" if current == "backup" else "backup"
    at = order.index(current) if current in order else 0  # moved up: like the first choice, so the backup is next
    after = [key for key in order[at + 1:] + order[:at + 1] if key != current]
    retry = None
    for key in after:
        p = config.plan(route[key], cfg)
        if not p or unfit(p, s or {}, cfg):
            continue
        if p["tool"] not in were_out:
            return key
        retry = retry or key
    return retry or (None if active else after[0])


def current_plan(cfg, s):
    return plan_for(cfg, s["route"], s["current"], s.get("balance"))


def plan_for(cfg, name, key, balanced=None):
    """The plan behind 'first', 'backup' or 'escalate'. A route with no 'escalate' of its own borrows the
    first choice of a stronger route (the default route if it's stronger, else the next one up in cost).
    None when there is nothing to move up to, or when the route never switches models."""
    route = cfg["routes"][name]
    if key == "third" and key not in route:
        raise config.ConfigError(f"this run was on the {name} route's third choice, which the config no longer has. "
                                 "Put 'third' back, or hand the run on with `baton continue --switch`.")
    if key != "escalate":
        return config.plan(route[key], cfg)
    # A gap decision belongs to the run, including retries and continuations. If the configured
    # upgrade is on the fuller plan, look for the chosen tool on a stronger route instead.
    preferred = (balanced or {}).get("gap_tool")
    own = config.plan(route[balanced["start"] if preferred else "first"], cfg)
    if "escalate" in route:
        up = config.plan(route["escalate"], cfg)
        if not preferred or (up["tool"] == preferred and up != own):
            return up
    if config.plan(route["backup"], cfg) is None:
        return None
    stronger = sorted((r for r in cfg["routes"].values() if r["cost"] > route["cost"]),
                      key=lambda r: (r is not cfg["routes"][cfg["default_route"]], r["cost"]))
    for r in stronger:
        for choice in (("first", "backup") if preferred else ("first",)):
            up = config.plan(r[choice], cfg)
            if up and up != own and (not preferred or up["tool"] == preferred):
                return up
    return None


def next_choice(cfg, s, key, limit):
    """Where a run goes when the plan at `key` can't go on: ('backup', None), or (None, (status, message))
    to stop. The third choice comes only when the first and the backup are both out or can't run.
    limit is False when Grok was only asked too often, which isn't a used-up plan."""
    route = cfg["routes"][s["route"]]
    first, backup, third = (config.plan(route.get(k), cfg) for k in ("first", "backup", "third"))
    plan = plan_for(cfg, s["route"], key, s.get("balance"))
    if took_over(s):  # Codex running out mid-takeover still leaves the Claude choice, even if Codex was the backup
        to = qwen_successor(cfg, s)
        if to and to != key:
            return to, None
        said = "hit its usage limit" if limit else "says too many requests"
        return None, ("limit_stopped" if limit else "error",
                      f"{describe(plan)} {said} after taking over from Qwen, and no other Codex or Claude choice can carry it "
                      f"on (Opus never does). Work saved. {reset_times(s) + ' ' if limit else ''}`baton continue` tries again.")
    if key == "escalate" and (s.get("balance") or {}).get("gap_tool"):
        key = s["balance"]["start"]  # an upgrade on the backup's plan can hand back to first, too
    closed = set(s["out"]) | set(s.get("too_busy", []))
    hit = f"{describe(plan)} hit its usage limit" if limit else \
        (f"{describe(plan)} still says too many requests after {WAITS} waits. That isn't your plan running out, and it usually passes. "
         "There was nothing else to hand the task to")

    def gone(p):
        return p["tool"] in closed or bool(unfit(p, s, cfg))

    passed = (s.get("preference") or {}).get("passed_over")  # Fastest started elsewhere: this choice wasn't tried
    if passed and passed != key and passed not in [a["plan"] for a in s["attempts"]] and not gone(config.plan(route[passed], cfg)):
        return passed, None

    def stop(status, message):
        if third and key != "third" and gone(first) and gone(backup) and not gone(third):
            return "third", None
        return None, (status if limit else "error", message)

    if third and key in ("backup", "third"):  # an earlier choice may still have room
        left = [k for k, p in (("first", first), ("backup", backup)) if k != key and not gone(p)]
        if left:
            return left[0], None
    if third:
        states = [state_of(k, p, s) for k, p in (("first", first), ("backup", backup), ("third", third))]
        everything = f"No choice is left: {'; '.join(states)}. "
    else:
        everything = "Both plans are out. "
    if key == "third":
        return stop("out_of_plans", all_out(s, hit, limit, everything, True))
    first_missing = unfit(first, s, cfg)
    if key == "backup" and first_missing:  # started on the backup because the first choice can't run here
        return stop("limit_stopped", f"{hit}, and the first choice can't run here ({first_missing}). "
                                     f"{reset_times(s)} `baton continue` resumes it.")
    if key == "backup" and (s.get("balance") or {}).get("shifted") and first["tool"] not in closed:
        return "first", None  # balancing skipped the first choice, which may still have room
    if key == "backup" or (backup and backup["tool"] in closed):
        return stop("out_of_plans", all_out(s, hit, limit, everything, bool(third)))
    if backup is None:
        return stop("limit_stopped", f"{hit}. This route doesn't switch models mid-task, "
                                     f"so it stopped. {reset_times(s)} `baton continue` resumes it.")
    if key == "first" and blind(backup, s):
        return stop("limit_stopped", f"{hit}, and the backup can't take over: {blind(backup, s)}. {reset_times(s)} `baton continue` resumes it.")
    if key == "first" and unfit(backup, s, cfg):
        return stop("limit_stopped", f"{hit}, and the backup can't run: {backup['tool']} isn't "
                                     f"available ({unfit(backup, s, cfg)}). {reset_times(s)} `baton continue` resumes it.")
    return "backup", None


def state_of(key, p, s):
    why = ("is out of usage" if p["tool"] in s["out"] else "kept saying too many requests" if p["tool"] in s.get("too_busy", [])
           else "is switched off" if tools.disabled(p["tool"])
           else "can't run here" if tools.missing(p["tool"])
           else "can't do a job that only plans" if blind(p, s) and s.get("plan_only") and p["tool"] == "grok"
           else "can't see this job's pictures" if blind(p, s)
           else "was already tried" if key in [a["plan"] for a in s["attempts"]]
           else "wasn't used, because the first choice still has room")
    return f"{describe(p)} {why}"


def all_out(s, hit, limit, everything, three):
    """Why nothing is left, without ever calling Grok's plan used up when it was only asked too often."""
    if not limit:
        return f"{hit}. {reset_times(s) + ' ' if s['limits'] else ''}`baton continue` tries again."
    if s.get("too_busy") and not three:
        return f"{hit}, and Grok kept saying too many requests (which isn't its plan running out). {reset_times(s)}"
    return everything + reset_times(s)


def drive(run, cfg, prompt, resume, *, allow_trial=True, dispatch_reason=""):
    """One Grok worker runs at a time, so a run keeps Grok's turn while it's on Grok, waits included."""
    s = run.state
    run.live = changes.Live(run)
    reservation = contextlib.ExitStack()
    try:
        incoming = getattr(run, "resumption", None) or {}
        measurements.resume(s, incoming.get("submitted", measurements.now()))
        if incoming.get("waits"):
            s["timing"].setdefault("waits", []).extend(incoming["waits"])
        s["status"], s["pid"], s["pid_started"] = "running", os.getpid(), runs.started_at(os.getpid())
        s.pop("handoff_blocked", None)
        s.pop("dismissed", None)  # picked up again, so it can need you again
        run.save()  # so it can be stopped while the project is being noted, which can take a while
        if s["attempts"]:
            qwen_log.capture(s)
        reserved = None

        def reserve(local):
            # Upgrade on an actual local fallback. Keep that reservation through
            # grading and subsequent hosted dispatches, even after a restart.
            nonlocal reserved
            if reserved is not None and (reserved or not local):
                return
            reservation.enter_context(local_queue.writer(run, local))
            if reserved is None:
                if not s["attempts"]:
                    for other in runs.active_in(s["project"]):
                        if other.id != run.id:
                            print(f"baton: note: run {other.id} ({other.state['route']}) is also active in this project; carrying on.")
                    changes.begin(run)
                    exact = s.get("exact_replacement")
                    if local and exact and len(exact["files"]) == 1 and pilot.on(cfg):
                        run.pilot_start = footprint.surroundings(s["project"], next(iter(exact["files"])))
                    footprint.begin(run)
                footprint.resumed(run)
            reserved = local

        if s["attempts"]:
            reserve(any(a["tool"] == "ollama" for a in s["attempts"]))
        with runs.GrokTurn() as turn:
            run.turn = turn
            if needs_grade(s):
                last = s["attempts"][-1]
                if not last["outcome"]:
                    last.update(outcome="interrupted", detail="The local worker was interrupted")
                if trial_result(run, cfg, last) == "done":
                    return accepted(run, last)
            return drive_on(run, cfg, prompt, resume, turn, reserve, allow_trial=allow_trial, dispatch_reason=dispatch_reason)
    except KeyboardInterrupt:  # Ctrl-C or `baton stop`, wherever it was: save it so it can be picked up
        local_queue.interrupted(s, jobs.stopped(run)[0])
        last = (s["attempts"] or [{}])[-1]
        qwen_repair.finish(run, last)
        if last.get("local_session") and not last.get("exit_confirmed") and not (run.dir / "stop").exists():
            return finish(run, "interrupted", "Work saved. Could not confirm that the local worker stopped.",
                          handoff_blocked=True)
        trial.interrupt_worker(run)
        return finish(run, *jobs.stopped(run))
    finally:
        reservation.close()
        trial.finish_shadow(run, cancel=True)  # also release the local call on an unexpected worker exception


def needs_grade(s):
    """Resume an interrupted failure, or a verified correction, before transfer. Never replay a launched judgment."""
    last = (s["attempts"] or [{}])[-1]
    event = last.get("trial")
    return (last.get("local_session") and last.get("exit_confirmed") and event
            and (last.get("outcome") != "done" or (event.get("quick_repair") or {}).get("outcome") == "verified")
            and event["reviewer"]["status"] == "pending"
            and not s.get("trial_review") and not any(
                r.get("trial_event_id") == event["event_id"] for r in s.get("reviews", [])))


def accepted(run, att):
    """Qwen's work passed its grade. It's done, unless its files changed since."""
    if problem := footprint.transfer_problem(run, att):
        pilot.withdraw(run, att)
        return finish(run, "interrupted", problem, handoff_blocked=True)
    return finish(run, "done", "")


def bypassed(s):
    info = local_queue.local(s)
    return info.get("bypass") and info.get("after", 0) == len(s["attempts"])


def announce(run):
    """One line in the job's log for the local attempt that has just ended."""
    at, atts = getattr(run, "local_pending", None), run.state["attempts"]
    if at is None or at >= len(atts) or not atts[at].get("local_run"):
        return
    run.local_pending = None
    local_log.finish(atts[at])
    run.save()
    print(f"baton: local model {local_log.figures(atts[at]['local_run'])}", flush=True)


def local_attempt(run, key, plan, prompt, session, cfg, *args, **kwargs):
    run.local_pending = len(run.state["attempts"])
    task_type = (kwargs.get("trial_event") or {}).get("task_type") or ""
    work = f"run|{run.state['route']}|{task_type}|{plan['model']} {plan['effort']}"
    with local_queue.supervise(run, work, local_log.queued(plan, cfg)) as request:
        if request is None:
            return None
        if kwargs.get("trial_event") and not trial.active(cfg):
            request.reason = "trial_expired"
            return None
        if kwargs.get("trial_event") and session is None and not kwargs.get("fixes"):
            event, scope = kwargs["trial_event"], kwargs.get("worker_scope")
            # Chosen only now, so a lesson disabled while this job waited for its turn isn't used.
            if lessons := qwen_lessons.for_worker(run, cfg, event, scope):
                prompt = prompts.worker(run, plan, cfg, targets=scope["targets"], lessons=[r["action"] for r in lessons])
                event["lessons"] = qwen_lessons.applied(lessons)
            repair = qwen_repair.decide(run, cfg, key, plan, event, scope, request)
            if repair:
                kwargs["repair"] = repair
            if run.state.get("exact_replacement") and (repair or lessons or pilot.on(cfg)):
                event["rules_version"] = pilot.rules_version(run.state, plan, prompt)
        att = workers.attempt(run, key, plan, prompt, session, cfg, *args, request=request, **kwargs)
        if att is None:
            return None
        if att.get("trial") and run.state.get("exact_replacement") and pilot.on(cfg):
            pilot.run_checks(run, cfg, att, request)
            # Decide before releasing the local slot. A failed postcondition must
            # block sampling even while the hosted judgment is still pending.
            pilot.decide(run, cfg, att, trial_problem(run, cfg, att))
            if att["outcome"] == "done" and request.remaining() == 0:
                request.reason = "runtime_expired"
                att.update(outcome="error", stopped="timed_out", detail=local_queue.LIMIT)
                att["trial"]["stopped"] = att["stopped"]
        request.reason = request.reason or att.get("stopped") or att["outcome"]
    qwen_log.capture(run.state)
    if not att.get("exit_confirmed") and att.get("launched"):
        att["handoff"] = "The local worker's exit could not be confirmed"
        raise KeyboardInterrupt
    if request.reason != "runtime_expired":
        trial.start_shadow(run, cfg, after_local=True)
    return att


def drive_on(run, cfg, prompt, resume, turn, reserve, *, allow_trial=True, dispatch_reason=""):
    route = cfg["routes"][run.state["route"]]
    s = run.state
    s.pop("provider_blocked", None)
    qwens = ("", "")  # Qwen's own changes and note, for a second one that takes over after the first changed them
    while True:
        if (run.dir / "stop").exists() or runs.gone(s):
            raise KeyboardInterrupt
        key = s["current"]
        fixing = review.fixing(s)  # the review whose findings this turn is for, if it is for that
        previous = s["attempts"][-1] if s["attempts"] else {}
        previous_trial = previous.get("trial")
        at = trial.now() if cfg.get("qwen_trial") else None
        active = trial.active(cfg, at)
        why = handover_reason(previous)
        if bypassed(s):
            to = qwen_successor(cfg, s)
            if not to:
                return paused(run, f"{local_queue.LIMIT}. No eligible Codex or Claude choice can take over now")
            s["current"] = key = to
            plan = current_plan(cfg, s)
            dispatch_reason = local_queue.LIMIT + " while waiting for Qwen"
            prompt = (prompts.takeover(run, plan, cfg, describe(previous), dispatch_reason) if previous
                      else prompts.worker(run, plan, cfg))
            resume = allow_trial = False
        elif why:  # Qwen had its one attempt: its work goes to a hosted model
            rejected = []
            to = qwen_successor(cfg, s, rejected)
            if not to:
                return paused(run, f"{why.rstrip('.')}. No Codex or Claude choice on the {s['route']} route can take over now "
                                   "(Opus never takes over straight from Qwen)")
            s["current"] = key = to
            plan, fixing = current_plan(cfg, s), None
            if plan["tool"] == "codex":
                source = "Qwen" if previous_trial else "local worker"
                dispatch_reason = f"Codex has priority for {source} takeovers"
            else:
                details = ", ".join(dict.fromkeys(rejected))
                dispatch_reason = "No eligible Codex choice could take over" + (f" ({details})" if details else "")
            s["failed_checks"].pop(key, None)
            for record in reviewed.all_of(s):
                record["handed"] = True
            if previous.get("qwen_log_version"):
                previous["handoff_requested"] = True
            if previous_trial:
                trial.outcome(previous_trial, "handoff" if previous_trial["outcome"] == "done" else previous_trial["outcome"],
                              handoff_to=describe(plan), handoff_reason=previous_trial["handoff_reason"] or why[:trial.TEXT_LIMIT])
            run.save()
            qwen_log.capture(s)
            print(f"baton: {why}; handing over to {describe(plan)}.", flush=True)
            qwens = qwen_changes(run), note_of(run)
            prompt = prompts.from_qwen(run, plan, cfg, describe(previous), why, qwens[0])
            if getattr(run, "reviewed_files", None):
                prompt += "\nSome files may include edits by the person. Read the current files and preserve those edits."
            resume = False
        else:
            plan = current_plan(cfg, s)
        if plan["tool"] == "ollama" and active:
            if key != "escalate" and previous and not previous_trial:
                _, exclusion = trial.worker_scope(cfg, s, extra=trial.fix_context(fixing))
            else:
                exclusion = None
            try:
                s["current"] = hosted_slot(cfg, s["route"], s)
            except tools.ProviderOff as e:
                return paused(run, str(e))
            target = current_plan(cfg, s)
            if exclusion:
                trial.exclusion(run, cfg, target, exclusion, at, fixes=bool(fixing))
            why = trial.EXCLUSION_REASONS[exclusion] if exclusion else "the trial requires a hosted route choice"
            if not exclusion:
                dispatch_reason = why
            prompt = prompts.takeover(run, target, cfg, describe(plan), why) if previous else prompts.worker(run, target, cfg)
            if fixing:
                prompt += "\n\n" + prompts.review_fix(fixing["findings"])
            resume = False
            continue
        off = tools.disabled(plan["tool"])
        if off:
            # A review fix must stay with its worker. Never give it to the reviewer.
            to = None if fixing else alternative(cfg, s, key)
            if not to:
                reason = "Only the original worker can fix the review findings" if fixing else f"No eligible alternative on the {s['route']} route"
                return paused(run, f"{off}. {reason}")
            s["current"] = to
            target = current_plan(cfg, s)
            dispatch_reason = off
            print(f"baton: {off}, so using {describe(target)} instead.")
            prompt = prompts.takeover(run, target, cfg, describe(plan), off) if s["attempts"] else prompts.worker(run, target, cfg)
            resume = False
            continue
        problem = restricted(plan, s)
        if problem:
            said = f"{problem}, so it wasn't started. `baton continue --switch` hands it to the route's other model."
            return cut_short(run, fixing, "error", said) if fixing else finish(run, "error", said)
        why = tools.missing(plan["tool"])
        if why and tools.disabled(plan["tool"]):
            continue  # switched off during the availability check
        if why:
            said = (f"{describe(plan)} can't run: {why}. Install it and run `baton continue`, "
                    "or `baton continue --switch` to hand it to the other plan.")
            return cut_short(run, fixing, "error", said) if fixing else finish(run, "error", said)
        scope = None
        skip_local = (s.get("preference") or {}).get("skip_local")  # Fastest kept an eligible job hosted
        if active and allow_trial and not previous and not skip_local:  # one local attempt per job
            s.setdefault("trial_hosted_start", key)
            scope, exclusion = trial.worker_scope(cfg, s)
            if scope and tools.missing("ollama"):
                scope, exclusion = None, "ollama_unavailable"
            if not scope:
                trial.exclusion(run, cfg, plan, exclusion, at)
        if scope or plan["tool"] == "ollama":
            turn.release()
        reserve(bool(scope) or plan["tool"] == "ollama")
        if scope:
            local = config.plan(config.local_plan(cfg), cfg)
            told = prompts.worker(run, local, cfg, targets=scope["targets"])
            event = trial.begin(cfg, "worker", scope["task_type"], run.id, attempt=len(s["attempts"]) + 1)
            if event is None:
                allow_trial = False
                continue
            try:
                att = local_attempt(run, "trial", local, told, None, cfg, turn, live=run.live,
                                    worker_scope=scope, trial_event=event)
            except tools.ProviderOff:
                trial.exclusion(run, cfg, plan, "ollama_unavailable", at)
                allow_trial = False
                continue
            done = att and trial_result(run, cfg, att) == "done"
            announce(run)  # after the grade, which can change the result
            if done:
                return accepted(run, att)
            allow_trial = False
            continue
        session = s["sessions"].get(key) if resume else None
        # A route slot can be reassigned while the run is stopped. Only the last
        # attempt's matching session can know what this prompt continues.
        if (plan["tool"] == "ollama" or previous.get("session") != session
                or any(previous.get(k) != plan[k] for k in ("tool", "model"))):
            session = None
        if not session:
            s["sessions"].pop(key, None)
        had = already_shown(s, session) if session else []  # each picture goes into a session once
        shown = [name for name in s.get("pictures", []) if name not in had]
        gone = [name for name in shown if not run.picture(name).is_file()]
        if gone:
            return finish(run, "error", f"These pictures are gone from {run.dir / 'pictures'}: {', '.join(gone)}. Nothing was started without them.")
        if resume and not session:  # nothing to resume: start fresh from the handoff instead
            who = describe(previous) if previous else "An earlier attempt"
            prompt = prompts.takeover(run, plan, cfg, who, "there is no matching session to resume") + "\n" + prompt
        if plan["tool"] == "grok":
            turn.take(run)
        else:
            turn.release()
        told = prompt + "\n" + prompts.pictures(run, shown, plan["tool"]) if session and shown else prompt  # a new session's prompt lists them already
        if plan["tool"] == "ollama" and trial.active(cfg):
            continue  # the trial may have started since this slot was selected
        if plan["tool"] != "ollama" and not bypassed(s):
            trial.start_shadow(run, cfg)
        try:
            if plan["tool"] == "ollama":
                att = local_attempt(run, key, plan, told, session, cfg, turn, shown, run.live, bool(fixing),
                                    dispatch_reason=dispatch_reason)
                if att is None:
                    continue
                announce(run)
            else:
                att = workers.attempt(run, key, plan, told, session, cfg, turn, shown, run.live, bool(fixing),
                                      dispatch_reason=dispatch_reason)
        except workers.UnsafeTransfer as e:
            return finish(run, "interrupted", str(e), handoff_blocked=True)
        except tools.ProviderOff:
            continue  # changed during preparation, before the worker started
        dispatch_reason = ""
        if att.get("warning") and att["warning"] not in s["warnings"]:
            s["warnings"].append(att["warning"])
        if (failed := blocked.settle(run, cfg, att)) and not to_check(run, testruns.result(run, cfg["test_command_pattern"])):
            att.update(outcome="checks_failed", detail="Codex's sandbox blocks these tests, and they failed when baton ran them: "
                                                       + short("; ".join(t["command"] for t in failed), 200))
            run.save()
        outcome = att["outcome"]

        if plan["tool"] == "ollama" and not fixing and (why := weak(run, cfg, att)):
            if outcome == "cant_see":
                s.setdefault("blind", []).append(f"{plan['tool']} {plan['model']}")
                left_out(run, blind(plan, s))
            att["handoff"] = why
            run.save()
            continue

        if fixing and outcome in ("done", "not_finished", "checks_failed"):
            review.settle(run, fixing)
            if outcome == "not_finished":
                return finish(run, "not_finished", f"{describe(plan)} stopped before finishing what the review found: {att['detail']}. "
                                                   "`baton continue` tries again.")
            if outcome == "checks_failed":
                return finish(run, "checks_failed", f"Checks failed after fixing what the review found, with {describe(plan)}: {att['detail']}")
        if fixing and outcome in ("error", "cant_see"):
            return cut_short(run, fixing, "error", f"{describe(plan)} hit an error while fixing what the review found: {att['detail']}. "
                                                   "`baton continue` picks it up.")

        if outcome == "done":
            why = unfinished(run, cfg)
            s["check"] = [t["name"] for t in to_check(run, testruns.result(run, cfg["test_command_pattern"]))]
            if why or fixing or not review.due(run, cfg):
                return finish(run, "not_finished" if why else "done", why)
            turn.release()  # a review takes minutes, and another Grok job needn't wait for it
            back = review_now(run, cfg, att)
            if not back:
                return finish(run, "done", "")
            if back == "takeover":
                att["handoff"] = QWEN_FINDINGS
                run.save()
                continue
            prompt, resume = prompts.review_fix(review.fixing(s)["findings"]), True
            continue
        if outcome == "needs_decision":
            s["decision"] = att["detail"]
            return finish(run, "needs_decision", att["detail"])
        if outcome == "error":
            return finish(run, "error", f"{describe(plan)} hit an ordinary error (not a usage limit): {att['detail']}. "
                                        "`baton continue` retries; `baton continue --switch` hands it to the other plan.")

        if outcome == "limit":
            hit = dict(att["limit"], tool=plan["tool"], model=plan["model"], run=run.id, time=runs.now())
            if plan["tool"] == "grok":
                hit["at"] = time.time()  # to the moment, so a Grok run that finishes later clears it
            s["limits"].append(hit)
            runs.log_limit(hit)
            if plan["tool"] not in s["out"]:
                s["out"].append(plan["tool"])
            going, why = "hit its usage limit", "its usage limit ran out"

        if outcome == "too_many_requests":  # never a used-up plan: nothing goes in 'out', 'limits' or limits.jsonl
            waits = s["waits"] = s.get("waits", 0) + 1
            if waits <= WAITS:
                print(f"baton: Grok said too many requests. That isn't your plan running out: waiting {WAIT_SECONDS:g} seconds, "
                      f"then carrying on ({waits} of {WAITS}).", flush=True)
                measurements.waiting(s["timing"], "rate_limit", measurements.now())
                run.write_state()
                time.sleep(WAIT_SECONDS)
                measurements.waiting(s["timing"], None, measurements.now())
                if att["actions"] or att["messages"] or any(att["tokens"].values()):
                    prompt, resume = prompts.carry_on("Grok was asked too often"), True
                continue  # if it hadn't started on the work, the same prompt goes in again
            s.setdefault("too_busy", []).append(plan["tool"])
            going, why = f"still says too many requests after {WAITS} waits", "it was asked too often, and waiting didn't clear it"

        if fixing and outcome in ("limit", "too_many_requests"):
            return cut_short(run, fixing, "limit_stopped", f"{describe(plan)} {going} while fixing what the review found. "
                                                           f"{reset_times(s) + ' ' if outcome == 'limit' else ''}`baton continue` picks it up.")

        if outcome in ("limit", "too_many_requests"):
            to, ending = next_choice(cfg, s, key, outcome == "limit")
            if ending:
                return finish(run, *ending)
            target = config.plan(route[to], cfg)
            print(f"baton: {plan['model']} {going}; handing over to {describe(target)}.")
            s["current"] = to
            if took_over(s):  # it ran out while taking over from Qwen: the next one needs all that it was given
                qwen = next(a for a in reversed(s["attempts"]) if a["tool"] == "ollama")
                if reason := handover_reason(qwen):
                    why += f". It had taken over from {describe(qwen)}, because: {reason}"
                diff = qwen_changes(run)
                prompt = prompts.from_qwen(run, target, cfg, describe(plan), why, diff, qwens[0] if qwens[0] != diff else "",
                                           qwens[1] if qwens[1] != note_of(run) else "")
            else:
                prompt = prompts.takeover(run, target, cfg, describe(plan), why)
            resume = False
            continue

        if outcome == "cant_see":
            s.setdefault("blind", []).append(f"{plan['tool']} {plan['model']}")
            left_out(run, blind(plan, s))
            to = alternative(cfg, s, key)
            if not to:
                return finish(run, "error", f"{describe(plan)} couldn't see this job's pictures ({att['detail']}), and no other model on this route can take it now.")
            target = config.plan(route[to], cfg)
            print(f"baton: {plan['model']} couldn't see the pictures ({att['detail']}); handing over to {describe(target)}.")
            s["current"] = to
            prompt = prompts.takeover(run, target, cfg, describe(plan), f"it couldn't see the pictures ({att['detail']}), so don't rely on anything it said about them")
            resume = False
            continue

        if outcome == "refused_command":
            times = s["refused"] = s.get("refused", 0) + 1
            if times == 1:
                print(f"baton: Grok's turn ended because a command isn't allowed ({short(att['detail'])}); telling it and carrying on.", flush=True)
                prompt, resume = prompts.refused(att["detail"]), True
                continue
            outcome = att["outcome"] = "missing"
            att["missing"] = [f"permission for a command ({short(att['detail'])})"]
            att["detail"] = f"a command that isn't allowed ended its turn a second time ({short(att['detail'])})"

        if outcome == "missing":
            s["missing"] = att["missing"]
            return finish(run, "not_finished", f"{describe(plan)} stopped, because something it needs isn't here: {att['detail'].rstrip('.')}. "
                                               "Baton didn't try again or move it to a stronger model, because that wouldn't help. "
                                               "Once it's there, `baton continue` carries on from here.")

        if outcome == "not_finished":
            up = plan_for(cfg, s["route"], "escalate", s.get("balance")) if key != "escalate" else None
            if up and up["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(up, s, cfg):
                print(f"baton: {plan['model']} didn't finish ({att['detail']}); moving up to {describe(up)}.")
                s["current"] = "escalate"
                prompt = prompts.takeover(run, up, cfg, describe(plan), f"it gave up before finishing ({att['detail']})")
                resume = False
                continue
            if up and (off := tools.disabled(up["tool"])):
                return paused(run, f"{describe(plan)} stopped before finishing: {att['detail']}. Can't move up because {off}")
            return finish(run, "not_finished", f"{describe(plan)} stopped before finishing: {att['detail']}. "
                                               "`baton continue` tries again; `baton continue --switch` hands it to the other plan.")

        # checks_failed
        fails = s["failed_checks"][key] = s["failed_checks"].get(key, 0) + 1
        if fails < cfg["failed_checks_before_escalate"]:
            print(f"baton: checks failed ({att['detail']}); retrying with {plan['model']}.")
            prompt, resume = prompts.retry(att), True
            continue
        up = plan_for(cfg, s["route"], "escalate", s.get("balance")) if "escalate" in route and key != "escalate" else None
        if up and up["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(up, s, cfg):
            print(f"baton: checks failed {fails} times; moving up to {describe(up)}.")
            s["current"] = "escalate"
            prompt = prompts.takeover(run, up, cfg, describe(plan), f"its result failed the checks {fails} times ({att['detail']})")
            resume = False
            continue
        if up and (off := tools.disabled(up["tool"])):
            return paused(run, f"Checks failed {fails} times with {describe(plan)}. Can't move up because {off}")
        return finish(run, "checks_failed", f"Checks failed {fails} times with {describe(plan)}: {att['detail']}")


def last_message(state):
    """The last worker's whole final message, for a person: a plan it wrote comes before the question."""
    atts = state["attempts"]
    return workers.answer_text(atts[-1]["messages"][-1]) if atts and atts[-1].get("messages") else ""


def unfinished(run, cfg):
    """Why a run whose worker says it's finished isn't, or "". Tests are what baton saw. The worker's word that one was failing
    before only counts when nothing else is wrong, and then the run says which test to check."""
    tests = testruns.result(run, cfg["test_command_pattern"])
    if tests["state"] == "failed" and not to_check(run, tests):
        n = tests["count"]
        return f"The worker said it finished, but {'tests' if n is None else '1 test' if n == 1 else f'{n} tests'} still failed when baton last saw them run."
    failed = [t["text"] + (f" ({t['why']})" if t.get("why") else "") for t in (run.state.get("tasks") or {}).get("list", []) if t["is"] == "failed"]
    return f"The worker said it finished, but marked this as failed: {'; '.join(failed)}." if failed else ""


def to_check(run, tests):
    """[{'name', 'note'}]: the failing tests that are all that's wrong with a finished run, when its worker says they were failing
    before it began and baton didn't see that itself. Empty when a task is left, or when any failure isn't accounted for."""
    tasks = (run.state.get("tasks") or {}).get("list", [])
    return tests["claimed"] if tests["state"] == "failed" and all(t["is"] == "done" for t in tasks) else []


def trial_problem(run, cfg, att):
    if att.get("scope_refused"):
        return "Qwen attempted an edit outside its approved targets"
    if att["outcome"] != "done":
        return f"Qwen {att['outcome'].replace('_', ' ')}: {short(att['detail'], 300)}"
    return unfinished(run, cfg)


def trial_result(run, cfg, att):
    """Judge Qwen's one bounded attempt: "done", or "handoff" with why saved on the attempt."""
    event = att["trial"]
    slot = qwen_successor(cfg, run.state)
    hosted = config.plan(cfg["routes"][run.state["route"]][slot], cfg) if slot else None
    if (not att["files"] and not any(m.strip() for m in att["messages"])
            and not (event.get("quick_repair") or {}).get("initial_failure")):
        why = trial.no_output(event, att.get("stopped") or event.get("stopped") or att["outcome"])
        trial.worker_outcome(event, why, hosted)
        att["handoff"] = why
        if att["outcome"] == "done":
            att.update(outcome="not_finished", detail=why)
        run.save()
        qwen_log.capture(run.state)
        return "handoff"
    test_commands.run_checks(run, cfg, att)
    why = trial_problem(run, cfg, att)
    if "pilot" not in event:
        pilot.decide(run, cfg, att, why)  # e.g. resuming an interrupted failure
    verified = pilot.unsampled(event)
    if verified and (why or not pilot.on(cfg) or review.due(run, cfg)):
        # The local deadline or the trial window could have ended during verification.
        pilot.withdraw(run, att, grade_due=True)
        event["reviewer"].update(status="pending", skip=None, counted=False)
        event["pilot"].update(mode="full", state="suspended", why=why or "a full grade is required")
        verified = False
    check = (event.get("pilot") or {}).get("verification") or {}
    if not why and check.get("outcome") == "failed":
        why = "The independent replacement check failed: " + check["why"]
    if why and att["outcome"] == "done":
        att.update(outcome="not_finished", detail=why)
    trial.worker_outcome(event, why, hosted)
    run.save()
    findings = not why and review.due(run, cfg) and review_now(run, cfg, att)
    if event["reviewer"]["status"] == "pending":
        trial.judge_worker(run, cfg, att, None)
    if event["reviewer"]["skip"] == "plan" and "codex" not in run.state["out"]:
        # The grader can hit a limit without reporting a reset time.
        run.state["out"].append("codex")
    if (run.dir / "stop").exists():
        raise KeyboardInterrupt
    if verified:
        print("baton: verified the exact replacement. This one wasn't picked for a sample grade.", flush=True)
    elif not why:
        judgment = event["judgment"]
        total = judgment.get("total") if judgment else None
        if type(total) not in (int, float):
            why = "Codex could not judge Qwen's work"
        elif not judgment["usable_as_is"]:
            correction = judgment["correction"] or judgment["reason"]
            why = f"Codex found that Qwen's work needs correction: {short(correction, 350)}"
        elif findings:
            why = QWEN_FINDINGS  # even work Codex called usable: Qwen doesn't fix findings
        elif check and judgment.get("problem") not in (None, "none"):
            why = f"Codex reported a problem with the exact replacement ({judgment['problem']})"
        elif total < 8.0:
            why = f"Codex graded Qwen's work {total:g}/10, below the required 8.0/10"
    trial.worker_outcome(event, why, hosted)
    if why:
        pilot.settle(run, att, why)  # persist a regression before any takeover
    if why and att["outcome"] == "done" and why != QWEN_FINDINGS:
        att.update(outcome="not_finished", detail=why)
    if why:
        att["handoff"] = why
    run.save()
    qwen_log.capture(run.state)
    if why:
        return "handoff"
    run.state["check"] = [t["name"] for t in to_check(run, testruns.result(run, cfg["test_command_pattern"]))]
    return "done"


def review_now(run, cfg, att):
    """Review a job that would otherwise be called done. "fix" when what it found goes back to the worker: the review is then
    saved as being fixed. "takeover" when Qwen did the work, which someone else then fixes. Else False."""
    record, back = None, False
    if run.files_touched():
        print("baton: having it reviewed before calling it done.", flush=True)
    try:
        record = review.review(run, cfg)
        if record and record["findings"]:
            back = "takeover" if att["tool"] == "ollama" else "fix" if att.get("session") else False
        if back == "fix":
            record["state"] = "fixing"
            run.save()
    finally:
        footprint.resumed(run)  # what others changed meanwhile isn't the job's
    if record:
        print(f"baton: {reviewed.line(record)}.", flush=True)
    return back


def cut_short(run, record, status, message):
    """The fix turn can't go on. With nothing edited the job is done, its findings open; else it stops as it is."""
    if review.fixed_something(run.state):
        return finish(run, status, message)
    review.settle(run, record, listen=False)
    return finish(run, "done", "")


def finish(run, status, message, *, handoff_blocked=False):
    if handoff_blocked:
        run.state["handoff_blocked"] = True
    if review.fixing(run.state):  # stopped in the middle of fixing
        review.after_fix(run, review.fixing(run.state))
    announce(run)  # an attempt that was stopped or interrupted
    for att in run.state["attempts"]:
        local_log.finish(att)
    footprint.end(run)
    if getattr(run, "live", None):
        run.live.close()
    if getattr(run, "shadow", None):
        run.turn.release()  # no more worker decisions, so another Grok job needn't wait for the routing guess
        trial.finish_shadow(run, cancel=status in ("stopped", "interrupted"))
    run.state["status"], run.state["message"] = status, message
    trial.record_takeovers(run.state, status)
    if status == "done" and run.state.get("repairs"):
        pilot.corrected(run)
        qwen_lessons.record_repair(run)
    if status == "done" and run.state.get("plan_only"):
        run.plan_path.write_text(plan_of(run) + "\n")
    measurements.terminal(run.state, status)
    run.save()
    qwen_log.capture(run.state)
    # Keep the pending grade visible until a successful terminal record is durable.
    attempts = run.state["attempts"]
    if status == "done" and len(attempts) == 1 and (attempts[0].get("trial") or {}).get("pilot"):
        pilot.settle(run, attempts[0], "")
    print(report(run))
    return {"done": 0, "needs_decision": 10}.get(status, 1)


def plan_of(run):
    """The whole plan that a job that only plans ended with."""
    return last_message(run.state)


def reset_times(state):
    known = {}
    for hit in state["limits"]:
        if hit.get("resets"):
            known[hit["tool"]] = hit["resets"]
    if not known:
        return "Reset times unknown."
    return "Resets: " + ", ".join(f"{tool} {when}" for tool, when in known.items()) + "."


def short(text, width=90):
    first = text.strip().splitlines()[0] if text.strip() else ""
    return first[:width] + ("…" if len(first) > width or "\n" in text.strip() else "")


ANSWER_LINES = 60  # a text answer longer than this goes to answer.md; the report shows the start


def report(run, cfg=None):
    """For the chat. A run that changed files gets under 10 lines; one that only answered gets the
    whole answer too. Everything else stays in the run folder."""
    s = run.state
    atts = s["attempts"]
    used = " → ".join(dict.fromkeys(describe(a) if a["tool"] == "ollama" else
                                    f"{a['model']} {a['effort']}" + (f" [{a['model_id']}]" if a.get("model_id") else "")
                                    for a in atts)) or "none"
    tests = run.tests()
    pattern = cfg["test_command_pattern"] if cfg else None
    if tests and pattern is None:
        pattern = run.test_pattern()
    not_run = run.not_run(pattern)
    status = s["status"] + (f" · {len(not_run)} test(s) NOT run" if not_run else "")
    lines = [f"baton {s['id']} · {s['route']} · {status}", f"models: {used}"]
    lines += [f"warning: {w}" for w in s["warnings"]]
    files = run.files_touched()
    if files:
        lines.append(f"files: {len(files)} touched: " + ", ".join(files[:4]) + (" …" if len(files) > 4 else ""))
    last = atts[-1] if atts else {}
    t = next(testruns.observed(reversed(tests), pattern), None) if tests else None
    if t:
        result = "not run after the change" if t["before_edits"] and files else ("FAILED" if t["failed"] else "passed")
        lines.append(f"tests: last run {result}: {short(t['command'])}{runs.OUTSIDE if t.get('outside') else ''}")
    at = len(lines)  # where the review goes, once it's known how much room there is
    if s["status"] == "done" and s.get("check"):
        lines.append(f"check a test: {', '.join(s['check'])[:300]} (the worker reports it was failing before; baton didn't see that)")
    if not_run:
        lines.append("NOT run here, run these yourself: " + " ; ".join(not_run))
    already = sorted({x for a in atts for x in a.get("already_failing", [])})
    if already:
        lines.append("already failing before the run (not counted): " + "; ".join(already)[:600])
    blocked = sorted({b for a in atts for b in a["blocked"]})
    if blocked:
        lines.append("blocked: " + "; ".join(short(b) for b in blocked)[:200])
    todo = sorted({x for a in atts for x in a.get("run_yourself", [])})
    if todo:
        lines.append("run yourself: " + " ; ".join(todo)[:200])
    lines[at:at] = review_lines(s, 9 - len(lines) - bool(s["message"]))
    if s["status"] == "needs_decision":  # what you're asked to decide on, never cut off
        return "\n".join(lines[:9] + ["decision:", last_message(s) or s["message"], f"log: {run.dir}"])
    if s["message"]:
        lines.append(s["message"][:400])
    lines = "\n".join(lines).splitlines()[:9]
    answer = workers.answer_text(last["messages"][-1]) if last.get("messages") else ""
    if s.get("plan_only") and s["status"] == "done":  # what it was for, so never cut off
        return "\n".join(lines + ["plan (nothing was changed):", answer, f"to follow it: baton run --plan {run.plan_path} \"...\"", f"log: {run.dir}"])
    if answer and not files and s["status"] != "needs_decision":  # the answer is the result: show all of it
        return "\n".join(lines + ["answer:"] + answer_block(run, answer) + [f"log: {run.dir}"])
    summary, cut = summary_lines(answer, 9 - len(lines)) if answer and not s["message"] else ([], False)
    return "\n".join(lines + summary + [f"log: {run.dir}" + (f" · full answer: baton show {s['id']}" if cut else "")])


def review_lines(s, room):
    """The review in the report: its one line, then what is still open, in as many lines as there is room for."""
    found = reviewed.latest(s)
    if not found:
        return []
    lines = [reviewed.line(found)] + ([f"check this: {reviewed.UNTESTED}"] if found.get("untested") else [])
    still, room = reviewed.open_findings(found), max(1, room - len(lines))
    shown = still if len(still) <= room else still[:room - 1]
    lines += [f"open: {f['file']}:{f['line']} {short(f['problem'], 80)} Fails: {short(f['fails'], 80)}" for f in shown]
    if len(still) > len(shown):
        lines.append(f"open: {len(still) - len(shown)} more, listed in handoff.md in the log folder")
    return lines


def answer_block(run, answer):
    rows = answer.splitlines()
    if len(rows) <= ANSWER_LINES:
        return rows
    saved = run.dir / "answer.md"
    saved.write_text(answer + "\n")
    return rows[:ANSWER_LINES] + [f"… {len(rows) - ANSWER_LINES} more lines in {saved}"]


def summary_lines(answer, room):
    """The answer's first lines that fit, never ending on a line that only introduces a list.
    Returns (lines, whether some of the answer was left out)."""
    rows = [r for r in answer.splitlines() if r.strip()]
    if room <= 0 or not rows:
        return [], bool(rows)
    take = rows[:room]
    while len(take) > 1 and introduces(take[-1]):
        take.pop()
    if introduces(take[-1]):  # only the intro fits: the first line with content says more
        take = [next((r for r in rows if not introduces(r)), take[-1])]
    lines = ["summary: " + take[0][:200]] + ["  " + r[:200] for r in take[1:]]
    return lines, len(take) < len(rows)


def introduces(line):
    """'Here is what changed:' and '**Changes:**' only lead into what follows."""
    return re.sub(r"[\s*_]+$", "", line).endswith(":")
