"""What a local turn keeps in view: old reading goes, the task, the rules and the latest note stay.

The runner owns the conversation and the token count. This only says what each tool result was, which can be
shortened to one line, and when Qwen is reading the same lines over and over. It sends and saves nothing.
"""
import re
from pathlib import PurePath

SHORTEN_AT, SHORTEN_TO, FULL = .70, .45, .85  # shares of the usable context
WORTH = .10  # below FULL, a pass has to free at least this share: each one makes Ollama process the messages again
KEEP_ROUNDS = 2
NOTE_TOKENS = 800
REPEATS = 3
OUTLINE_LINES = 400  # a file longer than this gets an outline first
ENTRIES, WIDTH, CHARS = 120, 80, 5000  # of an outline

NOTE = {"role": "user", "content": (
    "Room is running low, so older reading will be dropped soon. Before you read more, call save_progress with file "
    "note.md: what you found, with file names and line numbers, and what is left to do. Keep it under 2,000 characters. "
    "Then carry on with the task.")}
CARRY_ON = {"role": "user", "content": "Carry on with the task. Read a section again if you need its text."}
CLOSING = re.compile(r"\b(?:RESULT|NEEDS_DECISION|MISSING|CAUSE_NOT_FOUND|CANT_SEE_PICTURES)\b\W*:")
CUT = "\n(cut here to save room; all of it is saved)"
OLD, NEWEST, LAST_RESORT = range(3)  # what goes first


def numbered(text):
    """The line numbers of a file read, in order. An outline has none."""
    starts = (row.partition("\t") for row in text.split("\n"))
    return [int(number) for number, tab, _ in starts if tab and number.isdecimal()]


def described(name, args, text, failed):
    """One line to leave where a result was."""
    def short(key):
        return " ".join(str(args.get(key) or "").split())[:200]

    if name == "read_file":
        if is_outline(text):
            return f"{short('path')} outline, shown earlier. Read the file without start to see it again."
        if lines := numbered(text):
            return f"{short('path')} lines {lines[0]}-{lines[-1]}, read earlier. Read again if needed."
    if name == "run_command":
        return f"{short('command')}: {'failed' if failed else 'passed'} earlier. Run again if needed."
    if name == "search":
        where = f" in {short('folder')}" if args.get("folder") else ""
        return f"Search for {short('pattern')}{where}, done earlier. Search again if needed."
    if name == "list_files":
        return f"Files in {short('folder') or 'the project'}, listed earlier. List again if needed."
    return f"{name} {'was refused' if failed else 'result, shown'} earlier. Ask again if needed."


class Memory:
    """Follows one conversation. size(value) estimates the tokens in a message, or in the whole request body."""

    def __init__(self, body, size, dispatch=None, notes=False):
        self.body, self.messages, self.size = body, body["messages"], size
        self.prefix = len(self.messages)  # system instructions and task
        self.approved = getattr(dispatch, "approved", None) or (lambda path: False)
        self.outlined = getattr(dispatch, "outlined", set())
        self.versions = getattr(dispatch, "versions", {})
        self.notes = notes  # whether there is a save_progress tool
        self.rounds = []  # where each round's assistant message is
        self.results = []  # every tool result that can still be shortened
        self.saved, self.stale = {}, []  # file -> (where, arguments) of its last save, and the saves before it
        self.edits, self.edited = [], set()
        self.asks = {}
        self.asked, self.told = False, None
        self.ran = self.peak = self.shortened = 0

    # What happened

    def answered(self, used):
        self.ran, self.peak = self.ran + 1, max(self.peak, used)

    def begin(self):
        """Just before a round's assistant message is added."""
        self.rounds.append(len(self.messages))

    def add(self, name, args, text, failed):
        """Just after a tool's result is added as the last message."""
        read = name == "read_file" and not failed and bool(numbered(text))
        self.results.append(dict(at=len(self.messages) - 1, line=described(name, args, text, failed),
                                 path=args.get("path") if read or is_outline(text) else None, read=read))
        if failed:
            return
        if name == "edit_file":
            self.edits.append((self.rounds[-1], args))
            self.edited.add(args["path"])
            self.asks.pop(args["path"], None)
        elif name == "save_progress":
            if before := self.saved.get(args["file"]):
                self.stale.append(before)
            self.saved[args["file"]] = self.rounds[-1], args

    def again(self, args, text):
        """After a read: None, "tell" the first time the same unchanged lines are read for the third time, then "end"."""
        if is_outline(text):
            return None
        path, start = args["path"], args.get("start", 1)
        # Don't retain a second copy of every result. A change anywhere in the file
        # starts a new count, even if this particular section still looks the same.
        version = self.versions.get(path)
        before, counts = self.asks.get(path, (None, {}))
        if before != version:
            counts = {}
        self.asks[path] = version, counts
        key = start, hash(text)
        count = counts[key] = counts.get(key, 0) + 1
        if count < REPEATS:
            return None
        if self.told is not None:
            # The model can't act on a warning until it sees this batch's results.
            return "end" if count > REPEATS and self.ran > self.told else None
        self.told = self.ran
        return "tell"

    def repeat_line(self):
        what = "Make the edit now, or finish." if self.notes else "Answer now from what you have."
        return f"(You have read these same lines {REPEATS} times and they haven't changed. {what})"

    def wants_note(self):
        note = self.saved.get("note.md")
        return self.notes and not self.asked and not (note and note[1]["content"].strip())

    # Shortening

    def steps(self):
        """(when it may go, tokens it frees, how to do it), in the order they should go."""
        recent = self.rounds[-KEEP_ROUNDS] if len(self.rounds) >= KEEP_ROUNDS else 0
        last = self.rounds[-1] if self.rounds else 0
        newest = {r["path"]: r["at"] for r in self.results
                  if r["read"] and r["path"] not in self.edited and self.approved(r["path"])}
        steps = []

        def offer(tier, old, new, act):
            if (gain := self.size(old) - self.size(new)) > 0:
                steps.append((tier, gain, act))

        def rewrite(tier, args, key, text):
            offer(tier, args[key], text, lambda: args.update({key: text}))

        note = self.saved.get("note.md")
        if note and self.size(note[1]["content"]) > NOTE_TOKENS:
            rewrite(OLD, note[1], "content", self.cut(note[1]["content"]))
        for at, args in self.stale:
            if at < recent:
                rewrite(OLD, args, "content", "(replaced by a later save)")
        for result in self.results:
            at, old = result["at"], self.messages[result["at"]]
            if at > last:
                continue
            tier = LAST_RESORT if at >= recent else NEWEST if at in newest.values() else OLD
            new = dict(old, content=result["line"])
            offer(tier, old, new, lambda result=result, new=new: self.drop(result, new))
        for at in range(last):
            message = self.messages[at]
            if message.get("thinking"):
                rest = {k: v for k, v in message.items() if k != "thinking"}
                offer(OLD if at < recent else LAST_RESORT, message, rest,
                      lambda at=at, rest=rest: self.messages.__setitem__(at, rest))
        for at, args in self.edits:
            if at < last:
                for key in ("old", "new"):
                    rewrite(LAST_RESORT, args, key, "(text of an edit that was made)")
        return steps

    def drop(self, result, new):
        self.messages[result["at"]] = new
        self.results.remove(result)
        if not result["read"]:
            self.outlined.discard(result["path"])  # so the outline can be asked for again

    def cut(self, text):
        """The note's first lines, up to the limit."""
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if self.size(text[:middle] + CUT) <= NOTE_TOKENS else (low, middle - 1)
        kept = text[:low]
        end = kept.rfind("\n")
        return (kept[:end] if end >= .9 * low else kept) + CUT

    def keep_last(self):
        """Even the one-line reminders and old calls take space. As a last resort forget them together.
        Keep the latest note's call and result, even when saved in a batch with other calls."""
        if not self.rounds:
            return
        last = self.rounds[-1]
        keep = []
        note = self.saved.get("note.md")
        if note and note[0] < last:
            at, args = note
            calls = self.messages[at]["tool_calls"]
            i = next(i for i, c in enumerate(calls) if c["function"]["arguments"] is args)
            call = dict(calls[i], function=dict(calls[i]["function"], index=0))
            keep = [dict(role="assistant", content="", tool_calls=[call]), self.messages[at + 1 + i]]

        offset = last - self.prefix - len(keep)
        self.messages[self.prefix:last] = keep
        self.rounds = ([self.prefix] if keep else []) + [last - offset]
        self.results = [r for r in self.results if r["at"] > last]
        for result in self.results:
            result["at"] -= offset
        self.outlined.intersection_update(r["path"] for r in self.results if not r["read"])
        self.saved = {file: (at - offset, args) for file, (at, args) in self.saved.items() if at == last}
        if keep:
            self.saved["note.md"] = self.prefix, note[1]
        self.stale = [(at - offset, args) for at, args in self.stale if at == last]
        self.edits = [(at - offset, args) for at, args in self.edits if at == last]

    def shorten(self, used, room, most=None):
        """One pass. Returns the tokens now used, or None when nothing could go. most is what has to fit, if anything:
        only then do the round before the last and the text of earlier edits go too."""
        if most is None and used <= SHORTEN_AT * room:
            return None
        before, freed = self.size(self.body), 0

        def now():  # the count came from Ollama where it could, so keep its proportion to the estimate
            return -(-used * (before - freed) // before)

        steps, chosen = self.steps(), []
        limit = room if most is None else most
        goal, threshold = min(SHORTEN_TO * room, limit), min(SHORTEN_AT * room, limit)
        for tier, start, stop in ((OLD, goal, goal), (NEWEST, threshold, goal), (LAST_RESORT, most, most)):
            if start is None or now() <= start:
                continue
            for _, gain, act in (step for step in steps if step[0] == tier):
                if now() <= stop:
                    break
                chosen.append(act)
                freed += gain
        # Decide once, including protected reads if ordinary results didn't free
        # enough. Avoid invalidating the prompt cache for a few small messages.
        if most is None and used <= FULL * room and used - now() < WORTH * room:
            return None
        for act in chosen:
            act()
        if most is not None and now() > most:
            self.keep_last()
            freed = before - self.size(self.body)
        if freed <= 0:
            return None
        self.shortened += 1
        return now()


# An outline of a long file, by matching its text

OUTLINE = "Outline of "
MARKDOWN = {".md", ".markdown", ".mdx"}
PROSE = {"", ".txt", ".text", ".csv", ".tsv", ".log", ".rst"}
HEADING = re.compile(r"(#{1,6})\s+\S")
PART = re.compile(r"""
    (?:(?:export|default|public|private|protected|internal|static|final|abstract|async|unsafe|open|override|suspend|inline|pub(?:\([^)]*\))?)\s+)*
    (?:def|class|function\*?|func|fn|fun|interface|struct|enum|trait|impl|module|namespace|protocol|extension)\s+[\w$(<]
  | (?:export\s+)?(?:const|let|var)\s+[\w$]+\s*=\s*(?:async\s*)?(?:function\b|class\b|\([^)]*\)\s*=>|[\w$]+\s*=>)
  | <(?:head|body|script|style|main|section|nav|header|footer|template|form|dialog)\b
  | /\*\s+\w | (?://|\#|<!--|--)\s*[-=*\#]{3,}\s*\w
  | \[\[?[\w."' -]+\]\]?\s*$
  | [A-Z][A-Z0-9_]{2,}\s*(?::[^=]+)?=\s*[\[({]\s*$
""", re.X)


def is_outline(text):
    return text.startswith(OUTLINE)


def entries(path, rows):
    """(line number, depth, text) of each heading, or of each function, class and section."""
    suffix = PurePath(path).suffix.lower()
    if suffix in MARKDOWN:
        fenced = False
        for n, row in enumerate(rows, 1):
            if row.lstrip().startswith(("```", "~~~")):
                fenced = not fenced
            elif not fenced and (found := HEADING.match(row)):
                yield n, len(found[1]), row
    elif suffix not in PROSE:
        for n, row in enumerate(rows, 1):
            text = row[:400].lstrip()
            if PART.match(text):
                yield n, len(row[:400].expandtabs(4)) - len(row[:400].expandtabs(4).lstrip()), text


def outline(path, rows):
    """A long file's sections with their line numbers, or None without any. No line here is in the form of a file
    read ("12<tab>text"), so none can be taken for a line that was read."""
    found = [(n, depth, f"  {n}: {' '.join(text.split())[:WIDTH]}") for n, depth, text in entries(path, rows)]
    if not found:
        return None
    chosen, thinned = [], False
    for level in sorted({depth for _, depth, _ in found}):
        here = [entry for entry in found if entry[1] == level]
        room = min(ENTRIES - len(chosen), (CHARS - sum(len(text) + 1 for _, _, text in chosen)) * len(here)
                   // sum(len(text) + 1 for _, _, text in here))
        if room < len(here):  # the whole file still gets some, evenly spread
            chosen += [here[i * len(here) // room] for i in range(room)] if room > 0 else []
            thinned = True
            break
        chosen += here
    more = f" Only {len(chosen)} of its {len(found)} sections are listed." if thinned else ""
    return (f"{OUTLINE}{path}, {len(rows)} lines in all.{more} This is not the text itself. To read a section, use read_file "
            f"with path and start set to its line number, such as start={max(chosen)[0]}.\n"
            + "\n".join(text for _, _, text in sorted(chosen)))
