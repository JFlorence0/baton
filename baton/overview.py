"""`baton status` and `baton stats`: read-only views over saved runs, and finding a run by id."""
import time
from collections import defaultdict
from datetime import datetime

from . import chatsize, counting, finding, runs


def status_of(run):
    s = run.state
    if s["status"] == "running" and not runs.at_work(s):
        return "interrupted"
    return s["status"]



def unfinished(project):
    """Runs in this project that `baton continue` can pick up, newest first."""
    return [r for r in reversed(runs.all_runs())
            if r.state["project"] == str(project) and status_of(r) not in ("done", "running") and not runs.gone(r.state)]


def find(run_id, project=None):
    """A run named by its full id or a prefix of 6 or more characters that only one run has, in this
    project (or any, with project None). Anything else is None, so `baton continue` reads it as
    your answer instead."""
    here = [r for r in runs.all_runs() if project is None or r.state["project"] == str(project)]
    exact = [r for r in here if r.id == run_id]
    if exact:
        return exact[0]
    matches = [r for r in here if len(run_id) >= 6 and r.id.startswith(run_id)]
    return matches[0] if len(matches) == 1 else None


def ago(seconds):
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "just now"


def status(project, everywhere=False):
    chosen = [r for r in runs.all_runs() if (everywhere or r.state["project"] == str(project)) and not runs.gone(r.state)][-8:]
    if not chosen:
        return "baton: no runs yet" + ("" if everywhere else " in this project") + "."
    lines = []
    for r in reversed(chosen):
        s = r.state
        models = "→".join(dict.fromkeys(a["model"] for a in s["attempts"])) or "-"
        lines.append(f"{r.id}  {status_of(r):15} {s['route']:10} {models:22} {ago(time.time() - datetime.fromisoformat(s['updated']).timestamp()):8}  {' '.join(s['task'].split())[:50]}")
    waiting = [r for r in chosen if status_of(r) == "needs_decision" and not r.state.get("dismissed")]
    if waiting:
        lines.append(f"waiting for you: {waiting[-1].id}: {waiting[-1].state['decision'].splitlines()[0][:90]}")
    return "\n".join(lines[:9])


def stats(project, everywhere=False, away_minutes=60):
    chats = chatsize.stats(project, everywhere, away_minutes)
    chosen = [r for r in runs.all_runs() if everywhere or r.state["project"] == str(project)]
    if not chosen:
        return "\n".join(["baton: no runs yet."] + counting.lines([], project, everywhere, short) + chats)
    by_route = defaultdict(lambda: defaultdict(int))
    by_tool = defaultdict(lambda: defaultdict(int))
    for r in chosen:
        s = r.state
        row = by_route[s["route"]]
        row["runs"] += 1
        row["done"] += status_of(r) == "done"
        row["backup"] += any(a["plan"] == "backup" for a in s["attempts"])
        row["third"] += any(a["plan"] == "third" for a in s["attempts"])
        row["moved up"] += any(a["plan"] == "escalate" for a in s["attempts"])
        row["limits"] += len(s["limits"])
        for a in s["attempts"]:
            t = by_tool[a["tool"]]
            t["attempts"] += 1
            t["limits"] += a["outcome"] == "limit"
            for k in ("input", "cached", "output"):
                t[k] += a["tokens"][k]
                row["tokens"] += a["tokens"][k] if k != "cached" else 0
    third = any(row["third"] for row in by_route.values())  # a column only for those who use one
    lines = [f"{'route':12}{'runs':>5}{'done':>6}{'limits':>8}{'backup':>8}" + (f"{'third':>7}" if third else "") + f"{'moved up':>10}{'tokens':>10}"]
    for name, row in sorted(by_route.items()):
        lines.append(f"{name:12}{row['runs']:>5}{row['done']:>6}{row['limits']:>8}{row['backup']:>8}"
                     + (f"{row['third']:>7}" if third else "") + f"{row['moved up']:>10}{short(row['tokens']):>10}")
    lines.append(f"{'tool':12}{'tries':>5}{'limits':>14}{'input':>8}{'cached':>10}{'output':>10}")
    for name, t in sorted(by_tool.items()):
        lines.append(f"{name:12}{t['attempts']:>5}{t['limits']:>14}{short(t['input']):>8}{short(t['cached']):>10}{short(t['output']):>10}")
    return "\n".join(lines + counting.review_lines(chosen, short) + counting.lines(chosen, project, everywhere, short) + finding.compare(chosen) + chats)


def short(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(n)
