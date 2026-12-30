"""Invented data for the dashboard: a recipe app and a meal planner, no real runs. Used for the README
screenshot and to check the page by eye: `python3 tests/fakes/dashboard_sample.py out.html`."""
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from baton import dashboard  # noqa: E402

DAY, HOUR = 86400, 3600
PROJECT, OTHER = "/Users/you/recipes", "/Users/you/meal-planner"
ROUTES = {  # route: (first, backup, how often)
    "feature": (("claude", "claude-sonnet-5-6"), ("codex", "gpt-6.2-sol"), 9),
    "small":   (("codex", "gpt-6.2-sol"), ("claude", "claude-sonnet-5-6"), 8),
    "bulk":    (("codex", "gpt-6-luna"), ("claude", "claude-haiku-5-5"), 4),
    "hard":    (("claude", "claude-opus-5-6"), ("codex", "gpt-6.3-astra"), 3),
    "docs":    (("claude", "claude-sonnet-5-6"), ("codex", "gpt-6.2-sol"), 2),
}
TASKS = {
    "feature": ["add a share button to recipes", "let people scale a recipe to any number of servings",
                "show cooking time on each recipe card", "add a print view for the shopping list"],
    "small":   ["fix the servings rounding on the recipe screen", "add tests for the unit converter",
                "make the empty shopping list say what to do next", "fix the typo in the timer label"],
    "bulk":    ["rename Ingredient to Item in the shopping list", "swap old icon names for the new set"],
    "hard":    ["shopping list sync skips items added offline", "sign in with a magic link"],
    "docs":    ["write the README section on importing recipes"],
}


def sample(now=None):
    now = now or time.time()
    rnd = random.Random(7)
    runs = []
    for i in range(46):
        route = rnd.choices(list(ROUTES), weights=[r[2] for r in ROUTES.values()])[0]
        first, backup, _ = ROUTES[route]
        created = now - rnd.random() ** 1.6 * 29 * DAY
        task = rnd.choice(TASKS[route])
        roll = rnd.random()
        status, attempts, handoffs, moves, shifted = "done", [("first",) + first], 0, 0, False
        if roll < 0.08:
            attempts.append(("backup",) + backup); handoffs = 1  # the first plan ran out midway
        elif roll < 0.13 and route == "feature":
            attempts.append(("escalate", "claude", "claude-opus-5-6")); moves = 1
        elif roll < 0.20 and route in ("feature", "small", "bulk"):
            attempts = [("backup",) + backup]; shifted = True
        elif roll < 0.25:
            status = "checks_failed"
        elif roll < 0.28:
            status = "needs_decision"
        project = OTHER if rnd.random() < 0.25 else PROJECT
        tests = "none run" if route in ("docs", "bulk") else "FAILED" if status == "checks_failed" else "passed"
        rid = time.strftime("%Y%m%d-%H%M%S-", time.localtime(created)) + f"{rnd.randrange(16 ** 4):04x}"
        atts = [{"plan": p, "tool": t, "model": m,
                 "tokens": {"input": rnd.randint(8, 60) * 1000, "cached": rnd.randint(80, 900) * 1000, "output": rnd.randint(2, 18) * 1000}}
                for p, t, m in attempts]
        for a in atts:
            long = a["tool"] == "claude" and rnd.random() < 0.3
            none = {"input": 0, "cached": 0, "output": 0}
            a["extra"] = {"compaction": {"input": 2000, "cached": 160000, "output": 3000} if long else none, "helpers": none} if a["tool"] == "claude" else {}
            a["fixes"] = False
        reviews = []
        if status == "done" and route in ("feature", "hard"):  # reviewed by the other company, with a fix turn when it found something
            found, by = i % 3, "sonnet" if atts[-1]["tool"] == "codex" else "gpt-6.2-sol"
            reviews = [{"found": found, "fixed": min(found, 1), "rejected": max(0, found - 1), "open": 0, "dropped": 0, "unseen": int(i % 7 == 0),
                        "model": by, "how": "reviewed", "called": True, "low": False, "extra": {},
                        "tokens": {"input": 9000 + 500 * found, "cached": 60000, "output": 900 + 300 * found}}]
            if found:
                atts.append(dict(atts[-1], fixes=True, tokens={"input": 6000, "cached": 120000, "output": 1500}, extra={}))
        names = {"claude-sonnet-5-6": "sonnet", "claude-haiku-5-5": "haiku"}
        line = (f"balance: {first[0].title()} 5-hour is {rnd.randint(76, 92)}% used, {backup[0].title()} {rnd.randint(10, 40)}%, "
                f"so starting on {names.get(backup[1], backup[1])} medium ({backup[0]})") if shifted else ""
        answer = {"done": "Done. " + task[0].upper() + task[1:] + ", with a test for it.",
                  "checks_failed": "The new test still fails on fractions like 1/3 cup.",
                  "needs_decision": "Should a shared recipe include the cook's private notes?"}[status]
        runs.append({"id": rid, "project": project, "created": created, "task": task, "route": route, "status": status,
                     "dismissed": False, "gone": False, "low": created < now - 20 * DAY, "attempts": atts, "reviews": reviews, "handoffs": handoffs, "moves_up": moves, "shifted": shifted, "balance_line": line,
                     "tests": tests, "answer": answer, "proof": proof(rid, route, status, task, atts, project, tests, line, answer)})
    runs.sort(key=lambda r: r["created"])
    checks = [{"at": now - d * DAY, "project": PROJECT, "model": "haiku", "effort": "low",
               "tokens": {"input": 3500, "cached": 650, "output": 4}, "got": True} for d in (0.2, 1.4, 3.1, 6.5, 12)]
    return {
        "built_at": now, "project": PROJECT, "home": "~/.baton",
        "thresholds": {"five_hour_high": 75, "weekly_ahead_of_pace": 15, "weekly_ignore_first_hours": 24},
        "plans": [  # one red bar (and running high), one orange (not running high), one green, one unknown
            {"tool": "claude", "name": "Claude", "why": "no report yet (Claude reports it only while baton runs it)",
             "report": {"at": now - 14 * 60, "where": "run 20261222-161204-a1b2",
                        "windows": {"five_hour": window(91, now + 2 * HOUR + 10 * 60), "seven_day": window(64, now + 3 * DAY + 5 * HOUR)}}},
            {"tool": "codex", "name": "Codex", "why": "no report yet",
             "report": {"at": now - 6 * HOUR, "where": "Codex's session files",
                        "windows": {"five_hour": window(12, now - 40 * 60), "seven_day": window(22, now + 5 * DAY + 2 * HOUR)}}},
        ],
        "runs": runs, "checks": checks,
        "calls": [{"kind": kind, "at": now - d * DAY / 2, "project": PROJECT, "extra": {},
                   "tokens": {"input": 900, "cached": 6000, "output": 60} if kind == "sorter" else {"input": 6000, "cached": 70000, "output": 700}}
                  for d in range(1, 30) for kind in ("sorter", "chat")],
    }


def window(used, resets):
    cfg = json.loads((Path(__file__).resolve().parents[2] / "baton.example.json").read_text())
    return [used, resets, dashboard.level(used, cfg)]


def proof(rid, route, status, task, atts, project, tests, line, answer):
    rows = [f"run {rid} · {route} · {status}", "mismatches: none", f"project: {project}", f"task: {task}",
            f"route: {route}, because named at the start of the task"]
    rows += [f"balance (yes): SHIFTED to the backup", f"  {line}"] if line else ["balance (yes): stayed on the first choice"]
    rows.append("attempts:")
    for n, a in enumerate(atts, 1):
        rows += [f"  {n}. {a['plan']:8} asked for {a['model']} ({a['tool']}); {'Claude Code' if a['tool'] == 'claude' else 'Codex'} reported {a['model']}",
                 f"     session 0000-{n} · {'done' if n == len(atts) else 'limit'}"]
    rows += ["files touched (from the workers' own events):", "  src/recipes/RecipeScreen.tsx",
             "test runs (from the workers' own events, oldest first):",
             "  none" if tests == "none run" else f"  {'FAILED  ' if tests == 'FAILED' else 'passed  '}npx vitest run src/recipes",
             "final answer:", f"  {answer}"]
    return "\n".join(rows)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "dashboard-sample.html")
    out.write_text(dashboard.render(sample()))
    print(out)
