"""Replace the socket beneath HTTPConnection. Even subprocess tests stay offline."""
import io
import json
import os
import socket
import sys
import time
from pathlib import Path


trace = None


class Socket:
    def __init__(self, address, timeout, *args, **kwargs):
        assert address == ("127.0.0.1", 11434) and 1 <= timeout <= 900
        self.address = address
        self.raw = bytearray()

    def getpeername(self):
        return self.address

    def setsockopt(self, *args):
        pass

    def close(self):
        pass

    def sendall(self, data):
        self.raw.extend(data)

    def makefile(self, mode):
        headers, body = self.raw.split(b"\r\n\r\n", 1)
        row = json.dumps([headers.decode(), json.loads(body)])
        if trace:
            with trace.open("a") as log:
                print(row, file=log)
        else:
            print(row, file=sys.stderr, flush=True)
        reply = next(replies)
        if reply == "timeout":
            raise socket.timeout()
        if reply == "hang":
            time.sleep(60)
        if reply == "disconnect":
            return io.BytesIO()
        status, content, data = reply
        head = (f"HTTP/1.1 {status} Test\r\nContent-Type: {content}\r\nTransfer-Encoding: chunked\r\n"
                "Location: https://example.invalid/redirect\r\n\r\n").encode()
        data = data.encode()
        # Chunk boundaries need not match JSON lines.
        pieces = [data[:13], data[13:]] if len(data) > 13 else [data]
        chunks = b"".join(b"%x\r\n" % len(p) + p + b"\r\n" for p in pieces if p)
        return io.BufferedReader(io.BytesIO(head + chunks + b"0\r\n\r\n"))


if __name__ == "__main__":
    socket.create_connection = Socket
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from baton import ollama

    assert sys.flags.isolated and os.environ["BATON_WORKER"] == "1"
    if sys.argv[1] == "--trace":
        trace = Path(sys.argv[2])
        del sys.argv[1:3]
    replies = iter(json.loads(Path(sys.argv.pop(1)).read_text()))
    sys.exit(ollama.main())
