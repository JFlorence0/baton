"""What the copy icon in `baton app` copies: a whole job, plan or old report as Markdown, to paste into another AI.

It's made from what is saved, so nothing that is folded away or shortened on the page is missing, and no model is asked. Baton's own
run ids and log paths are left out, and your home folder is ~. What the worker wrote is otherwise kept as it wrote it. (A chat
reply isn't made here: the page has its words already, and copies exactly those.)
"""
import re
import time
from pathlib import Path

from . import balance, card, reviewed

STATES = {"done": "✓ Done", "check": "⚠︎ Done, check a test", "unfinished": "✕ Not finished", "working": "Still working", "waiting": "Waiting for you", "stopped": "■ Stopped"}
REPORTS = {"done": "✓ Done", "needs_decision": "Waiting for you", "not_finished": "✕ Not finished", "checks_failed": "✕ Checks failed"}  # the rest: stopped
MARKS = {"done": "✓", "failed": "✕", "open": "○", "now": "○"}
OURS = re.compile(r"^(?:log: .*|to follow it: baton run .*|… \d+ more lines in .*)\n?", re.M)  # lines of baton's own report that only lead to its files


def job(run, shown):
    """A job as it stands. shown is its card, as the page gets it."""
    s, on = run.state, shown["state"] == "working"
    full, found = card.full(run), card.files(run)
    blocks = [f"# {STATES[shown['state']]}: {shown['title'] or first_line(s['task'])}", shown["summary"], reason(run, shown["reason"]),
              "\n".join(x for x in (f"- Model: {capital(shown['model'])}" if shown["model"] else "", f"- Time: {timed(shown, on)}") if x)]
    if on and shown["doing"]:
        blocks.append(f"Now: {shown['doing']}")
    blocks += [tasks(shown["tasks"]), files(found["files"], found["totals"], on), tests(shown["tests"], shown["state"], full["failing_before"], on),
               *review(shown["review"], full["review"]), section("Decided for you", [f"- {x}" for x in shown["decided"]]), section("For you", [f"- {x}" for x in shown["for_you"]])]
    blocks.append(section("Later tests", [
        f"- {'User-reported' if row['source'] == 'user' else 'Baton-observed'} {row['outcome']} · {row['command'] or row['targets'][0]}"
        + (f" ({row['reason']})" if row.get("reason") else "") for row in shown.get("test_history", [])]))
    asked = [(card.plain_question(a["asked"]), a["answer"]) for a in s.get("answers", [])]
    if shown["question"]:
        asked.append((shown["question"], ""))
    blocks += [f"## It asked\n\n{q}" + (f"\n\n**Your answer:** {a}" if a else "") for q, a in asked if q]
    said = [a for a in full["answers"] if card.plain_question(a["text"]) not in [q for q, _ in asked]]  # a question isn't said twice
    for n, a in enumerate(said, 1):
        last = n == len(said)
        title = "Its latest message" if on and last else "The plan" if s.get("plan_only") and shown["state"] == "done" and last else \
            "The worker's full answer" if len(said) == 1 else f"The worker's full answer {n} of {len(said)} ({capital(a['by'])})"
        blocks.append(f"## {title}\n\n{a['text']}")
    return clean(blocks)


def starting(m):
    """A job that baton is still choosing a route for, from the chat's message about it."""
    return clean([f"# Still working: {first_line(m['task'])}", "Baton is choosing a route for it. No model has started yet.", f"- Time: {took(time.time() - m['at'])} so far"])


def plan(m):
    return clean([m["text"]])


def summary(m):
    return clean([m["text"]])


def report(m):
    """The report a chat kept of a job whose folder is gone, so there's no card to copy."""
    text = OURS.sub("", m["text"])
    text = re.sub(r"\Abaton \S+ · ", "Route and status: ", text)
    text = re.sub(r" · full answer: baton show \S+$", "", text, flags=re.M)
    state = {"check": STATES["check"], "unfinished": STATES["unfinished"]}.get(m.get("unproven")) or REPORTS.get(m["status"], f"■ {m['status'].replace('_', ' ').capitalize()}")
    return clean([f"# {state}: {first_line(m['task'])}", f"- Ended: {balance.when(m['at'])}", text])


# Its parts
def section(title, lines):
    return "\n".join([f"## {title}", "", *lines]) if lines else ""


def tasks(listed):
    done = sum(t["is"] == "done" for t in listed)
    return section(f"Tasks ({done} of {len(listed)} done)", [f"- {MARKS[t['is']]} {t['text']}" + (" (in progress)" if t["is"] == "now" else "") + (f": {t['note']}" if t["note"] else "") for t in listed])


def files(found, totals, on):
    lines = f", +{totals['added']} −{totals['removed']} lines" if "added" in totals else ""
    return section(f"Files changed{' so far' if on else ''} ({len(found)} {'file' if len(found) == 1 else 'files'}{lines})", [file(f) for f in found])


def file(f):
    notes = [f["how"]] if f.get("how") in ("new", "deleted") else []
    notes += ["another job changed it at the same time"] if f.get("shared") else []
    notes += [f"count unknown: {f['why']}"] if "added" not in f and f.get("why") else []
    return f"- `{f['path']}`" + (f" +{f['added']} −{f['removed']}" if "added" in f else "") + (f" ({'; '.join(notes)})" if notes else "")


def tests(t, state, before, on):
    n, some = t["count"], "test" if t["count"] == 1 else "tests"
    count = f"{n} {some}" if n else "Tests"
    said = f"⚠︎ {count} to check" if state == "check" else {"passed": "✓ Tests passed", "failed": f"✕ {count} failed", "before": "Tests not run after the change"}.get(t["state"], "")
    if t["state"] == "passed" and t.get("reported"):
        said += " (user-reported)"
    elif t["state"] == "passed" and t.get("by_baton"):
        said += " (Baton ran the ones Codex's sandbox blocks)"
    out = [section("Tests", [said + (" so far" if on and t["state"] in ("passed", "failed") else "")] if said else [])]
    if state == "check":
        out.append(section("Tests to check", ["The worker reports these were failing before this job. Baton didn't see that itself.", "",
                                              *(f"- {x['name']}" + (f": {x['note']}" if x["note"] else "") for x in t["claimed"])]))
    elif t["state"] == "failed":
        more = (n or 0) - len(t["names"]) if t["names"] else 0
        out.append(section("Failed tests", [f"- {x}" for x in t["names"] or [f"`{' '.join(c.split())}`" for c in t["commands"]]] + ([f"- and {more} more"] if more > 0 else [])))
    if state != "check":
        out.append(section("Failing before it started, says the worker", [f"- {x}" for x in before]))
    return "\n\n".join(x for x in out if x)


def review(shown, lists):
    """The review's line, what to check, and the full report's lists."""
    if not shown:
        return []
    return [section("Review", [lists["line"]]), section("Check this", [f"- {x}" for x in reviewed.check_this(shown)]),
            section("Files the reviewer didn't see", [f"- {x}" for x in lists["unseen"]]), section("Rejected findings", [f"- {x}" for x in lists["rejected"]]),
            lists["fixes"]]


# Words
def clean(blocks):
    return home("\n\n".join(b.strip("\n") for b in blocks if b and b.strip())) + "\n"


def home(text):
    """Your home folder as ~, but not a folder whose name only begins the same."""
    for folder in dict.fromkeys((str(Path.home()), str(Path.home().resolve()))):
        if folder != "/":
            text = re.sub(rf"(?<![\w.-]){re.escape(folder)}(?!\.?[\w-])", "~", text)
    return text


def reason(run, text):
    """Why it stopped, in baton's words, which can name the run's own folder."""
    return re.sub(rf"(?: (?:from|in|at))? {re.escape(str(run.dir))}[^\s:,;]*", "", text)


def first_line(task):
    return " ".join(task.strip().split("\n")[0].split())


def capital(model):
    return re.sub(r"\A(opus|sonnet|haiku|fable)\b", lambda m: m.group().capitalize(), model)


def timed(shown, on):
    return f"{took(time.time() - shown['since'])} so far" if on else f"{took(shown['worked'])}, ended {balance.when(shown['ended'])}"


def took(sec):
    """In the cards' words, like took() in app.html."""
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min"
    big, unit, small, name = (sec // 3600, "h", sec % 3600 // 60, "min") if sec < 86400 else (sec // 86400, "d", sec % 86400 // 3600, "h")
    return f"{big} {unit}" + (f" {small} {name}" if small else "")
