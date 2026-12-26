"""Balancing: decided once, before a run starts. A route with balance "yes" starts on its backup when
the first choice's plan is running high and the backup's plan clearly has more room, or when the first
choice's plan has hit its limit and the backup's hasn't. "ask" stops before starting when the first
choice's plan is running high. "no" (the default) never balances.

Only the numbers the tools reported are used. A number baton doesn't have means the first choice.
"""
import time
from datetime import datetime

from . import config, runs, tools, usage
from .config import describe

WEEK = 7 * 86400
LABEL = {"five_hour": "5-hour", "seven_day": "weekly"}
NAME = {"claude": "Claude", "codex": "Codex", "grok": "Grok"}
EMPTY = "reset since last report, treated as empty"


def decide(cfg, route_name, project, no_balance=False, now=None):
    """Returns {'setting', 'start': 'first' or 'backup', 'hold', 'shifted', 'line', 'numbers', 'checks'}."""
    route = cfg["routes"][route_name]
    b = cfg["balance"]
    d = {"setting": route.get("balance", "no"), "start": "first", "hold": False, "shifted": False,
         "line": None, "numbers": {}, "checks": []}
    first, backup = config.plan(route["first"], cfg), config.plan(route["backup"], cfg)
    if no_balance:
        d["setting"], d["off"] = "off", "--no-balance was given for this run"
    elif not b["on"]:
        d["setting"], d["off"] = "off", "balance is turned off in the config"
    elif d["setting"] == "no":
        d["off"] = f"the {route_name} route doesn't balance; it switches only on a real limit"
    elif tools.missing(first["tool"]):
        d["off"] = f"{first['tool']} isn't available, so the backup starts anyway"
    if "off" in d:
        return d

    now = now or time.time()
    F, start_first = NAME[first["tool"]], f"so starting on {describe(first)}"
    mine = reading(first["tool"], cfg, project, now, d)
    # A usage check that Claude refused gives no number, but it does say the plan is out.
    refused = mine is None and d["setting"] == "yes" and any(c["outcome"] == "usage limit" for c in d["checks"])
    if mine is None and not refused:
        return said(d, f"balance: {F}'s usage is unknown ({d['numbers'][first['tool']]['why']}), {start_first}")
    out = [] if refused else used_up(first["tool"], mine, b, now)
    high = {} if refused else dict(running_high(mine, b, now), **{w: f"{LABEL[w]} is used up" for w in out})
    if not high and not refused:
        return said(d, f"balance: {F} {summary(mine, b, now)}: not running high, {start_first}")
    if out or refused:
        why = f"balance: {F} has hit its {' and '.join(LABEL[w] for w in out) + ' ' if out else ''}limit"
    else:
        why = f"balance: {F} " + " and ".join(high.values())
    if d["setting"] == "ask":
        resets = ", ".join(f"{LABEL[w]} at {when(mine['windows'][w][1])}" for w in high)
        d["hold"] = True
        return said(d, f"{why}. The {route_name} route can't switch models partway, so baton didn't start it. "
                       f"Start it anyway with --no-balance, or wait for {F}'s reset ({resets}).")
    if backup is None:
        return said(d, f"{why}, but this route has no backup, {start_first}")
    B = NAME[backup["tool"]]
    if backup["tool"] == first["tool"]:
        return said(d, f"{why}, but its backup uses the same plan, {start_first}")
    if tools.missing(backup["tool"]):
        return said(d, f"{why}, but {backup['tool']} isn't available here, {start_first}")
    theirs = reading(backup["tool"], cfg, project, now, d)
    if theirs is None:
        return said(d, f"{why}, but {B}'s usage is unknown ({d['numbers'][backup['tool']]['why']}), {start_first}")
    gaps = [w for w in LABEL if w not in theirs["windows"]]
    if gaps:
        return said(d, f"{why}, but {B}'s {' and '.join(LABEL[w] for w in gaps)} number is unknown, {start_first}")
    if out or refused:  # starting on a plan that is out only wastes a start, so any room on the backup will do
        gone = used_up(backup["tool"], theirs, b, now)
        if gone:
            return said(d, f"{why}, and {B} has hit its {' and '.join(LABEL[w] for w in gone)} limit too, {start_first}")
        d["start"], d["shifted"] = "backup", True
        return said(d, f"{why} and {B} still has room ({summary(theirs, b, now)}), so starting on {describe(backup)}")
    also = running_high(theirs, b, now)
    if also:
        return said(d, f"{why}, and {B} " + " and ".join(also.values()) + f": both are running high, {start_first}")
    short = [w for w in high if mine["windows"][w][0] - theirs["windows"][w][0] < b["more_room"]]
    if short:
        w = short[0]
        return said(d, f"{why}, but {B} {LABEL[w]} is {theirs['windows'][w][0]:.0f}% used, not {b['more_room']:.0f} "
                       f"points less, {start_first}")
    room = ", ".join(f"{LABEL[w]}: {EMPTY}" if w in theirs["reset"] else
                     f"{theirs['windows'][w][0]:.0f}%" if len(high) == 1 else f"{LABEL[w]} {theirs['windows'][w][0]:.0f}%"
                     for w in high)
    d["start"], d["shifted"] = "backup", True
    return said(d, f"{why}, {B} {room}, so starting on {describe(backup)}")


def said(d, line):
    d["line"] = line
    return d


def reading(tool, cfg, project, now, d):
    """This tool's numbers that still apply now, refreshing Claude's first if they're old.
    Saves what was read in d['numbers'] and returns it, or None when baton has no number."""
    if tool == "grok":
        d["numbers"][tool] = {"why": usage.GROK_UNBALANCED}
        return None
    b = cfg["balance"]
    report = usage.claude_report(runs.all_runs()) if tool == "claude" else usage.codex_report()
    if tool == "claude" and (report is None or now - report["at"] > b["claude_check_after_minutes"] * 60):
        check = tools.usage_check(config.plan(b["claude_check"], cfg), cfg)
        runs.log_check(dict(check, project=str(project)))
        d["checks"].append({k: check[k] for k in ("at", "model", "effort", "model_id", "tokens", "outcome")})
        fresh = usage.claude_report(runs.all_runs())
        if fresh and now - fresh["at"] <= b["claude_check_after_minutes"] * 60:
            report = fresh
        else:
            age = f"its last report is {span(now - report['at'])} old" if report else "it has never reported"
            d["numbers"][tool] = {"why": f"{age}, and the usage check got {check['outcome']}"}
            return None
    if report is None:
        d["numbers"][tool] = {"why": "no report yet"}
        return None
    # A window that has reset since the report has room: it counts as 0% used here (baton usage still says unknown).
    windows = {w: [u, r] if r > now else [0, None] for w, (u, r) in report["windows"].items()}
    reset = {w: list(v) for w, v in report["windows"].items() if v[1] <= now}
    d["numbers"][tool] = {"at": report["at"], "where": report["where"], "windows": windows, "reset": reset}
    if not windows:
        d["numbers"][tool]["why"] = "its report named no usage windows"
        return None
    return d["numbers"][tool]


def used_up(tool, report, b, now):
    """The windows this plan has nothing left in: at 100%, or the fullest one when a baton run hit the
    limit after this report (the last number before a limit can be 99%). A window that has reset since isn't."""
    full = [w for w, (used, _) in report["windows"].items() if w not in report["reset"] and round(used) >= 100]
    if full or not usage.limit_hit(tool, report, now):
        return full
    last = {**report["windows"], **report["reset"]}
    fullest = max(last, key=lambda w: last[w][0])
    return [fullest] if fullest not in report["reset"] and last[fullest][0] >= b["five_hour_high"] else []


def running_high(report, b, now):
    """The windows where this plan is running high: {window: why}."""
    high = {}
    if "five_hour" in report["windows"] and "five_hour" not in report["reset"]:
        used, resets = report["windows"]["five_hour"]
        if used >= b["five_hour_high"] and resets - now > b["ignore_five_hour_reset_within_minutes"] * 60:
            high["five_hour"] = f"5-hour is {used:.0f}% used"
    if "seven_day" in report["windows"] and "seven_day" not in report["reset"]:
        used, resets = report["windows"]["seven_day"]
        gone = WEEK - (resets - now)
        if gone >= b["weekly_ignore_first_hours"] * 3600:
            pace = 100 * gone / WEEK
            if used - pace >= b["weekly_ahead_of_pace"]:
                high["seven_day"] = f"weekly is {used:.0f}% used with {pace:.0f}% of the week gone"
    return high


def summary(report, b, now):
    parts = []
    for w, label in LABEL.items():
        if w not in report["windows"]:
            parts.append(f"{label} unknown")
            continue
        if w in report["reset"]:
            parts.append(f"{label}: {EMPTY}")
            continue
        used, resets = report["windows"][w]
        text = f"{label} {used:.0f}% used"
        if w == "five_hour" and used >= b["five_hour_high"]:
            text += f" but it resets in {span(resets - now)}"
        if w == "seven_day":
            gone = WEEK - (resets - now)
            text += (f" with {100 * gone / WEEK:.0f}% of the week gone" if gone >= b["weekly_ignore_first_hours"] * 3600
                     else " (pace ignored in a window's first day)")
        parts.append(text)
    return ", ".join(parts)


def span(seconds):
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return "under a minute"


def when(epoch):
    return datetime.fromtimestamp(epoch).strftime("%a %d %b %H:%M")


def numbers_lines(d, indent="  "):
    """The numbers behind a decision, for `baton show`."""
    out = []
    for tool, n in d.get("numbers", {}).items():
        if "at" not in n:
            out.append(f"{indent}{tool}: unknown ({n['why']})")
            continue
        reset = n.get("reset", {})
        parts = [f"{LABEL[w]} {reset[w][0]:.0f}% used but reset at {when(reset[w][1])}, so treated as empty" if w in reset
                 else f"{LABEL[w]} {u:.0f}% used, resets {when(r)}" for w, (u, r) in n["windows"].items()]
        out.append(f"{indent}{tool}: " + "; ".join(parts) + f" · reported {datetime.fromtimestamp(n['at']).strftime('%H:%M')} in {n['where']}")
    for c in d.get("checks", []):
        out.append(f"{indent}usage check: {c['model']} {c['effort']}, {c['outcome']}"
                   + (f", Claude Code reported {c['model_id']}" if c.get("model_id") else ""))
    return out
