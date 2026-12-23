"""Drive a run from attempt to attempt until it's done or needs you.

After each attempt:
  done            -> finished
  needs_decision  -> stop; `baton continue <id> "answer"` resumes the same session
  error           -> stop; ordinary errors never switch models
  limit           -> switch to the backup with the handoff (or stop, if the backup is 'stop'),
                     or, when both plans are out, save everything and show reset times
  checks_failed   -> retry in the same session; after failed_checks_before_escalate failures (2),
                     move up to the route's 'escalate' plan if it has one, otherwise stop.
"""
import os
import re

from . import config, prompts, runs, tools, workers
from .config import describe


def start(cfg, project, choice, plan_text="", balanced=None):
    key = startable(cfg, choice["route"])
    if balanced and balanced["start"] == "backup" and key == "first":
        key = "backup"  # balancing: decided once, here, and never again while the run lasts
    for other in runs.active_in(project):
        print(f"baton: note: run {other.id} ({other.state['route']}) is also active in this project; carrying on.")
    run = runs.Run.create(project, choice["task"], choice["route"], choice["reason"], plan_text)
    run.state["current"] = key
    if choice.get("notes"):
        run.state["refusal_check"] = choice["notes"]  # why a refuse match was let through, for `baton show`
    if balanced:
        run.state["balance"] = {k: v for k, v in balanced.items() if k != "hold"}
    route = cfg["routes"][run.state["route"]]
    return drive(run, cfg, prompts.worker(run, config.plan(route[key], cfg), cfg), resume=False)


def startable(cfg, name):
    """Which of the route's choices can run here: 'first', else 'backup' if its tool is installed.
    Raises ToolMissing, before any run exists, when neither can."""
    route = cfg["routes"][name]
    first, backup = config.plan(route["first"], cfg), config.plan(route["backup"], cfg)
    why = tools.missing(first["tool"])
    if not why:
        return "first"
    if backup and not tools.missing(backup["tool"]):
        print(f"baton: {first['tool']} isn't available, so using {describe(backup)} instead (no backup for this run).")
        return "backup"
    other = f"its backup {describe(backup)} can't run either" if backup else "its backup is 'stop'"
    raise tools.ToolMissing(f"can't run the {name} route: {describe(first)} needs {first['tool']} ({why}), and {other}.")


def resume(cfg, run, answer=None, switch=False):
    """Pick a stopped run back up: same session, the user's answer, or (switch) the other plan."""
    s = run.state
    route = cfg["routes"][s["route"]]
    stopped = s["status"]
    s["out"] = []  # plans may have reset since it stopped; a new limit will show up again if not
    s["failed_checks"].pop(s["current"], None)
    if switch:
        other = "first" if s["current"] == "backup" else "backup"
        before, target = config.plan(route[s["current"]], cfg), config.plan(route[other], cfg)
        if target is None:
            print(f"baton: the {s['route']} route never switches models (its backup is 'stop').")
            return 2
        print(f"baton: handing run {run.id} from {describe(before)} to {describe(target)}.")
        s["current"] = other
        why = f"it stopped before finishing ({stopped}) and the user asked baton to switch"
        return drive(run, cfg, prompts.takeover(run, target, cfg, describe(before), why), resume=False)
    if answer:
        return drive(run, cfg, prompts.answer(answer), resume=True)
    if stopped == "needs_decision":
        print(f"baton: run {run.id} is waiting for your decision:\n{s['decision']}")
        print(f'Answer with: baton continue {run.id} "your answer"')
        return 10
    print(f"baton: continuing run {run.id} ({stopped}) with {describe(config.plan(route[s['current']], cfg))}.")
    return drive(run, cfg, prompts.carry_on(f"it stopped: {stopped}"), resume=True)


def drive(run, cfg, prompt, resume):
    route = cfg["routes"][run.state["route"]]
    s = run.state
    s["status"], s["pid"] = "running", os.getpid()
    while True:
        key = s["current"]
        plan = config.plan(route[key], cfg)
        why = tools.missing(plan["tool"])
        if why:
            return finish(run, "error", f"{describe(plan)} can't run: {why}. Install it and run `baton continue`, "
                                        "or `baton continue --switch` to hand it to the other plan.")
        session = s["sessions"].get(key) if resume else None
        if resume and not session:  # nothing to resume: start fresh from the handoff instead
            prompt = prompts.takeover(run, plan, cfg, "An earlier attempt", "it ended before a session started") + "\n" + prompt
        try:
            att = workers.attempt(run, key, plan, prompt, session, cfg)
        except KeyboardInterrupt:
            return finish(run, "interrupted", "Stopped with Ctrl-C. `baton continue` picks it up.")
        if att.get("warning") and att["warning"] not in s["warnings"]:
            s["warnings"].append(att["warning"])
        outcome = att["outcome"]

        if outcome == "done":
            return finish(run, "done", "")
        if outcome == "needs_decision":
            s["decision"] = att["detail"]
            return finish(run, "needs_decision", att["detail"])
        if outcome == "error":
            return finish(run, "error", f"{describe(plan)} hit an ordinary error (not a usage limit): {att['detail']}. "
                                        "`baton continue` retries; `baton continue --switch` hands it to the other plan.")

        if outcome == "limit":
            hit = dict(att["limit"], tool=plan["tool"], model=plan["model"], run=run.id, time=runs.now())
            s["limits"].append(hit)
            runs.log_limit(hit)
            if plan["tool"] not in s["out"]:
                s["out"].append(plan["tool"])
            backup = config.plan(route["backup"], cfg)
            first_missing = tools.missing(config.plan(route["first"], cfg)["tool"])
            if key == "backup" and first_missing:  # started on the backup because the first choice can't run here
                return finish(run, "limit_stopped", f"{describe(plan)} hit its usage limit, and the first choice can't "
                                                    f"run here ({first_missing}). {reset_times(s)} `baton continue` resumes it.")
            first = config.plan(route["first"], cfg)
            if key == "backup" and (s.get("balance") or {}).get("shifted") and first["tool"] not in s["out"]:
                # balancing started it on the backup; the first choice was running high, not out
                print(f"baton: {plan['model']} hit its usage limit; handing over to {describe(first)}.")
                s["current"] = "first"
                prompt = prompts.takeover(run, first, cfg, describe(plan), "its usage limit ran out")
                resume = False
                continue
            if key == "backup" or (backup and backup["tool"] in s["out"]):
                return finish(run, "out_of_plans", "Both plans are out. " + reset_times(s))
            if backup is None:
                return finish(run, "limit_stopped",
                              f"{describe(plan)} hit its usage limit. This route doesn't switch models mid-task, "
                              f"so it stopped. {reset_times(s)} `baton continue` resumes it.")
            if key == "first" and tools.missing(backup["tool"]):
                return finish(run, "limit_stopped",
                              f"{describe(plan)} hit its usage limit, and the backup can't run: {backup['tool']} isn't "
                              f"available ({tools.missing(backup['tool'])}). {reset_times(s)} `baton continue` resumes it.")
            print(f"baton: {plan['model']} hit its usage limit; handing over to {describe(backup)}.")
            s["current"] = "backup"
            prompt = prompts.takeover(run, backup, cfg, describe(plan), "its usage limit ran out")
            resume = False
            continue

        # checks_failed
        fails = s["failed_checks"][key] = s["failed_checks"].get(key, 0) + 1
        if fails < cfg["failed_checks_before_escalate"]:
            print(f"baton: checks failed ({att['detail']}); retrying with {plan['model']}.")
            prompt, resume = prompts.retry(att), True
            continue
        up = config.plan(route["escalate"], cfg) if "escalate" in route and key != "escalate" else None
        if up and up["tool"] not in s["out"] and not tools.missing(up["tool"]):
            print(f"baton: checks failed {fails} times; moving up to {describe(up)}.")
            s["current"] = "escalate"
            prompt = prompts.takeover(run, up, cfg, describe(plan), f"its result failed the checks {fails} times ({att['detail']})")
            resume = False
            continue
        return finish(run, "checks_failed", f"Checks failed {fails} times with {describe(plan)}: {att['detail']}")


def finish(run, status, message):
    run.state["status"], run.state["message"] = status, message
    run.save()
    print(report(run))
    return {"done": 0, "needs_decision": 10}.get(status, 1)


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
    if not_run:
        lines.append("NOT run here, run these yourself: " + " ; ".join(not_run)[:300])
    already = sorted({x for a in atts for x in a.get("already_failing", [])})
    if already:
        lines.append("already failing before the run (not counted): " + "; ".join(already)[:200])
    blocked = sorted({b for a in atts for b in a["blocked"]})
    if blocked:
        lines.append("blocked: " + "; ".join(short(b) for b in blocked)[:200])
    todo = sorted({x for a in atts for x in a.get("run_yourself", [])})
    if todo:
        lines.append("run yourself: " + " ; ".join(todo)[:200])
    if s["message"]:
        lines.append(s["message"][:400])
    lines = "\n".join(lines).splitlines()[:9]
    answer = workers.answer_text(last["messages"][-1]) if last.get("messages") else ""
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
