"""The note a new chat starts with when you press "Start a new chat": what baton has saved about the old one.

No model writes it. It holds the old chat's name and link, the open parts of its checklist, its last jobs, what is waiting
for you and the last things said, all cut short. You can change it before you send it, and the model gets it once.
"""
import re

from . import checklist, reviewed, uploads, watch

MOST = 1900      # tokens, by the careful estimate below
JOBS, MESSAGES = 5, 6
# How much of your messages and of the chat's to keep, the most first. Yours are cut last: what you decided is in them.
KEEP = ((4, 4), (4, 3), (4, 2), (4, 1), (3, 1), (2, 1), (1, 1), (0.75, 0.75), (0.5, 0.5), (0.35, 0.35), (0.2, 0.2), (0.1, 0.1), (0.05, 0.05))
PARTS = {"failed": "failed", "working": "working", "waiting": "waiting", "open": "not started"}
JOB = {"done": "done", "check": "done, but a test needs checking", "unfinished": "not finished", "working": "still running, and its report goes to that chat",
       "waiting": "waiting for an answer", "stopped": "stopped"}


def tokens(text):
    """About how many tokens this is, rather too many than too few: other scripts than Latin take around one a character."""
    return round(sum(0.3 if ord(c) < 128 else 1 for c in text))


def note(chat, seen, link):
    """The note, as plain text, with as much of the last messages as fits."""
    for yours, chats in KEEP:
        text = written(chat, seen, link, yours, chats)
        if tokens(text) <= MOST:
            return text
    while tokens(text) > MOST:
        text = text[:int(len(text) * 0.9)]
    return text


def written(chat, seen, link, yours, chats):
    def cut(text, width, by=min(1, chats)):
        return ends(text, max(12, int(width * by)))
    found = {r.id: r for r in seen.runs()}
    asked = [m for m in chat["messages"] if m["kind"] == "job"]
    cards = {m["job"]: seen.card(found[m["job"]]) for m in asked if m["job"] in found}
    blocks = [f"From the chat “{cut(chat['title'], 100)}” ({link})"]

    plan = checklist.shown(chat, seen)
    left = [p for p in plan["parts"] if p["state"] != "done"] if plan else []
    if left:
        blocks.append("\n".join([f"Still open on its checklist “{cut(plan['title'], 80)}”:"] + [
            f"- Part {p['id'][1:]}: {cut(p['name'], 100)} ({cut(p['note'], 60) if p['note'] else PARTS[p['state']]})" for p in left]))

    rows = [f"- {job(m, cards.get(m['job']), cut)}" for m in asked[-JOBS:][::-1]]
    if rows:
        blocks.append("\n".join(["Its last job:" if len(rows) == 1 else f"Its last {len(rows)} jobs, newest first:"] + rows))

    waits = waiting(chat, found, cards, cut)
    if waits:
        blocks.append("\n".join(["Waiting for the person:"] + [f"- {w}" for w in waits]))

    said = [m for m in chat["messages"] if m["kind"] in ("you", "chat")]
    lines = [f"{'The person' if m['kind'] == 'you' else 'The chat'}: {cut(words(m), 380, yours if m['kind'] == 'you' else chats)}" for m in said[-MESSAGES:]]
    if said and said[-1]["kind"] == "you" and not said[-1]["direct"] and all(m["kind"] == "note" for m in chat["messages"][chat["messages"].index(said[-1]) + 1:]):
        lines.append("(The chat hadn't answered that yet.)")
    if lines:
        blocks.append("\n".join(["The last things said:"] + lines))
    return "\n\n".join(blocks)


def job(m, card, cut):
    if not card:
        return f"“{cut(m['task'], 90)}”: " + ("just starting, and its report goes to that chat" if m["starting"] else "its folder is gone")
    paths = [cut(f["path"], 70) for f in card["files"][:4]]
    more = card["totals"]["files"] - len(paths)
    files = f" Files: {', '.join(paths)}" + (f" and {more} more" if more > 0 else "") + "." if paths else ""
    return f"“{name(m, card, cut)}” ({m['job']}): {JOB[card['state']]}." + (f" {dot(cut(card['summary'], 220))}" if card["summary"] else "") + files + review(card.get("review"), cut)


def review(found, cut):
    """The review's line and the first of what is to be checked."""
    if not found:
        return ""
    check = reviewed.check_this(found)
    out = f" {dot(found['line'])}" + "".join(f" Check this: {dot(cut(x, 200))}" for x in check[:2])
    return out + (f" And {len(check) - 2} more to check." if len(check) > 2 else "")


def waiting(chat, found, cards, cut):
    out = []
    for m in chat["messages"]:
        card = cards.get(m.get("job"))
        if m["kind"] == "job" and card:
            status = watch.status_of(found[m["job"]])
            if card["state"] == "waiting" and not card["dismissed"]:
                out.append(f"“{name(m, card, cut)}” asks: {cut(card['question'], 300)}")
            elif watch.needs_you(found[m["job"]], status):
                out.append(f"“{name(m, card, cut)}” ended with a problem ({status.replace('_', ' ')}) and wasn't picked up again")
            out += [f"From “{name(m, card, cut)}”: {cut(x, 160)}" for x in card["for_you"]]
        elif m["kind"] == "held" and not m.get("done"):
            out.append(f"Not started yet: {cut(m['task'], 160)}")
        elif m["kind"] == "refused" and not m.get("done"):
            out.append(f"Baton refused this, and only the person can allow it: {cut(m['task'], 160)}")
        elif m["kind"] == "upload" and m["state"] in uploads.OPEN:
            out.append(f"A picture that isn't live yet, with its button in that chat: {cut(m['name'], 60)} to {cut(m['to'], 120)}")
    return (["(Older ones are left out.)"] if len(out) > 6 else []) + out[-6:]


def name(m, card, cut):
    return cut(card["title"] or m["task"], 90)


def words(m):
    names = m.get("pictures")
    return (m.get("text") or "") + (f" (with {'a picture' if len(names) == 1 else f'{len(names)} pictures'}, which stayed in that chat)" if names else "")


def ends(text, width):
    """One line, with the middle left out when it's too long: a question is often at the end."""
    line = re.sub(r"\s+", " ", text).strip()
    if len(line) <= width:
        return line
    tail = width // 3
    return line[:width - tail - 3].rstrip() + " … " + line[-tail:].lstrip()


def dot(text):
    return text if text.endswith((".", "!", "?", "…")) else text + "."


def told(carried):
    """What the model reads of it: the note as you left it, and what you added."""
    added = f"The person added to this note: {carried['more']}" if carried["more"] else ""
    return "\n\n".join(x for x in (carried["text"], added) if x)
