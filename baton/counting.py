"""Every token baton's work used, with what the workers' own numbers leave out shown separately.

A worker's try has the tokens its tool gave for it. Claude's leave out compaction (summing up a long session to make
room) and helper agents, which are in its count for the whole session, so they're worked out from that (workers.py) and
kept as the try's "extra". Codex's own numbers have its compaction in them. The sorter's calls are in ~/.baton/sorter.jsonl, usage
checks in checks.jsonl, and the replies of the app's chat in the chats. A run from before baton kept all this, or with a
try that was cut off before its tool gave its totals, is marked as undercounted: it used more than it says.
"""
import json

from . import runs

NUMBERS = ("input", "cached", "output")
APART = (("compaction", "compaction (Claude)"), ("helpers", "helper agents (Claude)"), ("sorter", "sorter calls"), ("chat", "chat replies"), ("checks", "usage checks"))


def undercounted(run):
    """Why this run used more than its numbers say, or ""."""
    s = run.state
    if s.get("counted") != runs.COUNTED:
        return "it's from before baton counted compaction, helper agents and sorter calls"
    if any(a.get("outcome") and not a.get("counted") for a in s["attempts"]):
        return "a try was cut off before its tool gave its totals"
    return ""


def collect(chosen, project, everywhere, since=0):
    """{kind: {"n": how many, "unknown": how many gave no numbers, "input", "cached", "output"}}, with "workers" and every kind in APART."""
    rows = {kind: dict({k: 0 for k in NUMBERS}, n=0, unknown=0) for kind in ("workers", *(kind for kind, _ in APART))}

    def add(kind, tokens, n=1):
        rows[kind]["n"] += n
        if not isinstance(tokens, dict) or any(tokens.get(k) is None for k in NUMBERS):
            rows[kind]["unknown"] += 1
            return
        for k in NUMBERS:
            rows[kind][k] += tokens[k]

    for run in chosen:
        for a in run.state["attempts"]:
            add("workers", a["tokens"])
            for kind, tokens in (a.get("extra") or {}).items():
                if any(tokens.values()):
                    add(kind, tokens)
    for entry in entries("sorter", project, everywhere, since) + entries("checks", project, everywhere, since):
        add(entry["kind"], entry["tokens"])
    for reply in entries("chat", project, everywhere, since):
        add("chat", reply["tokens"])
        for kind, tokens in reply["extra"].items():
            if any(tokens.values()):
                add(kind, tokens)
    return rows


def entries(kind, project, everywhere, since=0):
    """The sorter's calls, the usage checks or the chat's replies: [{"kind", "at", "project", "tokens", "extra"}]."""
    if kind == "chat":
        found = [(r, c["project"]) for c in chats() for r in c.get("replies", [])]
        found = [{"kind": kind, "at": r["at"], "project": p, "tokens": {k: r.get(k) for k in NUMBERS}, "extra": r.get("extra") or {}} for r, p in found]
    else:
        found = [{"kind": kind, "at": r["at"], "project": r.get("project"), "tokens": r.get("tokens"), "extra": {}}
                 for r in (runs.sorter_calls() if kind == "sorter" else runs.checks())]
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


def of_run(run, short):
    """For `baton show`."""
    rows = {kind: {k: 0 for k in NUMBERS} for kind in ("workers", "compaction", "helpers", "sorter")}
    for a in run.state["attempts"]:
        for kind, tokens in (("workers", a["tokens"]), *(a.get("extra") or {}).items()):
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
