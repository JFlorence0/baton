"""S3 uploads, without anything about chats: which file may go, where to, the aws command, how it ended, whether the
public address shows the same bytes, and whether a task asks for an upload at all. Only send() runs aws."""
import errno
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path, PurePosixPath

from . import config, pictures, reader

MOST = 25_000_000  # bytes in one file
TYPES = {"image/webp": ("webp",), "image/png": ("png",), "image/jpeg": ("jpg", "jpeg")}  # content type -> endings
WILDCARDS = "*?[]{}"
LINES, WIDTH = 6, 500  # of an error that's shown
CURL_SECONDS = 60  # for one fetch, at most
SEND_SECONDS = 300 # for aws, at most
ATTACHED = Path("/private/tmp")  # where Claude Code keeps the pictures of its chats, in claude-<your user id>/
WINDOW = 20        # seconds after which no further fetch is started
pause = time.sleep  # between fetches; tests replace it


class Problem(Exception):
    """Why something isn't done, in words for you."""


def take(given, project, attached=False):
    """The one file `given` names, read once: a path in the project, ~/Downloads/..., or a full path inside either.
    attached: also the full path of a picture attached to one of this project's Claude Code chats.
    Returns {"path", "file" (as shown, with ~), "name", "data", "sha256", "size", "width", "height", "type"}."""
    if not isinstance(given, str) or not given:
        raise Problem("Name the file to upload.")
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in given):
        raise Problem("That file name has control characters in it.")
    root, parts, downloads = (attached and _attachment(given, project)) or _place(given, project)
    shown = _shown(root.joinpath(*parts))
    for part in parts:
        if any(c in part for c in WILDCARDS):
            raise Problem(f"{shown}: name one file, without the characters * ? [ ] {{ }}.")
        if part.startswith(".") or reader.hidden(part):
            raise Problem(f"{shown}: hidden files and folders aren't uploaded.")
    try:
        data = _read(root, parts, shown)
    except FileNotFoundError:
        raise Problem(f"There's no file at {shown}.")
    except OSError as e:
        if downloads and e.errno in (errno.EPERM, errno.EACCES):
            raise Problem("macOS isn't letting Baton read your Downloads folder. Allow it in System Settings, under "
                          "Privacy & Security, then Files and Folders, and try again.")
        raise Problem(f"{shown} can't be read: {e.strerror}.")
    try:
        kind, (width, height) = pictures.inspect(data, most=None, side=None)
    except pictures.NotAPicture as e:
        raise Problem(f"{shown}: {e}")
    if kind == "gif":
        raise Problem(f"{shown} is a GIF. Only WebP, PNG and JPEG pictures are uploaded.")
    content = pictures.KINDS[kind]
    if _ending(parts[-1]) not in TYPES[content]:
        raise Problem(f"{shown} is really a {kind.upper()} picture, so its name should end in .{kind}.")
    return {"path": str(root.joinpath(*parts)), "file": shown, "name": parts[-1], "data": data,
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "width": width, "height": height, "type": content}


def _attachment(given, project):
    """What _place() gives, for <ATTACHED>/claude-<uid>/<the project, as Claude Code writes it>/<session>/images/<name>, else None."""
    path = PurePosixPath(given)
    if ".." in path.parts:
        return None
    name = re.sub(r"[^A-Za-z0-9]", "-", str(Path(project).resolve()))
    root = ATTACHED / f"claude-{os.getuid()}" / name
    for written in (root, Path("/tmp") / root.relative_to(ATTACHED)):  # /tmp is a link to /private/tmp
        if path.is_relative_to(written):
            parts = path.relative_to(written).parts
            try:
                # /private/tmp is shared, so both folders have to be yours, and real folders
                ours = all(stat.S_ISDIR(i.st_mode) and i.st_uid == os.getuid() for i in (root.parent.lstat(), root.lstat()))
            except OSError:
                return None
            if ours and len(parts) == 3 and parts[1] == "images":
                return root, parts, False
    return None


def _place(given, project):
    """(root, the parts below it, whether it's in Downloads). Only the two roots are resolved: nothing below them is."""
    try:
        home = Path.home()
        inside = Path(project).resolve(strict=True)
        downloads = (home / "Downloads").resolve()
    except (OSError, RuntimeError) as e:
        raise Problem(f"The project folder or Downloads can't be found: {e}.")
    path = PurePosixPath(given)
    if ".." in path.parts:
        raise Problem(f"{given}: a path with '..' in it isn't taken.")
    # each root as it really is, and as it may be written
    roots = [(inside, inside), (Path(os.path.abspath(project)), inside),
             (downloads, downloads), (home / "Downloads", downloads)]
    if path.parts[:1] == ("~",):  # a name like ~cover.png is only a name
        if path.parts[:2] != ("~", "Downloads"):
            raise Problem(f"{given}: from your home folder, only ~/Downloads/... is taken.")
        root, parts = downloads, path.parts[2:]
    elif path.is_absolute():
        found = [(written, real) for written, real in roots if path.is_relative_to(written)]
        if not found:
            raise Problem(f"{given} isn't in this project or in ~/Downloads.")
        written, root = max(found, key=lambda pair: len(pair[0].parts))
        parts = path.relative_to(written).parts
    else:
        root, parts = inside, path.parts
    if not parts:
        raise Problem(f"{given} is a folder. Name one file.")
    return root, parts, root == downloads or root.joinpath(*parts).is_relative_to(downloads)


def _read(root, parts, shown):
    """The bytes of the regular file at these parts below root, opening each one without following links."""
    with reader.directory(root) as top:
        folder = os.dup(top)
        try:
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                info = os.stat(part, dir_fd=folder, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise Problem(f"{shown} goes through a link, and links aren't followed.")
                if not last:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                    os.close(folder)
                    folder = child
            if stat.S_ISDIR(info.st_mode):
                raise Problem(f"{shown} is a folder. Name one file.")
            if not stat.S_ISREG(info.st_mode):
                raise Problem(f"{shown} isn't an ordinary file.")
            if info.st_nlink != 1:
                raise Problem(f"{shown} is a hard link, and links aren't taken.")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as f:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise Problem(f"{shown} changed while it was being opened. Try again.")
                data = f.read(MOST + 1)
        finally:
            os.close(folder)
    if len(data) > MOST:
        raise Problem(f"{shown} is too big: the limit is {MOST // 1_000_000} MB.")
    return data


def _shown(path):
    try:
        return "~/" + path.relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return str(path)


def _ending(name):
    return name.rpartition(".")[2].lower() if "." in name else ""


def destination(cfg, to, name, type):
    """{"bucket", "key", "to", "public", "cache_control" (None when not set)} for putting a file of this content type at `to`.
    A `to` ending in / gets `name`."""
    if not isinstance(to, str) or not to.startswith("s3://"):
        raise Problem("The destination should look like s3://bucket/folder/name.")
    if to.endswith("/"):
        to += name
    entry = config.upload_destination(cfg, to)
    if not entry:
        raise Problem(f"Nothing can be uploaded to {to}: upload_destinations in .baton.json doesn't list it.")
    bucket, _, key = to.removeprefix("s3://").partition("/")
    if not all(config.FOLDER_PART.fullmatch(part) for part in key.split("/")):
        raise Problem(f"{to}: each part of the name may use only A-Z a-z 0-9 . _ - and can't start with '.' or '-'.")
    if _ending(key.rpartition("/")[2]) not in TYPES.get(type, ()):
        raise Problem(f"{to} should end in .{TYPES[type][0]}, to fit the file." if type in TYPES else
                      "Only WebP, PNG and JPEG pictures are uploaded.")
    return {"bucket": bucket, "key": key, "to": to, "public": entry["public_address"] + to[len(entry["prefix"]):],
            "cache_control": entry.get("cache_control")}


def command(bucket, key, file, type, replace=False, cache_control=None):
    """The aws command as separate arguments. Unless replace, S3 itself refuses to write over a file. Never an ACL.
    Pass destination()'s cache_control along, so a file gets the same one however it's uploaded."""
    argv = [os.environ.get("BATON_AWS") or "aws", "s3api", "put-object", "--bucket", bucket, "--key", key,
            "--body", str(file), "--content-type", type, "--no-cli-pager", "--no-cli-auto-prompt"]
    if cache_control:
        argv += ["--cache-control", cache_control]
    return argv if replace else argv + ["--if-none-match", "*"]


def send(argv):
    """Run command()'s aws and wait for it. What outcome() reads: {"code", "stopped", "problem", "output"}."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=SEND_SECONDS)
    except subprocess.TimeoutExpired:
        return {"code": None, "stopped": True, "problem": f"aws took longer than {SEND_SECONDS // 60} minutes.", "output": ""}
    except OSError as e:
        return {"code": None, "stopped": False, "problem": f"{argv[0]} can't be started: {e.strerror}.", "output": ""}
    return {"code": done.returncode, "stopped": False, "problem": "", "output": done.stdout.decode("utf-8", "replace")}


def outcome(ending):
    """How an upload went, from terminals.ending(): 'sent', 'exists', or ('failed', the error's last lines)."""
    code, output, problem = ending.get("code"), ending.get("output") or "", ending.get("problem")
    if code == 0 and not ending.get("stopped") and not problem:
        return "sent"
    if code and "An error occurred (PreconditionFailed)" in output:
        return "exists"
    lines = [line.strip()[:WIDTH] for line in output.splitlines() if line.strip()][-LINES:]
    if problem:
        lines.insert(0, problem)
    if ending.get("stopped"):
        lines.insert(0, "The upload was stopped before it finished.")
    if not lines:
        lines = [f"aws ended with code {code} and said nothing."]
    if "Unknown options" in output and "--if-none-match" in output:
        lines.append("The AWS command line tool needs updating: this version doesn't know --if-none-match.")
    return "failed", "\n".join(lines)


def same(public, data, tries=4):
    """None when the public address shows exactly these bytes, else why not. Tries over about 15 seconds."""
    seconds = min(CURL_SECONDS, 10 + len(data) // 500_000)  # for one fetch: a bigger file gets longer
    argv = [os.environ.get("BATON_CURL") or "curl", "-q",  # -q has to come first: no .curlrc
            "--globoff",  # {} and [] in the address are only characters
            "--silent", "--show-error", "--fail", "--proto", "=https", "--max-redirs", "0",
            "--connect-timeout", "10", "--max-time", str(seconds), "--max-filesize", str(len(data)),
            "--user-agent", "baton", "--write-out", "%{stderr}\nbaton-status=%{http_code}\n", "--url", public]
    different = "A different file is shown at the public address, perhaps a cached copy."
    why = "The public address wasn't checked."
    began = time.monotonic()
    for attempt in range(tries):
        if attempt:
            wait = min(2 ** attempt, 8)
            if time.monotonic() - began + wait > WINDOW:  # slow answers have used up the time
                break
            pause(wait)
        try:
            code, body, said = _fetch(argv, len(data), seconds + 5)
        except OSError as e:
            return f"curl can't be started: {e.strerror}."
        status = re.search(r"baton-status=(\d+)", said)
        said = re.sub(r"baton-status=\d+", "", said).strip()[-WIDTH:]
        if code == 63 or len(body) > len(data):  # bigger than what was sent
            why = different
        elif code is None:
            why = "curl took too long to answer."
        elif code:
            why = said or f"curl ended with code {code}."
        elif status and status[1].startswith("3"):
            why = f"The public address redirects somewhere else (HTTP {status[1]}), and Baton doesn't follow that."
        elif body == data:
            return None
        else:
            why = different
    return why


def _fetch(argv, most, seconds):
    """(exit code, or None when it had to be ended for taking too long; the body; what it said). Never keeps more than
    most + 1 bytes of the body: an older curl's --max-filesize misses one whose length isn't announced."""
    late = threading.Event()
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as running:
            def end():
                late.set()
                running.kill()

            timer = threading.Timer(seconds, end)
            timer.start()
            try:
                body = running.stdout.read(most + 1)
                if len(body) > most:
                    running.kill()
                running.wait()
            finally:
                timer.cancel()
        errors.seek(0)
        said = errors.read(64_000).decode("utf-8", "replace")
    return None if late.is_set() else running.returncode, body, said


ADDRESS = re.compile(r"s3://[^\s\"'`<>“”‘’]*", re.I)
VERB = r"(?:upload|publish|push|put)\b"
NEGATED = re.compile(rf"\b(?:don['’]?t|do\s+not|never)\s+{VERB}", re.I)
ASKS_HOW = re.compile(rf"\bhow\s+(?:to|(?:do|can|should|would)\s+(?:i|we|you))\s+{VERB}", re.I)  # wants words, not an upload
IMAGE = r"\.(?:png|jpe?g|webp|gif)"
# a quote that opens after a space and closes before one, so the apostrophe in "don't" isn't one
QUOTED = re.compile(rf"(?<![^\s(\[:])(?:\"([^\"\n]+{IMAGE})\"|'([^'\n]+{IMAGE})'|`([^`\n]+{IMAGE})`|“([^”\n]+{IMAGE})”|‘([^’\n]+{IMAGE})’)(?!\w)", re.I)
NAMED = re.compile(rf".*[^/]{IMAGE}", re.I)
FILLER = set("""a an and the this these that it them to at in into on up of from for with as is are my our me we i
please now just also then can could would will you go ahead here there following s3 bucket folder address path
upload publish push put image images picture pictures photo photos file files named called downloads""".split())


def _address(task, match):
    """The address without the punctuation around it. A * goes only when it closes one before the address, as in
    **bold**; otherwise it's a wildcard, and stays to be refused."""
    address = match[0].rstrip(".,;:!?)]}")
    before = task[:match.start()]
    stars = len(before) - len(before.rstrip("*"))
    if stars and address.endswith("*" * stars):
        address = address[:-stars].rstrip(".,;:!?)]}")
    return address


def find(task, project, cfg):
    """([{"file", "to"}], only_upload) for a task that literally asks to upload named pictures to one allowed s3://
    address, else ([], False). only_upload: nothing is asked beyond that. Whether a file may go is take()'s to say."""
    nothing = [], False
    addresses = {_address(task, match) for match in ADDRESS.finditer(task)}
    if len(addresses) != 1:
        return nothing
    to = addresses.pop()
    rest = ADDRESS.sub(" ", task)
    if not to.startswith("s3://") or not config.upload_destination(cfg, to):
        return nothing
    key = to.removeprefix("s3://").partition("/")[2]
    if key and not all(config.FOLDER_PART.fullmatch(part) for part in key.removesuffix("/").split("/")):
        return nothing
    files = []

    def quoted(match):
        files.append((match.start(), next(g for g in match.groups() if g)))
        return " " * len(match[0])  # so the places of the others stay

    rest = QUOTED.sub(quoted, rest)
    words = list(rest)
    for match in re.finditer(r"[^\s,;]+", rest):
        token = match[0].lstrip("([<").rstrip(".,;:!?)]>")
        if token.startswith("**"):
            token = token.strip("*")
        if "://" not in token and NAMED.fullmatch(token):
            files.append((match.start(), token))
            words[match.start():match.end()] = " " * len(match[0])
    rest = "".join(words)
    names = list(dict.fromkeys(name for _, name in sorted(files)))
    if not names or not re.search(rf"\b{VERB}", rest, re.I) or NEGATED.search(rest) or ASKS_HOW.search(rest):
        return nothing
    if len(names) > 1 and not to.endswith("/"):
        return nothing
    left = [w for w in re.findall(r"[^\W_]+(?:['’][^\W_]+)?", rest) if w.lower() not in FILLER]
    return [{"file": name, "to": to} for name in names], not left
