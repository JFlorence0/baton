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
"""
import os
import re
import time

from . import changes, config, jobs, prompts, runs, testruns, tools, workers
from .config import describe

WAITS = 3  # how many times one run waits when Grok says it's asked too often
WAIT_SECONDS = float(os.environ.get("BATON_GROK_WAIT") or 60)  # tests set it shorter


def start(cfg, project, choice, plan_text="", balanced=None, loaded=(), plan_only=False, plan_from=None, keep_going=False, repairs=None):
    """loaded is the task's pictures, from pictures.load. plan_only is a job that writes a plan and changes nothing.
    plan_from is the run whose plan this is one part of: its id, or "a file". keep_going is a job of a chat that keeps going:
    it decides what is small itself. repairs is the failed run this one has another try at."""
    want = {"pictures": [name for name, _ in loaded], "plan_only": plan_only}
    key = startable(cfg, choice["route"], want)
    if balanced and balanced["start"] == "backup" and key == "first":
        why = blind(config.plan(cfg["routes"][choice["route"]]["backup"], cfg), want)
        if why:
            print(f"baton: staying on the first choice after all: {why}.")
            balanced = dict(balanced, start="first", shifted=False, line=f"{balanced['line']}. Stayed on the first choice after all: {why}")
        else:
            key = "backup"  # balancing: decided once, here, and never again while the run lasts
    for other in runs.active_in(project):
        print(f"baton: note: run {other.id} ({other.state['route']}) is also active in this project; carrying on.")
    run = runs.Run.create(project, choice["task"], choice["route"], choice["reason"], plan_text)
    run.state["current"] = key
    run.state["areas"] = choice.get("areas", [])  # kept with the run, so a backup gets the same map
    run.state["savings"] = dict(cfg["savings"])  # which were on when it started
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
    if choice.get("notes"):
        run.state["refusal_check"] = choice["notes"]  # why a refuse match was let through, for `baton show`
    if balanced:
        run.state["balance"] = {k: v for k, v in balanced.items() if k != "hold"}
    route = cfg["routes"][run.state["route"]]
    if loaded:
        run.add_pictures(loaded)
        for other in ("first", "backup", "third")[:("first", "backup", "third").index(key)]:
            left_out(run, blind(config.plan(route[other], cfg), run.state))
    changes.begin(run)
    return drive(run, cfg, prompts.worker(run, config.plan(route[key], cfg), cfg), resume=False)


def blind(plan, s):
    """Why this plan can't take a run with these pictures, or None. s is the run's state: a model that turned out
    not to see them is noted there, for this run only."""
    if plan and s.get("plan_only") and plan["tool"] == "grok":
        return "Grok can't do a job that only plans"  # nothing here can promise that it wouldn't change a file
    if not plan or not s.get("pictures"):
        return None
    if f"{plan['tool']} {plan['model']}" in s.get("blind", []):
        return f"{plan['model']} couldn't see this job's pictures"
    return None if tools.sees(plan) else f"{plan['model']} can't see pictures"


def unfit(plan, s):
    """None if this plan can take the run, else why not."""
    return tools.missing(plan["tool"]) or blind(plan, s)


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


def sighted(cfg, s, key):
    """The route's next choice that can take a run whose model couldn't see its pictures, or None."""
    route = cfg["routes"][s["route"]]
    for other in ("first", "backup", "third"):
        plan = config.plan(route.get(other), cfg)
        if plan and other != key and plan["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(plan, s):
            return other
    return None


def startable(cfg, name, s=None):
    """Which of the route's choices can run here: 'first', else 'backup', else 'third', if its tool is
    installed. Raises ToolMissing, before any run exists, when none can. s holds the task's pictures, if any."""
    route, s = cfg["routes"][name], s or {}
    first, backup, third = (config.plan(route.get(key), cfg) for key in ("first", "backup", "third"))
    why = unfit(first, s)
    if not why:
        return "first"
    if any(blind(p, s) for p in (first, backup, third)):
        for key, p in (("backup", backup), ("third", third)):
            if p and not unfit(p, s):
                print(f"baton: {why}, so using {describe(p)} instead.")
                return key
        reasons = "; ".join(dict.fromkeys(unfit(p, s) for p in (first, backup, third) if p))
        raise tools.ToolMissing(f"no model on the {name} route can take this job{'' if s.get('plan_only') else ' with its pictures'}: {reasons}. {'Change' if s.get('plan_only') else 'Send it without them, or change'} the route.")
    if backup and not tools.missing(backup["tool"]):
        print(f"baton: {first['tool']} isn't available, so using {describe(backup)} instead" + ("." if third else " (no backup for this run)."))
        return "backup"
    if third and not tools.missing(third["tool"]):
        print(f"baton: {first['tool']} and {backup['tool']} aren't available, so using {describe(third)} instead.")
        return "third"
    other = f"its backup {describe(backup)} can't run either" if backup else "its backup is 'stop'"
    other = f"neither its backup {describe(backup)} nor its third choice {describe(third)} can run either" if third else other
    raise tools.ToolMissing(f"can't run the {name} route: {describe(first)} needs {first['tool']} ({why}), and {other}.")


def resume(cfg, run, answer=None, switch=False, loaded=(), stronger=False, on=None):
    """Pick a stopped run back up: same session, the user's answer, or (switch) another of the route's choices,
    or (stronger) the route's own 'escalate' plan, or (on) the choice that is named, because its plan is back.
    loaded is the pictures that came with the answer, from pictures.load."""
    s = run.state
    if loaded:
        run.add_pictures(loaded)
    route = cfg["routes"][s["route"]]
    stopped = s["status"]
    if stronger and not stronger_plan(cfg, s):
        print(f"baton: the {s['route']} route has no stronger model that can take this run now.")
        return 2
    if s["attempts"] and jobs.stop_worker(s["attempts"][-1]):
        print("baton: its last worker was still running without baton, so it was stopped first.")
    were_out = s["out"]
    s["out"] = []  # plans may have reset since it stopped; a new limit will show up again if not
    s["failed_checks"].pop(s["current"], None)
    for spent in ("waits", "refused", "too_busy"):
        s.pop(spent, None)
    lacked = s.pop("missing", None)
    on = on if on in route and on != s["current"] and config.plan(route[on], cfg) and not unfit(config.plan(route[on], cfg), s) else None
    if switch or stronger or on:
        other = "escalate" if stronger else on or switch_to(cfg, route, s["current"], were_out, s)
        before = plan_for(cfg, s["route"], s["current"]) if s["current"] in ("escalate", *route) else s["attempts"][-1]
        target = config.plan(route[other], cfg)
        if target is None:
            print(f"baton: the {s['route']} route never switches models (its backup is 'stop').")
            return 2
        if blind(target, s):
            print(f"baton: {blind(target, s)}, so run {run.id} can't be handed to it.")
            return 2
        named = {"first": ", the route's first choice", "backup": ", the route's backup", "third": ", the route's third choice", "escalate": ", the route's stronger model"}
        print(f"baton: handing run {run.id} from {describe(before)} to {describe(target)}{named[other] if 'third' in route or stronger else ''}.")
        s["current"] = other
        why = "every plan it could use ran out, and this one is back" if on else f"it stopped before finishing ({stopped}) and the user asked baton to switch"
        return drive(run, cfg, prompts.takeover(run, target, cfg, describe(before), why), resume=False)
    now = plan_for(cfg, s["route"], s["current"])
    if now and f"{now['tool']} {now['model']}" in s.get("blind", []):  # its session never saw the pictures, so don't carry on in it
        to = sighted(cfg, s, s["current"]) if config.plan(route["backup"], cfg) else None
        if to:
            s["current"] = to
        else:
            s["blind"] = []  # nobody else can take it: another try, from the start
        s["sessions"].pop(s["current"], None)
        target = plan_for(cfg, s["route"], s["current"])
        print(f"baton: continuing run {run.id} from the start with {describe(target)}, because {now['model']} couldn't see its pictures.")
        return drive(run, cfg, prompts.takeover(run, target, cfg, describe(now), "it couldn't see the pictures, so don't rely on anything it said about them"), resume=False)
    if answer:
        s.setdefault("answers", []).append({"asked": last_message(s) or s.get("decision") or "", "answer": answer, "at": time.time()})
        return drive(run, cfg, prompts.answer(answer), resume=True)
    if stopped == "needs_decision":
        print(f"baton: run {run.id} is waiting for your decision:\n{last_message(s) or s['decision']}")
        print(f'Answer with: baton continue {run.id} "your answer"')
        return 10
    print(f"baton: continuing run {run.id} ({stopped}) with {describe(plan_for(cfg, s['route'], s['current']))}.")
    why = f"this was missing: {'; '.join(lacked)}. The person wants you to carry on, so first check whether it's there now" if lacked else f"it stopped: {stopped}"
    return drive(run, cfg, prompts.carry_on(why), resume=True)


def stronger_plan(cfg, s):
    """The route's own 'escalate' plan, if this run isn't on it already and it can run now. Else None."""
    route = cfg["routes"].get(s["route"], {})
    if "escalate" not in route or s["current"] == "escalate":
        return None
    up = config.plan(route["escalate"], cfg)
    last = s["attempts"][-1] if s["attempts"] else {}
    same = (up["model"], up["effort"]) == (last.get("model"), last.get("effort"))
    return None if same or up["tool"] in s["out"] or unfit(up, s) else up


def switch_to(cfg, route, current, were_out, s=None):
    """The choice `--switch` hands to: the next one after this, in the order first, backup, third, first.
    It skips a choice that can't run here or was out when the run stopped, unless they all are."""
    order = [key for key in ("first", "backup", "third") if key in route]
    if len(order) == 2:  # two choices: always the other one
        return "first" if current == "backup" else "backup"
    at = order.index(current) if current in order else 0  # moved up: like the first choice, so the backup is next
    after = [key for key in order[at + 1:] + order[:at + 1] if key != current]
    for key in after:
        p = config.plan(route[key], cfg)
        if p["tool"] not in were_out and not unfit(p, s or {}):
            return key
    return after[0]


def plan_for(cfg, name, key):
    """The plan behind 'first', 'backup' or 'escalate'. A route with no 'escalate' of its own borrows the
    first choice of a stronger route (the default route if it's stronger, else the next one up in cost).
    None when there is nothing to move up to, or when the route never switches models."""
    route = cfg["routes"][name]
    if key == "third" and key not in route:
        raise config.ConfigError(f"this run was on the {name} route's third choice, which the config no longer has. "
                                 "Put 'third' back, or hand the run on with `baton continue --switch`.")
    if key != "escalate" or "escalate" in route:
        return config.plan(route[key], cfg)
    if config.plan(route["backup"], cfg) is None:
        return None
    own = config.plan(route["first"], cfg)
    stronger = sorted((r for r in cfg["routes"].values() if r["cost"] > route["cost"]),
                      key=lambda r: (r is not cfg["routes"][cfg["default_route"]], r["cost"]))
    for r in stronger:
        up = config.plan(r["first"], cfg)
        if up != own:
            return up
    return None


def next_choice(cfg, s, key, limit):
    """Where a run goes when the plan at `key` can't go on: ('backup', None), or (None, (status, message))
    to stop. The third choice comes only when the first and the backup are both out or can't run.
    limit is False when Grok was only asked too often, which isn't a used-up plan."""
    route = cfg["routes"][s["route"]]
    first, backup, third = (config.plan(route.get(k), cfg) for k in ("first", "backup", "third"))
    plan = plan_for(cfg, s["route"], key)
    closed = set(s["out"]) | set(s.get("too_busy", []))
    hit = f"{describe(plan)} hit its usage limit" if limit else \
        (f"{describe(plan)} still says too many requests after {WAITS} waits. That isn't your plan running out, and it usually passes. "
         "There was nothing else to hand the task to")

    def gone(p):
        return p["tool"] in closed or bool(unfit(p, s))

    def stop(status, message):
        if third and key != "third" and gone(first) and gone(backup) and not gone(third):
            return "third", None
        return None, (status if limit else "error", message)

    if third and key in ("backup", "third"):  # it got here by --switch, so an earlier choice may still have room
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
    first_missing = unfit(first, s)
    if key == "backup" and first_missing:  # started on the backup because the first choice can't run here
        return stop("limit_stopped", f"{hit}, and the first choice can't run here ({first_missing}). "
                                     f"{reset_times(s)} `baton continue` resumes it.")
    if key == "backup" and (s.get("balance") or {}).get("shifted") and first["tool"] not in closed:
        return "first", None  # balancing started it on the backup; the first choice was running high, not out
    if key == "backup" or (backup and backup["tool"] in closed):
        return stop("out_of_plans", all_out(s, hit, limit, everything, bool(third)))
    if backup is None:
        return stop("limit_stopped", f"{hit}. This route doesn't switch models mid-task, "
                                     f"so it stopped. {reset_times(s)} `baton continue` resumes it.")
    if key == "first" and blind(backup, s):
        return stop("limit_stopped", f"{hit}, and the backup can't take over: {blind(backup, s)}. {reset_times(s)} `baton continue` resumes it.")
    if key == "first" and tools.missing(backup["tool"]):
        return stop("limit_stopped", f"{hit}, and the backup can't run: {backup['tool']} isn't "
                                     f"available ({tools.missing(backup['tool'])}). {reset_times(s)} `baton continue` resumes it.")
    return "backup", None


def state_of(key, p, s):
    why = ("is out of usage" if p["tool"] in s["out"] else "kept saying too many requests" if p["tool"] in s.get("too_busy", [])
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


def drive(run, cfg, prompt, resume):
    """One Grok worker runs at a time, so a run keeps Grok's turn while it's on Grok, waits included."""
    run.live = changes.Live(run)
    try:
        with runs.GrokTurn() as turn:
            return drive_on(run, cfg, prompt, resume, turn)
    except KeyboardInterrupt:  # Ctrl-C or `baton stop`, wherever it was: save it so it can be picked up
        return finish(run, *jobs.stopped(run))


def drive_on(run, cfg, prompt, resume, turn):
    route = cfg["routes"][run.state["route"]]
    s = run.state
    s["status"], s["pid"], s["pid_started"] = "running", os.getpid(), runs.started_at(os.getpid())
    s.pop("dismissed", None)  # picked up again, so it can need you again
    (run.dir / "stop").unlink(missing_ok=True)
    while True:
        key = s["current"]
        plan = plan_for(cfg, s["route"], key)
        why = tools.missing(plan["tool"])
        if blind(plan, s):
            return finish(run, "error", f"{blind(plan, s)}, so it wasn't started. `baton continue --switch` hands it to the route's other model.")
        if why:
            return finish(run, "error", f"{describe(plan)} can't run: {why}. Install it and run `baton continue`, "
                                        "or `baton continue --switch` to hand it to the other plan.")
        session = s["sessions"].get(key) if resume else None
        had = already_shown(s, session) if session else []  # each picture goes into a session once
        shown = [name for name in s.get("pictures", []) if name not in had]
        gone = [name for name in shown if not run.picture(name).is_file()]
        if gone:
            return finish(run, "error", f"These pictures are gone from {run.dir / 'pictures'}: {', '.join(gone)}. Nothing was started without them.")
        if resume and not session:  # nothing to resume: start fresh from the handoff instead
            prompt = prompts.takeover(run, plan, cfg, "An earlier attempt", "it ended before a session started") + "\n" + prompt
        if plan["tool"] == "grok":
            turn.take(run)
        else:
            turn.release()
        told = prompt + "\n" + prompts.pictures(run, shown, plan["tool"]) if session and shown else prompt  # a new session's prompt lists them already
        att = workers.attempt(run, key, plan, told, session, cfg, turn, shown, run.live)
        if att.get("warning") and att["warning"] not in s["warnings"]:
            s["warnings"].append(att["warning"])
        outcome = att["outcome"]

        if outcome == "done":
            why = unfinished(run, cfg)
            s["check"] = [t["name"] for t in to_check(run, testruns.result(run, cfg["test_command_pattern"]))]
            return finish(run, "not_finished" if why else "done", why)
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
                time.sleep(WAIT_SECONDS)
                if att["actions"] or att["messages"] or any(att["tokens"].values()):
                    prompt, resume = prompts.carry_on("Grok was asked too often"), True
                continue  # if it hadn't started on the work, the same prompt goes in again
            s.setdefault("too_busy", []).append(plan["tool"])
            going, why = f"still says too many requests after {WAITS} waits", "it was asked too often, and waiting didn't clear it"

        if outcome in ("limit", "too_many_requests"):
            to, ending = next_choice(cfg, s, key, outcome == "limit")
            if ending:
                return finish(run, *ending)
            target = config.plan(route[to], cfg)
            print(f"baton: {plan['model']} {going}; handing over to {describe(target)}.")
            s["current"] = to
            prompt = prompts.takeover(run, target, cfg, describe(plan), why)
            resume = False
            continue

        if outcome == "cant_see":
            s.setdefault("blind", []).append(f"{plan['tool']} {plan['model']}")
            left_out(run, blind(plan, s))
            to = sighted(cfg, s, key) if config.plan(route["backup"], cfg) else None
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
            up = plan_for(cfg, s["route"], "escalate") if key != "escalate" else None
            if up and up["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(up, s):
                print(f"baton: {plan['model']} didn't finish ({att['detail']}); moving up to {describe(up)}.")
                s["current"] = "escalate"
                prompt = prompts.takeover(run, up, cfg, describe(plan), f"it gave up before finishing ({att['detail']})")
                resume = False
                continue
            return finish(run, "not_finished", f"{describe(plan)} stopped before finishing: {att['detail']}. "
                                               "`baton continue` tries again; `baton continue --switch` hands it to the other plan.")

        # checks_failed
        fails = s["failed_checks"][key] = s["failed_checks"].get(key, 0) + 1
        if fails < cfg["failed_checks_before_escalate"]:
            print(f"baton: checks failed ({att['detail']}); retrying with {plan['model']}.")
            prompt, resume = prompts.retry(att), True
            continue
        up = config.plan(route["escalate"], cfg) if "escalate" in route and key != "escalate" else None
        if up and up["tool"] not in s["out"] + s.get("too_busy", []) and not unfit(up, s):
            print(f"baton: checks failed {fails} times; moving up to {describe(up)}.")
            s["current"] = "escalate"
            prompt = prompts.takeover(run, up, cfg, describe(plan), f"its result failed the checks {fails} times ({att['detail']})")
            resume = False
            continue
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


def finish(run, status, message):
    if getattr(run, "live", None):
        run.live.close()
    run.state["status"], run.state["message"] = status, message
    if status == "done" and run.state.get("plan_only"):
        run.plan_path.write_text(plan_of(run) + "\n")
    run.save()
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


def report(run):
    """For the chat. A run that changed files gets under 10 lines; one that only answered gets the
    whole answer too. Everything else stays in the run folder."""
    s = run.state
    atts = s["attempts"]
    used = " → ".join(dict.fromkeys(f"{a['model']} {a['effort']}" + (f" [{a['model_id']}]" if a.get("model_id") else "")
                                    for a in atts)) or "none"
    not_run = run.not_run()
    status = s["status"] + (f" · {len(not_run)} test(s) NOT run" if not_run else "")
    lines = [f"baton {s['id']} · {s['route']} · {status}", f"models: {used}"]
    lines += [f"warning: {w}" for w in s["warnings"]]
    files = run.files_touched()
    if files:
        lines.append(f"files: {len(files)} touched: " + ", ".join(files[:4]) + (" …" if len(files) > 4 else ""))
    last = atts[-1] if atts else {}
    tests = [t for t in run.tests() if not t.get("blocked")]
    if tests:
        t = tests[-1]
        result = "not run after the change" if t["before_edits"] and files else ("FAILED" if t["failed"] else "passed")
        lines.append(f"tests: last run {result}: {short(t['command'])}")
    if s["status"] == "done" and s.get("check"):
        lines.append(f"check a test: {', '.join(s['check'])[:300]} (the worker reports it was failing before; baton didn't see that)")
    if not_run:
        lines.append("NOT run here, run these yourself: " + " ; ".join(not_run)[:300])
    already = sorted({x for a in atts for x in a.get("already_failing", [])})
    if already:
        lines.append("already failing before the run (not counted): " + "; ".join(already)[:600])
    blocked = sorted({b for a in atts for b in a["blocked"]})
    if blocked:
        lines.append("blocked: " + "; ".join(short(b) for b in blocked)[:200])
    todo = sorted({x for a in atts for x in a.get("run_yourself", [])})
    if todo:
        lines.append("run yourself: " + " ; ".join(todo)[:200])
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
