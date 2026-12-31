"""Extra tools supplied only to a local worker that may edit the project."""
import fnmatch
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

if __package__:
    from . import config, reader
else:
    import config
    import reader

MAX_FILE = 512 * 1024
TARGET = re.compile(r"python3 -m unittest (?:[A-Za-z_]\w*\.)*test\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)


def schema(name, description, *fields):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": {k: {"type": "string"} for k in fields}, "required": list(fields)}}


EXTRA = [
    schema("edit_file", "Replace one exact, unique piece of text in a relative project file. Empty old creates a new file.",
           "path", "old", "new"),
    schema("save_progress", "Save the full contents of this job's note.md or tasks.md.", "file", "content"),
    schema("run_command", "Try one approved python3 -m unittest test_module command. No shell or flags.", "command"),
]


@contextmanager
def directory(root, parts=()):
    """Keep the checked folder open so replacing a parent with a link can't redirect a write."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def write(folder, name, data, mode=None, before=None, check_parent=None):
    """Publish only complete writes. A creation may never replace an existing file."""
    tmp = ".baton-" + secrets.token_hex(12)
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=folder), "wb") as f:
        try:
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            if check_parent:
                check_parent()
            if mode is None:
                os.link(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
                return
            if before:
                now = os.stat(name, dir_fd=folder, follow_symlinks=False)
                if not os.path.samestat(now, before) or now.st_ctime_ns != before.st_ctime_ns:
                    raise reader.No("File changed while editing. Read it again.")
            os.replace(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=folder)


def permitted(path, paths):
    """Only a trailing slash gives a project permission descendants."""
    return (config.trial_path(path) and not path.endswith("/") and isinstance(paths, list)
            and any(config.trial_path(p) and (path.startswith(p) if p.endswith("/") else path == p) for p in paths))


def edit(root, path, old, new, *, scoped=False):
    relative = Path(path)
    if (not relative.parts or relative.is_absolute() or ".." in relative.parts or any(p.startswith(".") for p in relative.parts)
            or not path.isprintable() or len(path) > 500 or "\0" in new or old == new):
        raise reader.No("Give a relative, non-hidden project path and a change to its text.")
    file = root.inside(path)
    if file != root.root / relative or file.is_symlink():
        raise reader.No("Cannot edit through links.")
    with directory(root.root, relative.parts[:-1]) as folder:
        def check_parent():
            # The descriptor prevents redirection. Also decline to publish a
            # scoped edit in a folder that has since moved out of scope.
            with directory(root.root, relative.parts[:-1]) as current:
                if not os.path.samestat(os.fstat(current), os.fstat(folder)):
                    raise reader.No("Parent folder changed while editing.")

        info, data = None, new.encode()
        if old:
            info = os.stat(file.name, dir_fd=folder, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.access(file.name, os.W_OK, dir_fd=folder):
                raise reader.No("Only writable, ordinary text files can be edited.")
            fd = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as f:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise reader.No("File changed while editing. Read it again.")
                raw = f.read(MAX_FILE + 1)
            if len(raw) > MAX_FILE or b"\0" in raw:
                raise reader.No("Only text files up to 512 KiB can be edited.")
            text = raw.decode()
            if text.count(old) != 1:
                raise reader.No("Old text must match exactly once. Check the current file.")
            data = text.replace(old, new, 1).encode()
        if len(data) > MAX_FILE:
            raise reader.No("Result exceeds the 512 KiB file limit.")
        write(folder, file.name, data, info.st_mode & 0o777 if info else None, info, check_parent if scoped else None)


def matches(rules, command, deny=False):
    for rule in rules:
        if rule in ("Bash", "*"):
            return True
        if rule.startswith("Bash(") and rule.endswith(")"):
            pattern = rule[5:-1].replace(":*", " *")
            if (fnmatch.fnmatchcase(command, pattern) or command == pattern.removesuffix(" *")
                    or deny and command.startswith(pattern + " ")):
                return True
    return False


# A new, isolated interpreter loads only the standard library before applying the
# sandbox. No project code runs if it cannot be installed. In particular the
# HTTP connection and the parent's environment are never available to a test.
TEST = """
import ctypes, os, resource, sys, unittest
resource.setrlimit(resource.RLIMIT_FSIZE, (65536, 65536))
resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
project = os.getcwd()
sandbox = ctypes.CDLL('/usr/lib/libsandbox.dylib')
if sandbox.sandbox_init(sys.argv.pop(1).encode(), 0, None) != 0:
    sys.exit(2)
if os.access('.', os.W_OK) or os.access('/dev/null', os.R_OK):
    sys.exit(2)
print('confined', flush=True)
sys.path.insert(0, project)
unittest.main(module=None)
"""


def profile_for(root):
    """Only verified Python sources and their directories. No dynamic path patterns."""
    source = {root.root}
    for name in root.files(root.root):
        if not name.endswith(".py") or any(p.startswith(".") for p in Path(name).parts):
            continue
        try:
            file = root.inside(name)
            if file != root.root / name or not file.is_file() or file.stat().st_nlink != 1:
                continue
        except (reader.No, OSError):
            continue
        while file != root.root:
            source.add(file)
            file = file.parent
        if len(source) > 1000:
            return None
    literals = " ".join(f"(literal {json.dumps(str(path))})" for path in source)
    if len(literals) > 100000:
        return None
    return f"""(version 1)
(deny default)
(allow sysctl-read)
(allow file-read* file-map-executable (subpath "/System/Library") (subpath "/usr/lib")
       (subpath {json.dumps(str(Path(sys.base_prefix) / "lib"))}))
(allow file-read* {literals})
(deny file-read* (subpath {json.dumps(str(root.keep_out))}))
"""


def run_command(root, rules, command):
    """(output, failed, blocked). No fallback to an unconfined command."""
    if (len(command) > 300 or not TARGET.fullmatch(command) or matches(rules["deny"], command, deny=True)
            or not matches(rules["allow"], command)):
        return "Not run: command denied by policy.", True, True
    unavailable = "Not run: a verified read-only macOS sandbox is unavailable.", True, True
    if sys.platform != "darwin" or root.kept(root.root):
        return unavailable
    profile = profile_for(root)
    if not profile:
        return "Not run: too many paths for the test sandbox.", True, True
    cmd = [sys.executable, "-I", "-B", "-S", "-c", TEST, profile, command.split()[-1]]
    try:
        with tempfile.TemporaryFile() as log:
            result = subprocess.run(cmd, cwd=root.root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    env={"BATON_WORKER": "1", "PATH": "/usr/bin:/bin"}, timeout=60)
            log.seek(0)
            if log.readline(100) != b"confined\n":
                return unavailable
            output = log.read(65536).decode(errors="replace")
    except OSError:
        return unavailable
    except subprocess.TimeoutExpired:
        return "Test timed out after 60 seconds.", True, False
    # A test name or assertion mentioning the sandbox isn't a permission error.
    # Keep real failures visible even when another test hit a restriction.
    errors = re.findall(r"^(?:PermissionError|OSError): \[Errno (?:1|13|30)\]", output, re.M)
    blocked = bool(errors and output.rstrip().endswith(f"FAILED (errors={len(errors)})"))
    return output[-4000:], result.returncode != 0, blocked


def tools(root, folder, rules, schemas, read, send):
    edits = rules.get("edits")

    def dispatch(name, args):
        try:
            if name == "edit_file":
                path = args["path"]
                if edits != "project":
                    if (not isinstance(edits, dict) or not isinstance(edits.get("targets"), list)
                            or path not in edits["targets"] or not permitted(path, edits.get("paths"))):
                        if send:
                            send({"type": "ollama.scope_refused"})
                        raise reader.No("Outside the approved files for this job.")
                edit(root, path, args["old"], args["new"], scoped=edits != "project")
                return "Edited.", False
            if name == "save_progress":
                if args["file"] not in ("note.md", "tasks.md") or len(args["content"].encode()) > 8000:
                    raise reader.No("Only note.md or tasks.md, up to 8000 bytes.")
                with directory(folder) as target:
                    write(target, args["file"], args["content"].encode(), 0o600)
                return "Saved.", False
            if name == "run_command":
                output, failed, blocked = run_command(root, rules, args["command"])
                send({"type": "ollama.command", "command": args["command"][:500], "failed": failed,
                      "blocked": blocked, "output": output})
                return output, failed
            return read(name, args)
        except (reader.No, OSError, ValueError) as e:
            return f"Tool refused: {e}", True

    return [*schemas, *EXTRA], dispatch
