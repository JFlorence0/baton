"""When a used-up plan can be tried again, for a chat that keeps going.

Everything here reads what the tools already said: the time in a limit's own message, or in their usage reports. Nothing starts
a model. When no time is known, those reports are looked at again every 30 minutes, and after five hours, the length of the
shorter window, the plan is simply tried.
"""
from datetime import datetime

from . import config, limits, runs, tools, usage

LOOK = 30 * 60       # seconds between looks while the time isn't known
LONGEST = 5 * 3600   # a limit with no known end is tried after this
MARGIN = 60          # seconds after a reset, so a clock that's a little off doesn't waste a try
CHOICES = ("first", "backup", "third")


def of_claude(att):
    """When Claude's used-up window resets, if this attempt said so."""
    windows = ((att.get("plan_usage") or {}).get("info") or {}).get("unifiedWindows") or {}
    full = [w["resetsAt"] for w in windows.values() if isinstance(w, dict) and isinstance(w.get("resetsAt"), (int, float)) and (w.get("utilization") or 0) >= 1]
    return max(full, default=None)


def report(tool, seen):
    """The tool's newest usage report, whoever got it, or None."""
    return usage.claude_report(seen.runs()) if tool == "claude" else usage.codex_report() if tool == "codex" else usage.grok_report()[0] if tool == "grok" else None


def full(found, now):
    """The resets of the windows this report calls used up, and that haven't reset since."""
    return [resets for used, resets in found["windows"].values() if round(used) >= 100 and resets > now]


def until(tool, hit, words, seen, att=None):
    """When this tool's plan is back, or None when nothing says."""
    known = of_claude(att or {})
    if not known:
        found = report(tool, seen)
        known = max(full(found, hit), default=None) if found and found["at"] >= hit - LONGEST else None
    return known or limits.moment(words, hit)


def room(tool, hit, seen, now):
    """Whether something newer than the limit says this plan has room again."""
    found = report(tool, seen)
    return bool(found) and found["at"] > hit + 2 and bool(found["windows"]) and not full(found, now)


def wait(out, now):
    """{'tools': {tool: {'hit', 'until'}}, 'look'} for plans that are out. out is {tool: (when it hit, when it's back or None)}."""
    return {"tools": {tool: {"hit": hit, "until": back} for tool, (hit, back) in out.items()}, "look": now + LOOK}


def of_run(run, seen, now):
    """What a run that stopped at a limit waits for."""
    s, out = run.state, {}
    for tool in s["out"]:
        said = next((x for x in reversed(s["limits"]) if x["tool"] == tool), {})
        att = next((a for a in reversed(s["attempts"]) if a["tool"] == tool and a.get("outcome") == "limit"), None)
        hit = said.get("at") or moment_of(said.get("time")) or now
        out[tool] = (hit, until(tool, hit, said.get("resets"), seen, att))
    for tool in s.get("too_busy", []):  # Grok, asked too often: not used up, and nothing says how long it lasts
        out.setdefault(tool, (now, now + LOOK - MARGIN))
    return wait(out or {"its plan": (now, None)}, now)


def moment_of(iso):
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def back(waits, seen, now):
    """The tool to try now, or None. Looks at the reports of the ones with no known time once every 30 minutes."""
    for tool, t in waits["tools"].items():
        if t["until"] and now >= t["until"] + MARGIN:
            return tool
    if now < waits["look"]:
        return None
    waits["look"] = now + LOOK
    for tool, t in waits["tools"].items():
        if not t["until"]:
            if now >= t["hit"] + LONGEST or room(tool, t["hit"], seen, now):
                return tool
            t["until"] = until(tool, t["hit"], None, seen)
    return None


def soonest(waits):
    """When it's worth trying: (the moment, whether a tool said so). Else the next look."""
    known = [t["until"] for t in waits["tools"].values() if t["until"]]
    return (min(known) + MARGIN, True) if known else (waits["look"], False)


def usable(cfg):
    """The tools this project's jobs can use here."""
    plans = [config.plan(route.get(key), cfg) for route in cfg["routes"].values() for key in CHOICES]
    return {p["tool"] for p in plans if p and not tools.missing(p["tool"])}


def choice(cfg, run, tool):
    """Which of the route's choices to carry on with now that this tool is back, or None for the one it was on."""
    s = run.state
    route = cfg["routes"].get(s["route"], {})
    if s["attempts"] and s["attempts"][-1]["tool"] == tool:
        return None
    return next((key for key in CHOICES if key in route and (config.plan(route[key], cfg) or {}).get("tool") == tool), None)
