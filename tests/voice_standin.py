"""A stand-in for OpenAI's voice service, for tests/ios_fixture.py: one call at a time, whose caller says what the test tells it to."""
import base64
import contextlib
import hashlib
import json
import re
import socket
import struct
import threading


def frame(text):
    """One unmasked text frame, as a server sends it (RFC 6455)."""
    d = text.encode()
    size = bytes([len(d)]) if len(d) < 126 else b"\x7e" + struct.pack(">H", len(d)) if len(d) < 1 << 16 else b"\x7f" + struct.pack(">Q", len(d))
    return b"\x81" + size + d


def frames(f):
    """The frames a client sent, unmasked: (opcode, bytes)."""
    while len(head := f.read(2)) == 2:
        n = head[1] & 127
        n = struct.unpack(">H", f.read(2))[0] if n == 126 else struct.unpack(">Q", f.read(8))[0] if n == 127 else n
        mask = f.read(4)
        yield head[0] & 15, bytes(b ^ mask[i % 4] for i, b in enumerate(f.read(n)))


class Voice:
    def __init__(self):
        self.sock, self.line = socket.create_server(("127.0.0.1", 0)), None
        self.reset()
        threading.Thread(target=self._run, daemon=True).start()

    def reset(self):
        """`read`: what it was told to read aloud. `refuse`: turn the next caller away. `down`: the host can't reach it."""
        self.hang_up()
        self.read, self.refuse, self.down, self.asked = [], False, False, 0

    def connect(self, _provider):
        if self.down:
            raise OSError("no route")
        return socket.create_connection(self.sock.getsockname(), 5)

    def hang_up(self):
        if self.line:
            with contextlib.suppress(OSError):
                self.line.shutdown(socket.SHUT_RDWR)

    def say(self, words):
        """The caller said this, and the voice hands it to Chief."""
        self.asked += 1
        self._send(type="session.input_transcript.delta", delta=words)
        self._send(type="session.delegation.created", delegation={"id": f"d{self.asked}"})

    def _send(self, **event):
        self.line.sendall(frame(json.dumps(event)))

    def _run(self):
        with contextlib.suppress(OSError):
            while True:
                self.line = self.sock.accept()[0]
                with contextlib.suppress(OSError, ValueError):
                    self._serve(self.line)
                self.line.close()
                self.line = None

    def _serve(self, c):
        f = c.makefile("rb")
        head = b"".join(iter(f.readline, b"\r\n")).decode()
        if self.refuse:
            body = b'{"error": {"message": "This key has no credit left."}}'
            c.sendall(b"HTTP/1.1 429 Too Many Requests\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
            return
        nonce = re.search(r"Sec-WebSocket-Key: (\S+)", head)[1]
        accept = base64.b64encode(hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode(), usedforsecurity=False).digest()).decode()
        c.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())
        for op, data in frames(f):
            if op == 8:
                return
            if op != 1:
                continue
            e = json.loads(data)
            if e["type"] == "session.start":
                self._send(type="session.started")
            elif e["type"] == "session.instructions.append":
                self.read.append(re.search(r"<say>(.*)</say>", e["content"], re.DOTALL)[1])
                loud, quiet = (b"\x00\x20" * 24000), bytes(48000)  # a second of sound, then a second of silence
                for sound in (loud, quiet):
                    self._send(type="session.output_audio.delta", delta=base64.b64encode(sound).decode())
