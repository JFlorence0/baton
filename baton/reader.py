"""The chat's only tool: a small server (MCP, over stdin and stdout) that can list, read and search the files of
one project. Nothing here can write a file or run a program the model names, and every path is checked after
links are followed, so the chat can't read outside the project. It runs on its own: `python -I reader.py <project>`.
"""
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

READ_LINES, READ_CHARS = 600, 60000
LISTED, MATCHES = 400, 80
BIG = 2_000_000  # bytes; larger files aren't searched
SEARCH_SECONDS = 10
HIDDEN = (".git", ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*")  # not the chat's business
SHOWN = (".env.example", ".env.sample")
SKIPPED = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", "target", ".next"}  # only without git

TOOLS = [
    {"name": "list_files", "description": "List the project's files under a folder (the ones git doesn't ignore).",
     "inputSchema": {"type": "object", "properties": {"folder": {"type": "string", "description": "relative to the project; leave out for all of it"}}}},
    {"name": "read_file", "description": f"Read a text file, up to {READ_LINES} lines at a time, with line numbers.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer", "description": "first line, from 1"}},
                     "required": ["path"]}},
    {"name": "search", "description": "Find lines matching a regular expression (case ignored) in the project's files.",
     "inputSchema": {"type": "object", "properties": {"pattern": {"type": "string"}, "folder": {"type": "string"}}, "required": ["pattern"]}},
]
for tool in TOOLS:
    tool["annotations"] = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


class No(Exception):
    """Said to the model as the tool's answer."""


class Project:
    def __init__(self, folder):
        self.root = Path(folder).resolve(strict=True)

    def inside(self, given):
        """The real path of something in the project. Links are followed first, so none can lead out of it."""
        if not isinstance(given, str) or "\0" in given:
            raise No("Give a path as text.")
        try:
            path = (self.root / (given or ".")).resolve()
            parts = path.relative_to(self.root).parts
        except (ValueError, OSError, RuntimeError):
            raise No(f"'{given}' is outside this project. You can only read files in it.")
        if any(hidden(part) for part in parts):
            raise No(f"'{given}' may hold secrets or git's own data, so it isn't shown here.")
        return path

    def files(self, folder):
        try:
            found = subprocess.run(["git", "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=folder,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            names = [n for n in found.stdout.decode(errors="replace").split("\0") if n] if found.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            names = None
        if names is None:
            names = []
            for at, folders, here in os.walk(folder):
                folders[:] = sorted(f for f in folders if f not in SKIPPED)
                names += [os.path.relpath(os.path.join(at, n), folder) for n in sorted(here)]
        out = []
        for name in dict.fromkeys(names):
            shown = os.path.relpath(os.path.join(folder, name), self.root)
            if not any(hidden(part) for part in Path(shown).parts):
                out.append(shown)
        return out

    def list_files(self, folder="."):
        path = self.inside(folder)
        if not path.is_dir():
            raise No(f"'{folder}' isn't a folder in this project.")
        names = self.files(path)
        if len(names) <= LISTED:
            return "\n".join(names) or "(no files)"
        counts = {}  # too many to list: how many files each folder below has
        for name in names:
            top = Path(name).relative_to(path.relative_to(self.root)).parts
            key = top[0] + ("/" if len(top) > 1 else "")
            counts[key] = counts.get(key, 0) + 1
        return f"{len(names)} files. List one of these folders to see more:\n" + "\n".join(
            f"{k}  ({n} files)" if k.endswith("/") else k for k, n in sorted(counts.items())[:LISTED])

    def read_file(self, path, start=1):
        real = self.inside(path)
        if not real.is_file():
            raise No(f"There's no file '{path}' in this project.")
        with open(real, "rb") as f:
            raw = f.read(20 * BIG)
        if b"\0" in raw[:8000]:
            raise No(f"'{path}' isn't text.")
        rows = raw.decode(errors="replace").splitlines()
        first = max(1, start if isinstance(start, int) else 1)
        out, size = [], 0
        for n, row in enumerate(rows[first - 1:first - 1 + READ_LINES], first):
            size += len(row)
            if size > READ_CHARS:
                out.append(f"{n}\t{row[:2000]}")
                break
            out.append(f"{n}\t{row}")
        last = first + len(out) - 1
        return "\n".join(out + ([f"({len(rows)} lines in all; ask again with start={last + 1} for more)"] if last < len(rows) else [])) or "(empty)"

    def search(self, pattern, folder="."):
        path = self.inside(folder)
        try:
            find = re.compile(pattern, re.I)
        except (re.error, TypeError) as e:
            raise No(f"That isn't a regular expression: {e}")
        found, until = [], time.time() + SEARCH_SECONDS
        for name in self.files(path) if path.is_dir() else [os.path.relpath(path, self.root)]:
            try:
                real = self.inside(name)
                if not real.is_file() or real.stat().st_size > BIG:
                    continue
                raw = real.read_bytes()
            except (No, OSError):
                continue  # a link that leads out, or a file that has just gone
            if b"\0" in raw[:8000]:
                continue
            for n, row in enumerate(raw.decode(errors="replace").splitlines(), 1):
                if find.search(row[:1000]):
                    found.append(f"{name}:{n}: {row.strip()[:200]}")
                if len(found) >= MATCHES:
                    return "\n".join(found + [f"(the first {MATCHES}; search a folder or a longer pattern for the rest)"])
                if time.time() > until:
                    return "\n".join(found + ["(stopped after 10 seconds; search a smaller folder)"])
        return "\n".join(found) or "(no matches)"


def hidden(name):
    name = name.lower()
    return name not in SHOWN and any(fnmatch.fnmatchcase(name, p) for p in HIDDEN)


def answer(project, call):
    """The reply to one message, or None when it wants none."""
    if not isinstance(call, dict) or "id" not in call or "method" not in call:
        return None
    reply, method, params = {"jsonrpc": "2.0", "id": call["id"]}, call["method"], call.get("params") or {}
    if method == "initialize":
        return dict(reply, result={"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "baton-project", "version": "1"}})
    if method == "ping":
        return dict(reply, result={})
    if method == "tools/list":
        return dict(reply, result={"tools": TOOLS})
    if method != "tools/call":
        return dict(reply, error={"code": -32601, "message": "Method not found"})
    name, args = params.get("name"), params.get("arguments") or {}
    tool = next((t for t in TOOLS if t["name"] == name), None)
    try:
        if not tool or not isinstance(args, dict) or set(args) - set(tool["inputSchema"]["properties"]) or set(tool["inputSchema"].get("required", [])) - set(args):
            raise No("There's no such tool, or it doesn't take that.")
        text, wrong = getattr(project, name)(**args), False
    except No as e:
        text, wrong = str(e), True
    except OSError as e:
        text, wrong = f"Can't read that: {e.strerror}", True
    return dict(reply, result={"content": [{"type": "text", "text": text}], "isError": wrong})


def main():
    project = Project(sys.argv[1])
    for line in sys.stdin:
        try:
            said = answer(project, json.loads(line))
        except ValueError:
            continue
        if said:
            print(json.dumps(said), flush=True)


if __name__ == "__main__":
    main()
