"""Validated composer requests for literal replacement and scoped file questions."""
import json
import re
import unicodedata

from . import config, ollama_worker, reader

MAX_TARGETS = 12
MAX_TEXT = 12000
MAX_ARGUMENT = 100000
DIGEST = re.compile(r"[0-9a-f]{64}")


def valid_paths(paths):
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_TARGETS:
        return False
    if not all(config.trial_path(p) and len(p) <= 500 and not p.endswith("/")
               and not p.startswith("-") and not any(reader.hidden(part) for part in p.split("/")) for p in paths):
        return False
    return len({unicodedata.normalize("NFC", p).casefold() for p in paths}) == len(paths)


def size(text):
    try:
        return len(text.encode()) if isinstance(text, str) and "\0" not in text else MAX_TEXT + 1
    except UnicodeError:
        return MAX_TEXT + 1


def valid_change(old, new):
    return bool(old) and old != new and size(old) + size(new) <= MAX_TEXT


def prepare(project, keep_out, request):
    if not isinstance(request, dict) or not valid_paths(request.get("paths")):
        raise config.ConfigError(f"Give up to {MAX_TARGETS} distinct literal paths to existing files in this project.")
    kind, paths = request.get("kind"), request["paths"]
    root = reader.Project(project, keep_out)
    try:
        if kind == "explain" and set(request) == {"kind", "paths", "question"}:
            question = request["question"]
            if size(question) > MAX_TEXT or not question.strip():
                raise config.ConfigError("Give a question of up to 12,000 bytes.")
            for path in paths:
                reader.only_file(root, path)
            return request
        if kind == "replace" and set(request) == {"kind", "paths", "old", "new"}:
            old, new = request["old"], request["new"]
            if not valid_change(old, new):
                raise config.ConfigError("Give nonempty old text and different new text, up to 12,000 bytes combined.")
            files = {}
            for path in paths:
                files[path] = ollama_worker.snapshot(root, path, old, new)
            return dict(version=1, old=old, new=new, files=files)
    except (OSError, reader.No, UnicodeError) as e:
        raise config.ConfigError(f"{path}: {e}") from e
    raise config.ConfigError("Unknown or malformed composer action.")


def argument(exact):
    return "--exact-replacement=" + json.dumps(exact, ensure_ascii=False)


def is_exact(message):
    return any(flag.startswith("--exact-replacement=") for flag in message["flags"])


def decode(value):
    if len(value) > MAX_ARGUMENT:
        raise ValueError("Replacement is too large.")
    exact = json.loads(value)
    if not isinstance(exact, dict) or set(exact) != {"version", "old", "new", "files"} or exact["version"] != 1:
        raise ValueError("Invalid replacement.")
    files = exact["files"]
    if not isinstance(files, dict) or not valid_paths(list(files)) or not valid_change(exact["old"], exact["new"]):
        raise ValueError("Invalid replacement.")
    for value in files.values():
        if (not isinstance(value, dict) or set(value) != {"sha256", "expected", "mode", "file", "parent"} or
                not all(isinstance(value[k], str) and DIGEST.fullmatch(value[k]) for k in ("sha256", "expected")) or
                type(value["mode"]) is not int or not 0 <= value["mode"] <= 0o7777 or
                not all(isinstance(value[k], list) and len(value[k]) == n and all(type(i) is int for i in value[k])
                        for k, n in (("file", 3), ("parent", 2)))):
            raise ValueError("Invalid replacement snapshot.")
    return exact


def task(exact):
    return ("Replace the exact old text once in each of these files:\n" + "\n".join(exact["files"])
            + "\n\nOld text:\n" + exact["old"] + "\n\nNew text:\n" + exact["new"]
            + "\n\nAcceptance checks: Each complete file must match the prescribed replacement, with its mode preserved.")


def target_state(root, path, saved):
    current = ollama_worker.snapshot(root, path)
    if all(saved[k] == v for k, v in current.items()):
        return "pending"
    if (current["sha256"] == saved["expected"] and current["mode"] == saved["mode"]
            and current["parent"] == saved["parent"]):
        return "complete"
    raise reader.No(f"{path} changed since submission.")


def pending(root, exact, completed=()):
    left = []
    for path, saved in exact["files"].items():
        state = target_state(root, path, saved)
        if state == "pending":
            left.append(path)
        elif path not in completed:
            raise reader.No(f"{path} changed since submission.")
    return left


def verify(root, exact):
    for path, saved in exact["files"].items():
        if target_state(root, path, saved) != "complete":
            raise reader.No(f"{path} still needs the exact replacement.")
