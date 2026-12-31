"""Every token baton's work used, with what the workers' own numbers leave out shown separately.

A worker's try has the tokens its tool gave for it. Claude's leave out compaction (summing up a long session to make
room) and helper agents, which are in its count for the whole session, so they're worked out from that (workers.py) and
kept as the try's "extra". Codex's own numbers have its compaction in them. The sorter's calls are in ~/.baton/sorter.jsonl, usage
checks in checks.jsonl, the reviews of finished jobs in the runs (reviewed.py), and the replies of the app's chat in the chats.
A run from before baton kept all this, or with a try or a review that was cut off before its tool gave its totals, is marked as
undercounted: it used more than it says.
"""
import json

from . import reviewed, runs

NUMBERS = ("input", "cached", "output")
APART = (("compaction", "compaction (Claude)"), ("helpers", "helper agents (Claude)"), ("reviews", "reviews"), ("sorter", "sorter calls"),
         ("chat", "chat replies"), ("checks", "usage checks"))
CAME_OF_IT = ("found", "fixed", "rejected", "open")


def undercounted(run):
    """Why this run used more than its numbers say, or ""."""
    s = run.state
    if s.get("counted") != runs.COUNTED:
        return "it's from before baton counted compaction, helper agents and sorter calls"
    if any(a.get("outcome") and not a.get("counted") for a in s["attempts"]):
        return "a try was cut off before its tool gave its totals"
    if any(r["low"] for r in reviewed.figures(s)):
        return "a review was cut off before its tool gave its totals"
    if any(c["low"] for c in reviewed.trial_calls(s) if c["kind"] == "sorter"):
        return "the shadow recommendation has incomplete token counts"
    return ""


def collect(chosen, project, everywhere, since=0):
    """{kind: {"n": how many, "unknown": how many gave no numbers, "input", "cached", "output"}}, with "workers" and every kind in APART."""
    chosen = {(run.state["project"], run.id): run for run in chosen}.values()
    rows = {kind: dict({k: 0 for k in NUMBERS}, n=0, unknown=0) for kind in ("workers", *(kind for kind, _ in APART))}

    def add(kind, tokens, low=False):
        rows[kind]["n"] += 1
        tokens = tokens if isinstance(tokens, dict) else {}
        rows[kind]["unknown"] += bool(low or any(tokens.get(k) is None for k in NUMBERS))
        for k in NUMBERS:
            rows[kind][k] += tokens.get(k) or 0

    for run in chosen:
        for a in run.state["attempts"]:
            add("workers", a["tokens"])
            for kind, tokens in (a.get("extra") or {}).items():
                if any(tokens.values()):
                    add(kind, tokens)
        for r in reviewed.figures(run.state):
            if r["called"]:
                add("reviews", r["tokens"], r["how"] == "judgment" and r["low"])
            for kind, tokens in r["extra"].items():
                if any(tokens.values()):
                    add(kind, tokens)
    calls = entries("sorter", project, everywhere, since, chosen=chosen) + entries("checks", project, everywhere, since)
    for entry in calls + entries("chat", project, everywhere, since):
        add(entry["kind"], entry["tokens"], entry.get("low"))
        for kind, tokens in entry["extra"].items():
            if any(tokens.values()):
                add(kind, tokens)
    return rows


def entries(kind, project, everywhere, since=0, *, chosen=None):
    """Read a source for stats and dashboard. Chats also contain separate review calls."""
    if kind == "chat":
        found = []
        for chat in chats():
            p = chat["project"]
            found.extend(dict(kind=kind, at=r["at"], project=p, tokens={k: r.get(k) for k in NUMBERS},
                              extra=r.get("extra") or {}, low=r.get("counted") is False) for r in chat.get("replies", []))
            found.extend(dict(call, project=p, extra={}) for call in reviewed.trial_calls(chat))
    else:
        found = [{"kind": kind, "at": r["at"], "project": r.get("project"), "tokens": r.get("tokens"), "extra": {}}
                 for r in (runs.sorter_calls() if kind == "sorter" else runs.checks())]
        if kind == "sorter":
            for run in runs.all_runs() if chosen is None else chosen:
                found.extend(dict(call, project=run.state["project"], extra={}) for call in reviewed.trial_calls(run.state)
                             if call["kind"] == "sorter")
    return [e for e in found if e["at"] >= since and (everywhere or e["project"] == str(project))]


def chats():
    found = []
    for path in (runs.home() / "chats").glob("*.json"):
        try:
            chat = json.loads(path.read_text())
            if isinstance(chat["project"], str) and isinstance(chat.get("replies", []), list):
                found.append(chat)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # damaged, as in the app
    return found


def lines(chosen, project, everywhere, short, since=0):
    """For `baton stats` and `baton usage`: what comes on top of the workers' own numbers, and everything together."""
    rows = collect(chosen, project, everywhere, since)
    if not any(row["n"] for row in rows.values()):
        return []

    def line(name, row, n=""):
        return f"  {name:26}{n:>6}{short(row['input']):>9}{short(row['cached']):>9}{short(row['output']):>9}"
    out = [f"{'all tokens':28}{'times':>6}{'input':>9}{'cached':>9}{'output':>9}", line("workers, as listed above", rows["workers"], rows["workers"]["n"])]
    out += [line("+ " + label, rows[kind], rows[kind]["n"]) + (f"   ({rows[kind]['unknown']} without numbers)" if rows[kind]["unknown"] else "") for kind, label in APART]
    out.append(line("= together", {k: sum(row[k] for row in rows.values()) for k in NUMBERS}))
    low = sum(bool(undercounted(r)) for r in chosen)
    if low:
        out.append(f"  undercounted: {low} of {len(chosen)} {'run' if len(chosen) == 1 else 'runs'}, so the real total is higher. They're from before baton counted "
                   "all this, or were cut off before their tool gave its totals")
    return out


def review_lines(chosen, short):
    """For `baton stats` and `baton usage`: the reviews of finished jobs, by the model asked for them, and what the fix turns after
    them used. [] when there were none."""
    rows, cut, files = {}, 0, 0
    for r in (r for run in chosen for r in reviewed.figures(run.state)):
        if r["how"] == "judgment":
            continue  # charged as a review, never counted as a finding-free job review
        row = rows.setdefault(r["model"], dict.fromkeys(("reviews", "nothing", *CAME_OF_IT, "skipped", "partly", *NUMBERS), 0))
        row["reviews"] += r["how"] == "reviewed"
        row["nothing"] += r["how"] == "reviewed" and not r["found"]
        row["skipped"] += r["how"] == "skipped"
        row["partly"] += bool(r["unseen"])
        for k in CAME_OF_IT:
            row[k] += r[k]
        for k in NUMBERS:
            row[k] += r["tokens"][k]
        cut += r["how"] == "cut off"
        files += r["unseen"]
    if not rows:
        return []
    out = [f"{'review by':18}{'reviews':>8}{'nothing found':>15}{'found':>7}{'fixed':>7}{'rejected':>10}{'open':>6}{'skipped':>9}{'partly seen':>13}"
           f"{'input':>8}{'cached':>8}{'output':>8}"]
    for model, row in sorted(rows.items()):
        out.append(f"{model:18}{row['reviews']:>8}{row['nothing']:>15}{row['found']:>7}{row['fixed']:>7}{row['rejected']:>10}{row['open']:>6}{row['skipped']:>9}"
                   f"{row['partly']:>13}{short(row['input']):>8}{short(row['cached']):>8}{short(row['output']):>8}")
    if files:
        out.append(f"  partly seen: the reviewer didn't see every changed file, {files} {'file' if files == 1 else 'files'} in all")
    if cut:
        out.append(f"  cut off before the end: {cut} {'review' if cut == 1 else 'reviews'}")
    fixes = [a["tokens"] for run in chosen for a in run.state["attempts"] if a.get("fixes")]
    if fixes:
        spent = " · ".join(f"{k} {short(sum(t[k] for t in fixes))}" for k in NUMBERS)
        out.append(f"  fix turns after a review: {len(fixes)} · {spent} (already in the workers' own numbers)")
    return out


def of_run(run, short):
    """For `baton show`."""
    rows = {kind: {k: 0 for k in NUMBERS} for kind in ("workers", "compaction", "helpers", "reviews", "sorter")}
    spent = [("workers", a) for a in run.state["attempts"]] + [("reviews", r) for r in reviewed.figures(run.state)]
    spent += [("sorter", c) for c in reviewed.trial_calls(run.state) if c["kind"] == "sorter"]
    for who, a in spent:
        for kind, tokens in ((who, a["tokens"]), *(a.get("extra") or {}).items()):
            for k in NUMBERS:
                rows[kind][k] += tokens[k]
    for entry in runs.sorter_calls():
        if entry.get("run") == run.id and isinstance(entry.get("tokens"), dict):
            for k in NUMBERS:
                rows["sorter"][k] += entry["tokens"][k]
    names = dict(APART, workers="workers")
    out = ["tokens (new input · re-read from cache · output):"]
    out += [f"  {names[kind]:24}{short(row['input'])} · {short(row['cached'])} · {short(row['output'])}" for kind, row in rows.items() if kind == "workers" or any(row.values())]
    why = undercounted(run)
    return out + ([f"  UNDERCOUNTED: {why}"] if why else [])
