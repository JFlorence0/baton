"""`baton dashboard`: one HTML page from the same data as `baton usage` and `baton show`. Changes no run:
no server, no worker, no model call. The page is saved in ~/.baton (600) and opened in the browser."""
import base64
import hashlib
import json
import os
import re
import time
import webbrowser
from pathlib import Path

from . import config, counting, proof, reviewed, runs, usage
from .config import ConfigError
from .overview import status_of
from .workers import answer_text

TEMPLATE = Path(__file__).with_name("dashboard.html")
DAYS = 30  # the longest period the page offers


def build(project, cfg, now=None):
    """Write ~/.baton/dashboard.html and return its path."""
    usage.refresh_grok(runs.all_runs(), cfg)
    page = render(collect(project, cfg, now))
    path = runs.home() / "dashboard.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(page)
    os.chmod(path, 0o600)  # an older copy may have been made with other permissions
    return path


def open_in_browser(path):
    return webbrowser.open(path.resolve().as_uri())


def collect(project, cfg, now=None):
    """Everything the page shows, read the same way `baton usage` and `baton show` read it."""
    now = now or time.time()
    every = runs.all_runs()
    plans = plan_cards(every, cfg, now)
    configs = {}
    found = []
    for r in every:
        s = r.state
        if s.get("created", 0) < now - DAYS * 86400:
            continue
        atts = s["attempts"]
        handoffs, moves_up = usage.changes(atts)
        balance = s.get("balance") or {}
        gone = runs.gone(s)  # a deleted chat's run: it counts, with none of its text
        found.append({
            "id": r.id, "project": s["project"], "created": s.get("created", 0), "task": runs.task_of(s), "route": s["route"], "gone": gone,
            "status": status_of(r), "dismissed": bool(s.get("dismissed")), "handoffs": handoffs, "moves_up": moves_up,
            "shifted": bool(balance.get("shifted")), "balance_line": runs.GONE if gone else (balance.get("line") or "").replace("balance: ", "", 1),
            "attempts": [{"tool": a["tool"], "model": usage.ran_as(a), "plan": a["plan"],
                          "tokens": {k: a["tokens"][k] for k in ("input", "cached", "output")}, "extra": a.get("extra") or {},
                          "fixes": bool(a.get("fixes"))} for a in atts],
            "reviews": reviewed.figures(s), "low": bool(counting.undercounted(r)),
            "tests": usage.tests_result(r),
            "answer": answer_text(atts[-1]["messages"][-1]) if not gone and atts and atts[-1]["messages"] else "",
            "proof": proof.show(r, _config_for(s["project"], cfg, configs)),
        })
    checks = [{"at": c["at"], "project": c.get("project"), "model": c.get("model"), "effort": c.get("effort"),
               "tokens": {k: (c.get("tokens") or {}).get(k, 0) for k in ("input", "cached", "output")},
               "got": bool(c.get("plan_usage"))}
              for c in runs.checks() if c["at"] >= now - DAYS * 86400]
    calls = [{k: e[k] for k in ("kind", "at", "project", "tokens", "extra")}
             for kind in ("sorter", "chat") for e in counting.entries(kind, project, True, now - DAYS * 86400)]
    home = str(runs.home())
    return {"built_at": now, "project": str(project), "home": home.replace(str(Path.home()), "~", 1),
            "thresholds": thresholds(cfg),
            "plans": plans, "runs": found, "checks": checks, "calls": calls}


def plan_cards(every, cfg, now):
    """Each plan's usage as its tool last reported it. Grok's is the last one saved: this asks nobody."""
    reports = [("claude", "Claude", usage.claude_report(every), "no report yet (Claude reports it only while baton runs it)"),
               ("codex", "Codex", usage.codex_report(), "no report yet")]
    if usage.shows_grok(every, cfg):
        reports.append(("grok", "Grok", *usage.grok_report()))
    return [{"tool": tool, "name": name, "why": why,
             "hit": usage.grok_limit_hit(every, now) if tool == "grok" else usage.limit_hit(tool, report, now),
             "report": report and {"at": report["at"], "where": report["where"],
                                   "windows": {k: [used, resets, level(used, cfg)] for k, (used, resets) in report["windows"].items()}}}
            for tool, name, report, why in reports]


def thresholds(cfg):
    return {k: cfg["balance"][k] for k in ("five_hour_high", "weekly_ahead_of_pace", "weekly_ignore_first_hours")}


def level(used, cfg):
    """The bar's color, judged on the whole percent the page shows (rounded like `baton usage`), so a
    bar that says 60% is never green: green below dashboard_orange_from, red from dashboard_red_from."""
    shown = int(f"{used:.0f}")
    return "red" if shown >= cfg["dashboard_red_from"] else "orange" if shown >= cfg["dashboard_orange_from"] else "green"


def _config_for(project, cfg, cache):
    """The run's own project config, as `baton show` uses; this one if that config is gone or broken."""
    if project not in cache:
        try:
            cache[project] = config.load(project)
        except ConfigError:
            cache[project] = cfg
    return cache[project]


def render(data):
    """The page for this data. Run text goes in as JSON with <, > and & escaped, inside a script tag the
    browser never runs; the page's own script is the only one allowed (by its hash) and loads nothing."""
    page = TEMPLATE.read_text()
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    page = page.replace("__SCRIPT_HASH__", script_hash(script), 1)
    return page.replace("__DATA__", embed(data), 1)


def script_hash(script):
    return "sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()


def embed(data):
    text = json.dumps(data, ensure_ascii=False)
    for raw, safe in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(raw, safe)
    return text
