"""Small real pictures for tests, and a client that adds them the way the page does."""
import base64
import json
import struct
import zlib

from test_chats import ChatTest


def png(width=8, height=6, color=(200, 30, 30)):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    rows = (b"\0" + bytes(color) * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


SMALL = {k: base64.b64decode(v) for k, v in {
    "jpg": (
        "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDACgcHiMeGSgjISMtKygwPGRBPDc3PHtYXUlkkYCZlo+AjIqgtObDoKrarYqMyP/L2u71////m8H////6/+b9//j/"
        "2wBDASstLTw1PHZBQXb4pYyl+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj4+Pj/wAARCAAGAAgDASIAAhEBAxEB/8QA"
        "HwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK"
        "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG"
        "x8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
        "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOE"
        "hYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwCtRRRWR6B/"
        "/9k="),
    "webp": (
        "UklGRjQAAABXRUJQVlA4ICgAAABwAQCdASoIAAYABUB8JaACdAFAAAD+54v6qOxyc//BBfxBfxBWAAAA"),
    "gif": (
        "R0lGODdhCAAGAIEAAMgeHgAAAAAAAAAAACwAAAAACAAGAAAIDgABCBxIsKDBgwgTDgwIADs="),
}.items()}
SMALL["png"] = png()


class PictureTest(ChatTest):
    def upload(self, data, want=200, chat="", job="", project=None, headers=None):
        """One picture, sent like the page does. Returns its ticket, or the reason it was refused."""
        where = f"&job={job}" if job else f"&chat={chat}" if chat else ""
        status, _, text = self.ask("POST", f"/api/picture?project={project or self.project.resolve()}{where}", data,
                                   headers={"Content-Type": "application/octet-stream", **(headers or {})})
        self.assertEqual(status, want, text)
        return json.loads(text)["picture" if want == 200 else "error"] if want != 403 else text

    def show(self, text, pictures, chat=None, direct=False, settle=True):
        """Send a message with these pictures. Returns the chat's id."""
        tickets = [self.upload(p, chat=chat or "") for p in pictures]
        chat = self.post("chat/send", chat=chat, text=text, direct=direct, pictures=tickets)["chat"]
        if settle:
            self.settled(chat)
        return chat

    def names(self, chat):
        return [name for m in self.messages(chat) for name in m.get("pictures", [])]

    def given(self, call):
        return [name for name, _, _ in call["pictures"]]


del ChatTest
