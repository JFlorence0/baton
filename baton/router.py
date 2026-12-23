"""Choose a route for a task.

Order: refuse anything on the refuse list, then a route name at the start of the
task ("hard: ..."), then --route, then a cheap sorting call (with a backup).
"""
import json
import re

from . import tools
from .config import ConfigError, plan

SORT_PROMPT = """You sort coding tasks into routes. Do not use any tools. Reply with one JSON object only:
{{"route": "<best route>", "runner_up": "<next best route>", "sure": true or false,
 "sensitive": true or false, "refuse": true or false, "reason": "<under 15 words>"}}
- Pick the route whose description names this kind of work. If a description names it exactly
  (say, a rename), that route wins even if another could also do it.
- sure: false when two routes fit about equally well.
- sensitive: true when the task touches sync, auth or payments.
- refuse: true only when the task itself is a release to the App Store, Google Play, TestFlight,
  an OTA update, a deploy or production, or is to publish or upload files, apply migrations,
  post to social media or touch production data. Words like ship, release or launch on their own
  are normal work. Writing code for any of these is fine.

Routes:
{routes}

Task:
<<<
{task}
>>>"""


def refusal(task, cfg):
    """The first refuse rule the task matches, or None."""
    for rule in cfg["refuse"]:
        if re.search(rule["pattern"], task, re.I):
            return rule
    return None


def choose(task, cfg, route_flag=None, context=""):
    """Returns a dict: route, task (without any route prefix), reason, refuse (None or a rule)."""
    rule = refusal(task, cfg)
    if rule:
        return {"route": None, "task": task, "refuse": rule, "reason": f"looks like {rule['name']}", "sorted": False}

    m = re.match(r"\s*([a-z][\w-]*)\s*:\s*(.+)", task, re.S | re.I)
    if m and m.group(1).lower() in cfg["routes"]:
        return _picked(m.group(1).lower(), m.group(2).strip(), "named at the start of the task")

    if route_flag:
        if route_flag not in cfg["routes"]:
            raise ConfigError(f"no route called '{route_flag}'. Routes: {', '.join(cfg['routes'])}")
        return _picked(route_flag, task, "passed with --route")

    answer, who = sort(task + ("\n\n" + context if context else ""), cfg)
    return dict(decide(task, cfg, answer, who), sorted=True)


def sort(task, cfg):
    """Ask the sorter, then its backup. Returns (answer dict or None, who answered or why not)."""
    cheapest_first = sorted(cfg["routes"].items(), key=lambda item: item[1]["cost"])
    lines = [f"- {name}: {r['use_for']}" for name, r in cheapest_first]
    prompt = SORT_PROMPT.format(routes="\n".join(lines), task=task[:4000])
    problems = []
    for which in ("first", "backup"):
        p = plan(cfg["sorter"][which], cfg)
        try:
            text, problem = tools.ask(p, prompt, cfg)
        except tools.ToolMissing as e:
            text, problem = "", {"error": str(e)}
        answer = _json_in(text)
        if answer and answer.get("route") in cfg["routes"]:
            return answer, p["model"]
        why = "usage limit" if problem and "limit" in problem else (problem or {}).get("error", "unreadable answer")
        problems.append(f"{p['model']}: {why}")
    return None, "; ".join(problems)


def decide(task, cfg, answer, who):
    routes = cfg["routes"]
    sensitive = bool(re.search(r"\b(" + "|".join(map(re.escape, cfg["sensitive_words"])) + r")", task, re.I))
    if answer is None:
        if sensitive:
            return _picked(cfg["sensitive_route"], task, f"sorter unavailable ({who}); touches sync/auth/payments")
        return _picked(cfg["default_route"], task, f"sorter unavailable ({who}); using the cheaper default")

    if answer.get("refuse"):
        rule = {"name": "a production action", "command": "run it yourself"}
        return {"route": None, "task": task, "refuse": rule, "reason": f"{who}: {answer.get('reason', '')}"}

    best, other = answer["route"], answer.get("runner_up")
    reason = f"{who}: {answer.get('reason', '').strip()}"
    if answer.get("sure", True) or other not in routes or other == best:
        return _picked(best, task, reason)
    sensitive = sensitive or bool(answer.get("sensitive"))
    pick = max if sensitive else min
    chosen = pick((best, other), key=lambda name: routes[name]["cost"])
    side = "stronger (sync/auth/payments)" if sensitive else "cheaper"
    return _picked(chosen, task, f"{who} unsure between {best} and {other}, took the {side} one")


def _picked(route, task, reason):
    return {"route": route, "task": task, "reason": reason, "refuse": None, "sorted": False}


def _json_in(text):
    """The first {...} object in the text, or None."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
