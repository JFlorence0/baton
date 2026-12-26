"""Plan usage left, exactly as each tool last reported it. Nothing here estimates, logs in or uses the network.

Claude Code reports usage in its stream events (`rate_limit_event`, under `unifiedWindows`), so the
only Claude numbers are the ones its workers printed during baton runs. Codex writes `rate_limits`
into its own session files (~/.codex/sessions/**/rollout-*.jsonl); baton reads only those lines,
from the end of the newest few files, and never Codex's login file. Grok can't report its plan usage, so
baton only knows when a run hit its limit, and that a later Grok run that finished means it has room again.
"""
import glob
import json
import os
import time
from datetime import datetime

from . import runs
from .overview import ago, short, status_of

WINDOWS = (("five_hour", "5-hour"), ("seven_day", "weekly"))
CODEX_WINDOWS = {300: "five_hour", 10080: "seven_day"}  # Codex names windows by their length in minutes
GROK_UNKNOWN = "Grok can't report its plan usage"
NEWEST_FILES = 5
TAIL_BYTES = 4 * 1024 * 1024


def claude_report(all_runs):
    """The newest usage report Claude Code printed, in a worker or a usage check:
    {'at', 'where', 'windows': {name: (used %, resets)}}."""
    best = None
    for run in all_runs:
        for att in run.state["attempts"]:
            seen = att.get("plan_usage")
            if seen and (best is None or seen["at"] > best["at"]):
                best = dict(seen, where=f"run {run.id}")
    for check in runs.checks():
        seen = check.get("plan_usage")
        if isinstance(seen, dict) and _number(seen.get("at")) and (best is None or seen["at"] > best["at"]):
            best = dict(seen, where=f"a usage check ({check.get('model')})")
    if not best:
        return None
    windows = {}
    for name, _ in WINDOWS:
        w = ((best.get("info") or {}).get("unifiedWindows") or {}).get(name) or {}
        if _number(w.get("utilization")) and _number(w.get("resetsAt")):
            windows[name] = (w["utilization"] * 100, w["resetsAt"])
    return {"at": best["at"], "where": best["where"], "windows": windows}


def codex_report():
    """The newest `rate_limits` line with numbers in it in Codex's own session files, read from the end of
    each file. When a plan runs out, Codex ends with a line whose windows are all empty: that one says
    nothing new, so it never hides the numbers before it."""
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    files = glob.glob(os.path.join(home, "sessions", "*", "*", "*", "rollout-*.jsonl"))
    newest = sorted(files, key=_mtime, reverse=True)[:NEWEST_FILES]
    best = None
    for path in newest:
        found = _last_rate_limits(path)
        if found and (best is None or (bool(found["windows"]), found["at"]) > (bool(best["windows"]), best["at"])):
            best = found
    return best


def limit_hit(tool, report, now):
    """The usage limit this tool hit in a baton run, while no newer report has replaced it, else None.
    One older than the longest window is over."""
    hit = runs.last_limit(tool)
    if not hit or hit["at"] < now - 7 * 86400:
        return None
    # The limit is logged in whole seconds, so it can look up to a second older than the report just before it.
    return hit if not report or hit["at"] + 1 >= report["at"] else None


def grok_limit_hit(all_runs, now):
    """The usage limit Grok hit in a baton run, until a Grok worker finishes a turn after it, else None."""
    hit = limit_hit("grok", None, now)
    worked = max((a.get("finished") or 0 for r in all_runs for a in r.state["attempts"] if a["tool"] == "grok"), default=0)
    return hit if hit and worked < hit["at"] else None


def shows_grok(all_runs, cfg):
    """Grok appears only for people who use it: a route in this config names it, or a run has used it."""
    plans = [str(r.get(key) or "") for r in ((cfg or {}).get("routes") or {}).values() for key in ("first", "backup", "third", "escalate")]
    return any(p.startswith("grok-") for p in plans) or any(a["tool"] == "grok" for r in all_runs for a in r.state["attempts"])


def _last_rate_limits(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            tail = f.read()
    except OSError:
        return None
    empty = None  # the newest line without numbers, used only when no line has any
    for raw in reversed(tail.splitlines()):
        if b'"rate_limits"' not in raw:
            continue
        try:
            line = json.loads(raw)
            limits = line["payload"]["rate_limits"]
            at = datetime.fromisoformat(line["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # a cut-off first line, or a shape this version doesn't know
        if not isinstance(limits, dict):
            continue
        windows = {}
        for key in ("primary", "secondary"):
            w = limits.get(key) or {}
            name = CODEX_WINDOWS.get(w.get("window_minutes"))
            resets = w.get("resets_at")
            if resets is None and _number(w.get("resets_in_seconds")):
                resets = at + w["resets_in_seconds"]  # older Codex versions said "in N seconds" from the report
            if name and _number(w.get("used_percent")) and _number(resets):
                windows[name] = (w["used_percent"], resets)
        found = {"at": at, "where": "Codex's session files", "windows": windows}
        if windows:
            return found
        empty = empty or found
    return empty


def lines(all_runs, now=None, cfg=None):
    """Two lines, one per tool, and one for Grok if it's used. A window whose reset time has passed is unknown: the old number no longer applies."""
    now = now or time.time()
    out = []
    for tool, report in (("claude", claude_report(all_runs)), ("codex", codex_report())):
        hit = limit_hit(tool, report, now)
        hit = f" · hit its usage limit {_when(hit['at'])}" + (f" (resets {hit['resets']})" if hit["resets"] else "") if hit else ""
        if not report:
            out.append(f"  {tool:7}unknown: no report yet" + (" (Claude reports it only while baton runs it)" if tool == "claude" else "") + hit)
            continue
        parts = []
        for name, label in WINDOWS:
            if name not in report["windows"]:
                parts.append(f"{label}: unknown")
                continue
            used, resets = report["windows"][name]
            if resets <= now:
                parts.append(f"{label}: unknown (it was {used:.0f}% used, but that window reset at {_when(resets)})")
            else:
                parts.append(f"{label}: {max(0, 100 - used):.0f}% left ({used:.0f}% used)"
                             + (", LIMIT HIT" if round(used) >= 100 else "") + f", resets {_when(resets)}")
        out.append(f"  {tool:7}" + " · ".join(parts) + f" · reported {ago(now - report['at'])} in {report['where']}" + hit)
    if shows_grok(all_runs, cfg):
        hit = grok_limit_hit(all_runs, now)
        out.append(f"  {'grok':7}unknown: {GROK_UNKNOWN} (run /usage inside grok to see it)"
                   + (f" · hit its usage limit {_when(hit['at'])}" if hit else ""))
    return out


def _when(epoch):
    return datetime.fromtimestamp(epoch).strftime("%a %d %b %H:%M")


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0



FAILED = ("error", "not_finished", "checks_failed", "out_of_plans", "limit_stopped", "interrupted")


def view(project, everywhere=False, days=7, now=None, cfg=None):
    """`baton usage`: plan usage left, the runs in the period, and the last 10 runs. Read-only."""
    now = now or time.time()
    every = runs.all_runs()
    scope = [r for r in every if everywhere or r.state["project"] == str(project)]
    where = "all projects" if everywhere else "this project"
    out = ["Plan usage left, as each tool last reported it (baton never estimates):"] + lines(every, now, cfg)

    period = [r for r in scope if r.state.get("created", 0) >= now - days * 86400]
    out += ["", f"Runs in the last {days} day{'s' if days != 1 else ''} ({where}): {len(period)}"]
    if period:
        rows, handoffs, moves_up = {}, 0, 0
        for r in period:
            for a in r.state["attempts"]:
                row = rows.setdefault((a["tool"], ran_as(a)), {"runs": set(), "tries": 0, "input": 0, "cached": 0, "output": 0})
                row["runs"].add(r.id)
                row["tries"] += 1
                for k in ("input", "cached", "output"):
                    row[k] += a["tokens"][k]
            h, m = changes(r.state["attempts"])
            handoffs, moves_up = handoffs + h, moves_up + m
        out.append(f"  {'tool':7}{'model that ran':24}{'runs':>5}{'tries':>6}{'input':>9}{'cached':>9}{'output':>9}")
        for (tool, model), row in sorted(rows.items()):
            out.append(f"  {tool:7}{model:24}{len(row['runs']):>5}{row['tries']:>6}"
                       f"{short(row['input']):>9}{short(row['cached']):>9}{short(row['output']):>9}")
        ended = [status_of(r) for r in period]
        failed = {s: ended.count(s) for s in FAILED if s in ended}
        detail = f" ({', '.join(f'{s} {n}' for s, n in failed.items())})" if failed else ""
        shifted = [r for r in period if (r.state.get("balance") or {}).get("shifted")]
        out.append(f"  handoffs {handoffs} · moves up {moves_up} · failures {sum(failed.values())}{detail}"
                   f" · waiting for you {ended.count('needs_decision')} · started on the backup by balancing {len(shifted)}")
        for r in shifted:
            line = r.state["balance"]["line"].replace("balance: ", "", 1)
            out.append(f"    {r.id}  {r.state['route']}: {line}")
    made = [c for c in runs.checks() if c["at"] >= now - days * 86400 and (everywhere or c.get("project") == str(project))]
    if made:
        tokens = {k: sum((c.get("tokens") or {}).get(k, 0) for c in made) for k in ("input", "cached", "output")}
        models = ", ".join(sorted({f"{c.get('model')} {c.get('effort')}" for c in made}))
        got = sum(1 for c in made if c.get("plan_usage"))
        out.append(f"  usage checks (tiny Claude calls to refresh its numbers before balancing): {len(made)} ({models}), "
                   f"{got} got a report · input {short(tokens['input'])} · cached {short(tokens['cached'])} · output {short(tokens['output'])}")

    last = scope[-10:]
    out += ["", f"Last {len(last)} run{'s' if len(last) != 1 else ''} ({where}; `baton show <id>` for the evidence):"
                if last else f"No runs yet ({where})."]
    for r in reversed(last):
        s = r.state
        when = datetime.fromtimestamp(s.get("created", 0)).strftime("%m-%d %H:%M")
        task = " ".join(s["task"].split())
        task = task[:29] + "…" if len(task) > 30 else task
        model = ran_as(s["attempts"][-1]) if s["attempts"] else "-"
        out.append(f"  {when}  {task:30}  {s['route']:10} {model:22} {tests_result(r):18} {status_of(r):15} {r.id}")
    return "\n".join(out)


def changes(atts):
    """(handoffs, moves up) in one run: each time the next attempt is on a different plan."""
    handoffs = moves_up = 0
    for before, a in zip(atts, atts[1:]):
        if a["plan"] != before["plan"]:
            moves_up += a["plan"] == "escalate"
            handoffs += a["plan"] != "escalate"
    return handoffs, moves_up


def ran_as(att):
    """The model the tool itself reported; the requested name with '?' when the tool reported none."""
    return att.get("model_id") or f"{att['model']}?"


def tests_result(run):
    ran = [t for t in run.tests() if not t.get("blocked")]
    result = ("FAILED" if ran[-1]["failed"] else "passed") if ran else "none run"
    missing = run.not_run()
    return result + (f", {len(missing)} not run" if missing else "")

