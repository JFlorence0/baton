"""Pictures you add in `baton app`: what counts as one, and the files baton keeps them in.

A picture is judged by its bytes, never by the name or type it came with, and baton names every file itself. One
that was only just uploaded waits in ~/.baton/chats/waiting/ until the message it's for is sent. Then it moves to
its chat's own folder, ~/.baton/chats/<chat id>/, and a job gets its own copies, in its run folder.
"""
import os
import re
import secrets
import struct
import threading
import time
from pathlib import Path

KINDS = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
MOST = 8           # in one message, and the most a new chat session is given
SIDE = 2000        # pixels on the long side; the page shrinks larger ones before it sends them
BYTES = 2_500_000  # one picture; eight of these still fit in one request to a model
WAITS = 3600       # seconds an upload is kept for a message that never came
NAME = re.compile(r"picture-\d+-[0-9a-f]{4}\.(png|jpg|webp|gif)")


class NotAPicture(Exception):
    """Why a file isn't taken, in words for you."""


def look(data):
    """The kind of picture these bytes really are: 'png', 'jpg', 'webp' or 'gif'. Raises NotAPicture."""
    return inspect(data)[0]


def inspect(data, most=BYTES, side=SIDE):
    """(kind, (width, height)) of these bytes. most: the largest size in bytes, side: the most pixels on the long side;
    None switches either limit off. Raises NotAPicture."""
    if not data:
        raise NotAPicture("That file is empty.")
    if most is not None and len(data) > most:
        raise NotAPicture(f"That picture is too big: {len(data) / 1e6:.1f} MB, and the limit is {most / 1e6:.1f} MB.")
    kind = next((k for k, start in (("png", b"\x89PNG\r\n\x1a\n"), ("jpg", b"\xff\xd8\xff"), ("gif", b"GIF87a"), ("gif", b"GIF89a")) if data.startswith(start)),
                "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)
    if not kind:
        raise NotAPicture("That isn't a PNG, JPEG, WebP or GIF picture.")
    try:
        size = {"png": _png, "jpg": _jpg, "webp": _webp, "gif": _gif}[kind](data)
    except (struct.error, IndexError):
        size = None  # it ends in the middle
    if not size or not all(size):
        raise NotAPicture("That picture is damaged, so it can't be read.")
    if side is not None and max(size) > side:
        raise NotAPicture(f"That picture is {max(size)} pixels on its long side, and the limit is {side}.")
    return kind, tuple(size)


def _png(data):
    """(width, height), with every chunk there up to the end, or None."""
    at, size, body = 8, None, False
    while True:
        length, name = struct.unpack(">I4s", data[at:at + 8])
        if at + 12 + length > len(data):
            return None
        if name == b"IHDR":
            size = struct.unpack(">II", data[at + 8:at + 16])
        body = body or name == b"IDAT"
        if name == b"IEND":
            return size if body else None
        at += 12 + length


def _jpg(data):
    at = 2
    while True:
        while data[at] == 0xFF and data[at + 1] == 0xFF:
            at += 1  # filling
        if data[at] != 0xFF:
            return None
        mark, length = data[at + 1], struct.unpack(">H", data[at + 2:at + 4])[0]
        if 0xC0 <= mark <= 0xCF and mark not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[at + 5:at + 9])
            return (width, height) if data.rfind(b"\xff\xd9") > at else None
        if mark in (0xD9, 0xDA) or length < 2:
            return None
        at += 2 + length


def _webp(data):
    if struct.unpack("<I", data[4:8])[0] + 8 > len(data):
        return None
    name, body = data[12:16], data[20:]
    if name == b"VP8X":
        return tuple(int.from_bytes(body[i:i + 3], "little") + 1 for i in (4, 7)) if len(body) > 10 else None
    if name == b"VP8L" and body[0] == 0x2F:
        bits = struct.unpack("<I", body[1:5])[0]
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if name == b"VP8 " and body[3:6] == b"\x9d\x01\x2a":
        return tuple(n & 0x3FFF for n in struct.unpack("<HH", body[6:10]))
    return None


def _gif(data):
    def table(flags):  # a color table's size, if there is one
        return 3 << (flags & 7) + 1 if flags & 0x80 else 0
    at, drawn = 13 + table(data[10]), False
    while data[at] != 0x3B:  # the end
        if data[at] == 0x2C:
            at, drawn = at + 11 + table(data[at + 9]), True
        elif data[at] == 0x21:
            at += 2
        else:
            return None
        while data[at]:  # its blocks, each starting with its length
            at += data[at] + 1
        at += 1
    return struct.unpack("<HH", data[6:10]) if drawn else None


def read(path):
    """(kind, bytes) of a picture file. Raises NotAPicture when it's gone or isn't one."""
    try:
        with open(path, "rb") as f:
            data = f.read(BYTES + 1)
    except OSError as e:
        raise NotAPicture(f"The picture {Path(path).name} can't be read: {e.strerror}.")
    return look(data), data


def load(paths):
    """[(name, bytes)] for a job, from the files the app or `--picture` names. A picture from a chat keeps its name."""
    out = []
    for path in paths:
        kind, data = read(path)
        name = Path(path).name
        out.append((name if NAME.fullmatch(name) and name.endswith("." + kind) else new_name(len(out) + 1, kind), data))
    return out


def save(path, data):
    """A new file only you can read. Never writes over one that's there."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)


def new_name(number, kind):
    return f"picture-{number}-{secrets.token_hex(2)}.{kind}"


def number_of(name):
    return int(name.split("-")[1])


def media_type(name):
    return KINDS[str(name).rsplit(".", 1)[1]]


def private_folder(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


class Waiting:
    """Uploads whose message hasn't been sent yet. Each is for one chat (or a new one) or one job, in one project."""

    def __init__(self, folder):
        self.lock = threading.RLock()
        self.folder = private_folder(folder)
        for left in self.folder.iterdir():  # from a page that a restart closed: nothing can send these now
            if left.is_file():
                left.unlink(missing_ok=True)
        self.all = {}  # ticket -> {"for", "path", "at"}

    def add(self, data, where):
        kind = look(data)
        ticket = secrets.token_hex(16)
        path = self.folder / f"{ticket}.{kind}"
        with self.lock:
            for old in [t for t, w in self.all.items() if time.time() - w["at"] > WAITS]:
                self.drop([old])
            save(path, data)
            self.all[ticket] = {"for": where, "path": path, "at": time.time()}
        return ticket

    def paths(self, tickets, where):
        """The files behind these tickets, if every one was uploaded for exactly this place."""
        if not isinstance(tickets, list) or len(tickets) > MOST:
            raise NotAPicture(f"A message can have at most {MOST} pictures.")
        with self.lock:
            found = [self.all.get(t) if isinstance(t, str) else None for t in tickets]
        if len(set(map(str, tickets))) < len(tickets) or not all(w and w["for"] == where for w in found):
            raise NotAPicture("One of those pictures isn't for this chat, or was sent already. Add it again.")
        return [w["path"] for w in found]

    def drop(self, tickets):
        with self.lock:
            for t in tickets:
                waited = self.all.pop(t, None)
                if waited:
                    waited["path"].unlink(missing_ok=True)
