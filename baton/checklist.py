"""The checklist on top of a chat, for work that takes several jobs.

The chat model writes its parts and says which part a job is for. It can add parts and rename them, and that's all: what
became of a part is read from its jobs, by baton, and only the person can tick, untick or remove one. It's saved in the chat:
{"n": which list this is, "title", "last": the last number given out, "removed": [names],
 "parts": [{"id": "p1", "name", "jobs": [{"id", "at"}], "set": what the person made of it, "done" or "open", or None,
            "plan": the run whose plan its jobs carry, if there is one}]}
"""
import json
import re

from . import planning

BLOCK = re.compile(r"^[ \t]*```[ \t]*baton-parts[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?", re.M | re.S)
MOST, NAME, TITLE = 20, 120, 80
FAILED = ("unfinished", "stopped")


def wanted(text):
    """(the answer without its lists, [{'title', 'parts': [{'id', 'name'}]}], [what's wrong with the others])."""
    good, wrong = [], []
    for block in BLOCK.findall(text):
        try:
            ask = json.loads(block, strict=False)
        except ValueError:
            wrong.append("it isn't valid JSON")
            continue
        parts = ask.get("parts") if isinstance(ask, dict) and not set(ask) - {"title", "parts"} else None
        if not isinstance(parts, list) or not parts or not isinstance(ask.get("title", ""), str):
            wrong.append("only a title and a list of parts can be given")
        elif not all(isinstance(p, dict) and not set(p) - {"id", "name"} and isinstance(p.get("id", ""), str) and isinstance(p.get("name"), str) and plain(p["name"]) for p in parts):
            wrong.append("each part needs a name, and can have the id it already has")
        else:
            good.append({"title": plain(ask.get("title", ""), TITLE), "parts": [{"id": p.get("id", ""), "name": plain(p["name"])} for p in parts]})
    return BLOCK.sub("", text), good, wrong


def plain(name, most=NAME):
    """A name as one short line, without a number of its own: baton numbers the parts."""
    return re.sub(r"\APart \d+\s*[:.–—-]\s*", "", " ".join(name.replace("\0", "").split()), flags=re.I)[:most].strip()


def change(chat, ask, seen):
    """Add and rename what the chat asked for. Returns what couldn't be done, or ""."""
    plan = chat.get("parts")
    known = {p["id"] for p in plan["parts"]} if plan else set()
    fresh = not any(p["id"] in known for p in ask["parts"])
    if plan and fresh and ask["title"] and ask["title"] != plan["title"] and all(p["state"] == "done" for p in shown(chat, seen)["parts"]):
        plan, known = None, set()  # that work is over, and this is about something else
    if not plan:
        if len(ask["parts"]) < 2 and not planning.unused(chat):
            return ""  # one job needs no checklist
        chat["parts"] = plan = {"n": chat.get("lists", 0) + 1, "title": ask["title"] or "This work", "last": 0, "removed": [], "parts": []}
        chat["lists"] = plan["n"]
    plan["title"] = ask["title"] or plan["title"]
    full, written_by = False, planning.for_list(chat, plan["n"])
    for p in ask["parts"]:
        old = next((x for x in plan["parts"] if x["id"] == p["id"]), None) or next((x for x in plan["parts"] if same(x["name"], p["name"])), None)
        if old:
            old["name"] = p["name"]
            old.update({"plan": written_by} if written_by else {})
        elif len(plan["parts"]) >= MOST:
            full = True
        elif not p["id"] or fresh:  # an id that is gone was a part the person removed
            plan["last"] += 1
            plan["parts"].append({"id": f"p{plan['last']}", "name": p["name"], "jobs": [], "set": None, **({"plan": written_by} if written_by else {})})
    return f"a checklist can have at most {MOST} parts" if full else ""


def same(a, b):
    return a.casefold() == b.casefold()


def named(chat, words):
    """The part a job request means, by its id or its name, as the key that is kept with the job. None when there's none like it."""
    plan = chat.get("parts") or {"parts": []}
    part = next((p for p in plan["parts"] if p["id"] == words.strip()), None) or next((p for p in plan["parts"] if same(p["name"], plain(words))), None)
    return part and f"{plan['n']}/{part['id']}"


def of(chat, key):
    plan = chat.get("parts")
    return next((p for p in plan["parts"] if f"{plan['n']}/{p['id']}" == key), None) if plan and key else None


def started(chat, key, job, at):
    """A job for a part began, so its state is the job's again, whatever the person made of it before."""
    part = of(chat, key)
    if part:
        part["jobs"].append({"id": job, "at": at})
        part["set"] = None


def picked_up(chat, job):
    for part in (chat.get("parts") or {"parts": []})["parts"]:
        if any(j["id"] == job for j in part["jobs"]):
            part["set"] = None


def press(chat, key, what):
    """The person ticks, unticks or removes a part. Returns whether it was there."""
    part = of(chat, key)
    if not part or what not in ("tick", "untick", "remove"):
        return False
    if what == "remove":
        chat["parts"]["parts"].remove(part)
        chat["parts"]["removed"].append(part["name"])
        if not chat["parts"]["parts"]:
            del chat["parts"]
    else:
        part["set"] = "done" if what == "tick" else "open"
    return True


def shown(chat, seen, moving=()):
    """The list as the page shows it, or None. Every state comes from the jobs, unless the person set it."""
    plan = chat.get("parts")
    if not plan:
        return None
    runs = {r.id: r for r in seen.runs() if r.state["project"] == chat["project"]}
    return {"title": plan["title"], "parts": [row(p, chat, runs, seen, moving) for p in plan["parts"]]}


def row(part, chat, runs, seen, moving):
    key = f"{chat['parts']['n']}/{part['id']}"
    out = one(part, chat, runs, seen, moving)
    out.update(waits(part, key, chat))
    return dict(out, key=key, id=part["id"], name=part["name"])


def waits(part, key, chat):
    """What a chat that keeps going adds: what a part waits for, or that it's being repaired. See onward.py."""
    mine = [s for s in chat.get("steps", []) if s["part"] == key and s["state"] not in ("replaced", "removed")]
    if not mine or part["set"]:
        return {}
    s = next((s for s in mine if s["state"] != "done"), mine[-1])
    if s["state"] == "done" and s.get("only_upload"):  # it never had a job to read that from
        return {"state": "done", "note": ""}
    if s["state"] in ("waiting", "out", "cut", "held") or (s["state"] == "asking" and s.get("answer")):
        return {"state": "open", "note": ("you answered; " if s["state"] == "asking" else "") + s["why"]}
    if s["state"] in ("starting", "resuming"):
        return {"state": "working", "note": s["why"] or "starting"}
    if s["state"] == "failed" or (s["state"] == "going" and s["why"]):
        return {"note": s["why"], **({"state": "failed"} if s["state"] == "failed" else {})}
    if any(m["kind"] == "migration" and m["step"] == s["id"] and not m.get("done") for m in chat["messages"]):
        return {"note": "run its migration"}
    return {}


def current_jobs(jobs, chat, key, runs, moving):
    """A repair replaces just its original. A continuation can move the original's
    end time past the repair, but doesn't make them independent parallel jobs."""
    repairs = {s["job"]: s["repair"] for s in chat.get("steps", [])
               if s["part"] == key and s.get("repair") and s.get("job") and s["job"] != s["repair"]}
    current = []
    for job in jobs:
        run = runs.get(job["id"])
        original = (run and run.state.get("repairs")) or repairs.get(job["id"])
        if original:
            # Keep an active continuation visible. Only a completed repair can
            # supersede a failure whose end time now overlaps it.
            old = next((j for j in current if j["id"] == original), None)
            if old and original not in moving and old["state"] not in ("working", "waiting"):
                if job["state"] == "done" or old["ended"] <= job["at"]:
                    current.remove(old)
        else:
            # Without an explicit link, only jobs already ended when this one began are superseded.
            current = [j for j in current if j["ended"] > job["at"]]
        current.append(job)
    return current


def one(part, chat, runs, seen, moving=()):
    key = f"{chat['parts']['n']}/{part['id']}"
    jobs = [look(j, chat, runs, seen) for j in part["jobs"]]
    now = current_jobs(jobs, chat, key, runs, moving)
    first = next((j for state in ("waiting", "failed", "working", "open", "done") for j in reversed(now) if j["state"] == state), None)
    if first and first["state"] == "done":
        first = next((j for j in reversed(now) if j["note"] == "check a test"), first)
    out = {"state": first["state"], "note": first["note"]} if first else {"state": "open", "note": ""}
    cards = [j["card"] for j in jobs if j["card"]]
    counted = [c["totals"] for c in cards if "added" in c["totals"]]
    out.update(job=next((j["id"] for j in ([first] if first else []) + now[::-1] if j["card"]), None), files=len({f["path"] for c in cards for f in c["files"]}))
    if not any(j["id"] in moving or j["state"] in ("working", "waiting") for j in now):
        out["mark_done_jobs"] = mark_done_jobs(chat, key, now)
    if len(now) == 1 and now[0]["id"] not in moving and now[0]["card"]:
        c = now[0]["card"]
        if any(m["kind"] == "job" and m["job"] == c["id"] and m.get("part") == key for m in chat["messages"]) and not any(
                s["part"] == key and s["state"] in ("starting", "resuming", "asking", "out", "cut", "held") for s in chat.get("steps", [])):
            out["finish_test"] = finish_test(c, key, part["set"] != "done", chat.get("finishing_tested", {}))
    if counted:
        out.update(added=sum(t["added"] for t in counted), removed=sum(t["removed"] for t in counted))
    if part["set"]:
        out.update(state=part["set"], note="ticked by you" if part["set"] == "done" else "unticked by you")
        if part["set"] == "done" and any(c.get("finish_reported") for c in cards):
            out["note"] = "you reported that tests passed"
    return out


def finish_test(c, key=None, tick=False, pending=None):
    """What the page shows before asking the person to confirm a manual finish."""
    retry = (pending or {}).get(c["id"], {}).get("revision") == c.get("finish_revision")
    if c.get("finish_revision") and (not c.get("finish_reported") or tick or retry):
        return dict(job=c["id"], part=key, revision=c["finish_revision"], tick=tick,
                    title=c["title"] or c["task"], state=c["state"], last=c["last"],
                    doing=c["doing"] or c["progress"] or (c.get("review") or {}).get("line", ""))


def mark_done_jobs(chat, key, current):
    """Current failed jobs for this exact part, while the part has no job being picked up or waiting for an answer."""
    if chat.get("keep", True) and any(s["part"] == key and s["state"] in ("starting", "resuming", "asking", "out", "cut", "held") for s in chat.get("steps", [])):
        return []
    owned = {m["job"] for m in chat["messages"] if m["kind"] == "job" and m.get("part") == key}
    return [j["id"] for j in reversed(current) if j["id"] in owned and j["state"] == "failed" and j["card"]]


def look(job, chat, runs, seen):
    """What became of one job: {'state', 'note', 'card', 'ended', 'at', 'id'}."""
    never = {"id": job["id"], "at": job["at"], "card": None, "ended": job["at"]}
    if job["id"] not in runs:
        m = next((m for m in chat["messages"] if m.get("job") == job["id"]), {"kind": ""})
        if m["kind"] == "job" and m.get("starting"):
            return dict(never, state="working", note="starting", ended=float("inf"))
        if m["kind"] in ("refused", "failed"):
            return dict(never, state="failed", note="refused" if m["kind"] == "refused" else "couldn't start")
        return dict(never, state="open", note="not started")  # held back, stopped before it began, or its folder is gone
    c = seen.card(runs[job["id"]])
    tests, tasks = c["tests"], c["tasks"]
    base = {"id": job["id"], "at": job["at"], "card": c, "ended": float("inf") if c["ended"] is None else c["ended"]}
    if c["state"] == "working":
        done = sum(t["is"] == "done" for t in tasks)
        return dict(base, state="working", note="working" + (f", {done} of {len(tasks)} tasks" if tasks else ""))
    if c["state"] == "waiting":
        return dict(base, state="waiting", note="waiting for you")
    if c["state"] in FAILED:
        n = tests["count"]
        note = ("1 test failed" if n == 1 else f"{n} tests failed" if n else "tests failed") if tests["state"] == "failed" else "not finished" if c["state"] == "unfinished" else "stopped"
        return dict(base, state="failed", note=note)
    return dict(base, state="done", note="check a test" if c["state"] == "check" or tests.get("not_run") else "")


def told(chat, seen):
    """The list for the chat model, with every message: another model may have written it, and only baton knows how it stands."""
    plan = shown(chat, seen)
    if not plan:
        return ""
    words = {"done": "done", "failed": "failed", "working": "working", "waiting": "waiting", "open": "not started"}
    rows = [f"{p['id']}: {p['name']} [{words[p['state']]}{': ' + p['note'].replace('by you', 'by the person') if p['note'] else ''}]" for p in plan["parts"]]
    gone = chat["parts"]["removed"]
    return "\n".join([f"The checklist now, kept by baton: {plan['title']}", *rows] + ([f"Removed by the person, so don't add them again: {'; '.join(gone)}"] if gone else []))
