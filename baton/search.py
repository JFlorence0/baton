"""The search in `baton app`: one project's saved chats, as they are in memory. No model has a part in it, and nothing leaves this computer."""
import re

LONGEST = 200  # characters of what you type that count
BEFORE = 40    # characters shown ahead of the first match
SHOWN = 160    # and in all


def search(chats, asked, names):
    """The chats where one title, message or job has every word of `asked`, newest match first. names: job id -> the title on its card."""
    words = [re.compile(re.escape(w), re.I) for w in asked[:LONGEST].split()]
    found = [hit for hit in (look_in(chat, words, names) for chat in chats) if hit] if words else []
    return sorted(found, key=lambda hit: -hit["at"])


def look_in(chat, words, names):
    """One chat's result, or None. It shows the newest match, and one in your words, the chat's or a job's title before any other."""
    def fits(text):
        return all(w.search(text) for w in words)
    hits = [(what != "other", m["at"], what, text, m) for m in list(chat["messages"]) for what, text in texts(m, names) if fits(text)]
    if not hits and not fits(chat["title"]):
        return None
    result = {"id": chat["id"], "name": chat["title"], "title": pieces(chat["title"], words), "matches": len({h[4]["id"] for h in hits}),
              "at": chat["updated"], "what": "", "text": [], "message": None, "job": None}
    if hits:
        _, at, what, text, m = max(hits, key=lambda h: h[:2])
        result.update(at=at, what=what, text=pieces(cut(text, words), words), message=m["id"], job=m.get("job"))
    return result


def texts(m, names):
    """What the page shows of a message: [(whose words, text)]. Its flags, and what only the chat's model is told, aren't among them."""
    kind = m["kind"]
    if kind == "job":
        out = [("job", names.get(m["job"])), ("job", m["task"])]
    elif kind in ("refused", "held", "failed"):  # never started, so its title is only here
        out = [("job", m.get("task")), ("other", m.get("text"))]
    elif kind == "upload":
        out = [("other", m.get(k)) for k in ("text", "file", "public")]
    else:
        out = [(kind if kind in ("you", "chat") else "other", m.get("text"))]
    if m.get("carried"):
        out += [("other", m["carried"].get("text")), ("you", m["carried"].get("more"))]
    for i in m.get("items") or [] if kind in ("decisions", "migration") else []:
        out += [("other", i.get(k)) for k in ("question", "answer", "file", "command")]
    return [(what, text) for what, text in out if isinstance(text, str) and text]


def cut(text, words):
    """One line of it, around the first match."""
    text = " ".join(text.split())
    first = min((hit.start() for hit in (w.search(text) for w in words) if hit), default=0)
    start = 0 if first <= BEFORE else text.find(" ", first - BEFORE, first) + 1 or first
    end = start + SHOWN
    return ("\u2026" if start else "") + text[start:end].rstrip() + ("\u2026" if end < len(text) else "")


def pieces(text, words):
    """[[text, whether it's a match]], so the page needs no markup to show which words match."""
    marks = []
    for start, end in sorted(hit.span() for w in words for hit in w.finditer(text)):
        if marks and start <= marks[-1][1]:
            marks[-1][1] = max(end, marks[-1][1])  # two words that overlap are one mark
        else:
            marks.append([start, end])
    out, at = [], 0
    for start, end in marks:
        out += [[text[at:start], False], [text[start:end], True]]
        at = end
    return [part for part in [*out, [text[at:], False]] if part[0]]
