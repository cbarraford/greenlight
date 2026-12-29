"""A stand-in for the voice services, OpenAI's and (in what the tests need of it) Gemini's, for tests/ios_fixture.py: one call at a time, whose caller says what the test tells it to."""
import base64
import contextlib
import hashlib
import json
import re
import socket
import struct
import threading


SAY = re.compile(r"<say>(.*)</say>", re.DOTALL)
LOUD = b"\x00\x20" * 24000  # a second of sound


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
        self._conn_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self.reset()
        threading.Thread(target=self._run, daemon=True).start()

    def reset(self):
        """`read`: what it was told to read aloud. `switches`: tab switch notes sent mid-call. `refuse`: turn the next caller away. `down`: the host can't reach it."""
        self.hang_up()
        self._idle.wait(5)
        self.read, self.switches, self.refuse, self.down, self.asked, self.gemini, self.calls = [], [], False, False, 0, False, set()

    def connect(self, provider):
        self.gemini, self.calls = provider.name == "Gemini", set()
        if self.down:
            raise OSError("no route")
        return socket.create_connection(self.sock.getsockname(), 5)

    def hang_up(self):
        with self._conn_lock:
            c = self.line
        if c:
            with contextlib.suppress(OSError):
                c.shutdown(socket.SHUT_RDWR)

    def say(self, words):
        """The caller said this, and the voice hands it to Chief."""
        self.overhear(words)
        self.asked += 1
        call = f"d{self.asked}"
        if self.gemini:
            self.calls.add(call)
            self._send(toolCall={"functionCalls": [{"id": call, "name": "ask_chief", "args": {"request": words}}]})
        else:
            self._send(type="session.delegation.created", delegation={"id": call})

    def overhear(self, words):
        """Words it wrote down and handed to nobody."""
        if self.gemini:
            self._send(serverContent={"inputTranscription": {"text": words}})
        else:
            self._send(type="session.input_transcript.delta", delta=words)

    def _send(self, **event):
        payload = frame(json.dumps(event))
        with self._conn_lock:
            c = self.line
        if c is None:
            raise RuntimeError("no active voice connection")
        with self._write_lock:
            c.sendall(payload)

    def _run(self):
        with contextlib.suppress(OSError):
            while True:
                c = self.sock.accept()[0]
                with self._conn_lock:
                    self._idle.clear()
                    self.line = c
                try:
                    with contextlib.suppress(OSError, ValueError):
                        self._serve(c)
                finally:
                    with self._conn_lock:
                        if self.line is c:
                            self.line = None
                    with contextlib.suppress(OSError):
                        c.close()
                    self._idle.set()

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
            if self.gemini:
                self._gemini(e)
            elif e["type"] == "session.start":
                self._send(type="session.started")
            elif e["type"] == "session.instructions.append":
                m = SAY.search(e["content"])
                if m:
                    self.read.append(m[1])
                    for sound in (LOUD, bytes(48000)):  # then a second of silence
                        self._send(type="session.output_audio.delta", delta=base64.b64encode(sound).decode())
                else:
                    self.switches.append(e["content"])

    def _gemini(self, e):
        """It reads an answer only under a call that's still open, and closes the call at the last one."""
        if "setup" in e:
            self._send(setupComplete={})
        if cc := e.get("clientContent"):
            for t in cc.get("turns") or []:
                for p in t.get("parts") or []:
                    if txt := p.get("text"):
                        self.switches.append(txt)
        for r in e.get("toolResponse", {}).get("functionResponses", []):
            if r["id"] not in self.calls:
                continue
            if not r["willContinue"]:
                self.calls.remove(r["id"])
            if r["scheduling"] != "SILENT":
                self.read.append(SAY.search(r["response"]["result"])[1])
                self._send(serverContent={"modelTurn": {"parts": [{"inlineData": {"data": base64.b64encode(LOUD).decode()}}]}})
                self._send(serverContent={"turnComplete": True})
