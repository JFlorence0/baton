"""How much looking around a run did before its first edit: searches made and files read.

Worked out from the raw events every run already keeps, so it also covers runs from before baton
counted this. It shows whether an area map helps: fewer searches and reads for the same kind of task.
"""
import json
import os
import re
import shlex

from .runs import plain
from .workers import EDIT_TOOLS, GROK_EDITS, HEREDOC, shell_writes

SEARCH = {"rg", "grep", "egrep", "fgrep", "find", "fd", "ls", "tree", "ag", "ack"}
READ = {"cat", "sed", "head", "tail", "nl", "less", "more", "awk", "bat"}
SCRIPT_FIRST = {"sed", "awk"}  # their first plain argument is a script, not a file


def before_first_edit(run):
    """{'searches': n, 'files': n, 'edited': whether it ever edited a project file}, or None with no events."""
    if "saved" in run.state:  # a cleared run: worked out before its events were removed (cleared.py)
        return run.state["saved"]["looked"]
    searches, files, seen = 0, set(), False
    root, own = run.state["project"], str(run.dir)

    def name(path):
        return os.path.relpath(path, root) if os.path.isabs(path) else os.path.normpath(path)

    def in_project(path):
        return not path.startswith(own) and not name(path).startswith("..")

    def result(edited):
        return {"searches": searches, "files": len(files), "edited": edited}

    try:
        log = open(run.dir / "events.jsonl")
    except OSError:
        return None
    with log:
        for line in log:
            try:
                event = json.loads(json.loads(line)["event"])
            except (ValueError, KeyError, TypeError):
                continue
            for kind, value in steps(event):
                seen = True
                if kind == "edit" and in_project(value):
                    return result(True)
                if kind == "search":
                    searches += 1
                elif kind == "read" and in_project(value):
                    files.add(name(value))
    return result(False) if seen else None


def steps(event):
    """One tool event as ('search', ''), ('read', path) and ('edit', path) steps, in order."""
    if not isinstance(event, dict):
        return
    if event.get("type") == "assistant":
        for part in (event.get("message") or {}).get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "tool_use":
                continue
            tool, args = part.get("name"), part.get("input") or {}
            if tool in ("Grep", "Glob", "grep", "list_dir"):  # the lowercase names are Grok's
                yield "search", ""
            elif tool == "Read" and args.get("file_path"):
                yield "read", args["file_path"]
            elif tool == "read_file" and args.get("target_file"):
                yield "read", args["target_file"]
            elif tool in EDIT_TOOLS | GROK_EDITS:
                yield "edit", args.get("file_path") or args.get("notebook_path") or "?"
            elif tool in ("Bash", "run_terminal_command"):
                yield from command_steps(args.get("command") or "")
    elif event.get("type") == "item.completed":
        item = event.get("item") or {}
        kind = item.get("type") or item.get("item_type")
        if kind == "mcp_tool_call" and item.get("server") == "project" and item.get("status") == "completed":
            tool, path = item.get("tool"), item.get("path")
            if tool in ("list_files", "search"):
                yield "search", ""
            elif path and tool in ("read_file", "edit_file"):
                yield "read" if tool == "read_file" else "edit", path
        elif kind == "command_execution":
            command = item.get("command") or ""
            yield from command_steps(" ".join(command) if isinstance(command, list) else command)
        elif kind == "file_change":
            for change in item.get("changes") or []:
                yield "edit", change.get("path", "?")


def command_steps(command):
    visible = HEREDOC.sub("", plain(command))
    for part in re.split(r"&&|\|\||;|\n", visible):
        try:
            words = shlex.split(part.split("|")[0])  # in `cat a | grep b`, only `cat a` looks at the project
        except ValueError:
            words = part.split("|")[0].split()
        if words[:2] == ["git", "grep"] or (words and words[0] in SEARCH):
            yield "search", ""
        elif words and words[0] in READ:
            plain_args = [w for w in words[1:] if not w.startswith(("-", ">", "<")) and not w.isdigit()]
            for path in plain_args[1 if words[0] in SCRIPT_FIRST else 0:]:
                yield "read", path
    for path in shell_writes(visible):
        yield "edit", path


def line(run):
    """For `baton show`."""
    found = before_first_edit(run)
    if not found:
        return "looking around: not recorded"
    until = "before its first edit" if found["edited"] else "(it edited no project files)"
    return f"looking around: {count(found['searches'], 'search', 'searches')}, {count(found['files'], 'file')} read {until}"


def count(n, one, many=None):
    return f"{n} {one if n == 1 else many or one + 's'}"


def compare(chosen):
    """For `baton stats`: the average with and without an area, from finished runs that edited something."""
    groups = {True: [], False: []}
    for run in chosen:
        if run.state["status"] == "done":
            found = before_first_edit(run)
            if found and found["edited"]:
                groups[bool(run.state.get("areas") or run.state.get("saved", {}).get("area"))].append(found)
    if not any(groups.values()):
        return []
    lines = [f"{'before first edit':20}{'runs':>5}{'searches':>10}{'files read':>12}   (average per finished run)"]
    for has_area, label in ((True, "with an area"), (False, "without"),):
        rows = groups[has_area]
        if rows:
            lines.append(f"{label:20}{len(rows):>5}{sum(r['searches'] for r in rows) / len(rows):>10.1f}"
                         f"{sum(r['files'] for r in rows) / len(rows):>12.1f}")
    return lines
