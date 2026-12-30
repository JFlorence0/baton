"""Your dictionary: commands saved under names, in commands.json in baton's home, which only you can read."""
import json
import os
import re
import threading
import unicodedata
from pathlib import Path

from . import runs
from .chats import No

VERSION = 1
NAME_MAX, COMMAND_MAX, READY_MAX = 80, 20_000, 100
ARGUMENT_MAX, VALUE_MAX = 16, 4096
FIELDS = ("name", "command", "folder", "ready")
_changing = threading.Lock()  # the app answers several requests at once


def file():
    return runs.home() / "commands.json"


def key(name):
    """The one form of a name, for looking it up, for duplicates and for "already running"."""
    name = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())
    name = " ".join(name.split())
    return name[:-1].rstrip() if name.endswith(".") else name


def _category(text):
    category = "-".join(unicodedata.normalize("NFKC", text).lower().replace("-", " ").split())
    if any(unicodedata.category(c) == "Cc" for c in category):
        raise No("The category can't hold control characters.")
    return "" if category == "uncategorized" else category


def _arguments(names):
    """Keep the spelling for labels. Each name must give a distinct BATON_ARG_ variable."""
    if not isinstance(names, list) or len(names) > ARGUMENT_MAX:
        raise No(f"Give a list of at most {ARGUMENT_MAX} argument names.")
    seen = set()
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
            raise No("Start each argument name with a letter. Use up to 64 letters (A-Z or a-z), digits or underscores.")
        if name.upper() in seen:
            raise No(f"Give each argument its own name. {name} appears twice.")
        seen.add(name.upper())
    return names


def load():
    """Every saved command, in the order they were added. A damaged file raises No, so nothing ever writes over it."""
    try:
        data = json.loads(file().read_text(encoding="utf-8"))
        if data["version"] != VERSION or not isinstance(data["commands"], list):
            raise ValueError("not a dictionary")
        if not all(isinstance(c, dict) and all(isinstance(c.get(f), str) for f in FIELDS) for c in data["commands"]):
            raise ValueError("not a command")
        if any("category" in c and not isinstance(c["category"], str) for c in data["commands"]):
            raise ValueError("not a category")
        for c in data["commands"]:
            _arguments(c.get("arguments", []))
        names = [key(c["name"]) for c in data["commands"]]
        if not all(names) or len(set(names)) < len(names):
            raise ValueError("a name is empty or used twice")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, RecursionError, No):
        raise No(f"{file()} is damaged or can't be read, so your commands can't be shown or changed. "
                 "Baton left it as it is: repair it or move it away.")
    return [{f: c[f] for f in (*FIELDS, "category", "arguments") if f in c} for c in data["commands"]]


def find(name):
    """The command saved under this name, or None."""
    wanted = key(name)
    return next((c for c in load() if key(c["name"]) == wanted), None)


def invocation(text):
    """Exact names win. Only argument-taking commands can consume a suffix."""
    by_name = {key(c["name"]): c for c in load()}
    exact = by_name.get(key(text))
    if exact:
        return exact, {}
    eligible = {k: c for k, c in by_name.items() if c.get("arguments")}
    if not eligible:
        return None, {}
    # Case folding and normalization can change lengths. Split the original at word
    # boundaries and normalize only the candidate name, never the argument.
    text = text.strip()
    longest = max(map(len, eligible))
    match, end = None, 0
    for gap in re.finditer(r"\s+", text):
        prefix = key(text[:gap.start()])
        if len(prefix) > longest:
            break
        if prefix in eligible and eligible[prefix] is not match:
            match, end = eligible[prefix], gap.end()
    if match and len(match["arguments"]) == 1:
        return match, {match["arguments"][0]: text[end:]}
    return match, {}  # ask for separate fields instead of guessing how to split it


def argument_values(saved, given, reuse=False):
    """Validated values by label, or None if the form needs to ask for them."""
    names = saved.get("arguments", [])
    if reuse:
        previous = {k.upper(): v for k, v in given.items()}
        given = {n: previous[n.upper()] for n in names if n.upper() in previous}
    if given.keys() - names:
        raise No("Only give values for this command's saved arguments.")
    for name in given:
        if given[name] is None:
            raise No(f"Give {name} as text.")
        if len(_text(given, name, name)) > VALUE_MAX:
            raise No(f"{name} can be {VALUE_MAX:,} characters at most.")
    return given if all(given.get(n, "").strip() for n in names) else None


def save(given):
    """Add a command, or change the one that was called given["was"]."""
    new = {"name": " ".join(_text(given, "name", "The name").split()),
           "command": _text(given, "command", "The command").replace("\r\n", "\n"),  # as typed: a last space can be part of it
           "folder": _text(given, "folder", "The folder").strip(),
           "ready": _text(given, "ready", "The ready words").strip()}
    was = _text(given, "was", "The old name")
    category = _category(_text(given, "category", "The category"))
    if not key(new["name"]):
        raise No("Give the command a name.")
    if not new["command"].strip():
        raise No("Give the command to run.")
    for field, most, what in (("name", NAME_MAX, "The name"), ("command", COMMAND_MAX, "The command"), ("ready", READY_MAX, "The ready words")):
        if len(new[field]) > most:
            raise No(f"{what} can be {most:,} characters at most.")
    for field, what in (("name", "The name"), ("ready", "The ready words")):
        if any(unicodedata.category(c) == "Cc" for c in new[field]):
            raise No(f"{what} can't hold line breaks or other control characters.")
    _check_folder(new["folder"])
    with _changing:
        every = load()
        at = None
        if was:
            at = next((n for n, c in enumerate(every) if key(c["name"]) == key(was)), None)
            if at is None:
                raise No(f'There\'s no command called "{was}" any more.')
        other = next((c for n, c in enumerate(every) if n != at and key(c["name"]) == key(new["name"])), None)
        if other:
            raise No(f'There\'s already a command called "{other["name"]}".')
        previous = every[at] if at is not None else {}
        if "category" not in given:
            category = previous.get("category", "")
        if category:
            new["category"] = category
        arguments = _arguments(given.get("arguments", previous.get("arguments", [])))
        if arguments:
            new["arguments"] = arguments
        if at is None:
            every.append(new)
        else:
            every[at] = new
        _write(every)


def delete(name):
    if not isinstance(name, str) or not key(name):
        raise No("Say which command to delete.")
    with _changing:
        every = load()
        rest = [c for c in every if key(c["name"]) != key(name)]
        if len(rest) == len(every):
            raise No(f'There\'s no command called "{name}".')
        _write(rest)


def _text(given, field, what):
    value = given.get(field)
    if value is None:
        return ""
    try:
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("not text")
        value.encode("utf-8")  # half a character, which no shell could be given
    except ValueError:
        raise No(f"{what} isn't text baton can save.")
    return value


def _check_folder(given):
    if not given:
        raise No("Give the folder to run it in.")
    path = Path(os.path.expanduser(given))
    if not given.startswith(("/", "~")) or not path.is_absolute():
        raise No("Give the folder's full path, starting with / or ~.")
    try:
        there = path.is_dir()
    except OSError:
        there = False
    if not there:
        raise No(f"There's no folder {given}.")


def _write(every):
    file().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    runs.save_private(file(), {"version": VERSION, "commands": every})
