"""Live Chat for the iPhone app: a tunnel from the phone to one voice provider (phone_api.py's GET /v1/live).

The phone speaks the provider's own WebSocket protocol, but this host opens the connection and adds the key, so the key never leaves
it. The provider, its host and its path are fixed here: a phone can't choose where the key goes, and none of its headers are passed
on except the handshake's nonce. Nothing said is stored or read here.

config.json `phone.live`: {"provider": "openai" or "gemini", "key": "~/.greenlight/live.key"}, a file only you can read. Without it
the app has no Live Chat."""
from __future__ import annotations

import contextlib
import re
import select
import socket
import ssl
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from _gl import config_store

CONNECT_SECS = 4  # for each of its addresses: the app gives up after 10
SEND_SECS = 10
CHECK_SECS = 5  # how soon a revoked phone's call ends
IDLE_SECS = 300  # nothing at all from the phone: it's gone. A forgotten call still sends its silence, so the app ends that one (Call.watch)
CHUNK = 1 << 16
NONCE = re.compile(r"[A-Za-z0-9+/]{22}==")  # 16 bytes in base64 (RFC 6455)


class Provider(NamedTuple):
    name: str
    host: str
    path: str
    header: str


PROVIDERS = {
    "openai": Provider("OpenAI", "api.openai.com", "/v1/live/sessions", "Authorization: Bearer "),
    "gemini": Provider("Gemini", "generativelanguage.googleapis.com",
                       "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent", "x-goog-api-key: "),
}


def private_file(setting: str, path: str) -> Path:
    """The file a secret is kept in. ValueError when it's missing or others can read it."""
    try:
        f = Path(path).expanduser()
    except RuntimeError as e:  # ~someone who isn't there
        raise ValueError(f"{setting}: {e}") from None
    if not f.is_file():
        raise ValueError(f"{setting}: there is no file at {path}")
    if f.stat().st_mode & 0o077:
        raise ValueError(f"{setting} can be read by others. Run: chmod 600 {path}")
    return f


def settings() -> tuple[str, str] | None:
    """(provider, key), or None when Live Chat isn't set up. ValueError: it's there and wrong."""
    raw = (config_store.get_section("phone") or {}).get("live")
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("provider") not in tuple(PROVIDERS) or not isinstance(raw.get("key"), str):
        raise ValueError('config.json phone.live needs "provider" ("openai" or "gemini") and "key" (the file the key is in)')
    key = private_file("phone.live.key", raw["key"]).read_text().strip()
    if not re.fullmatch(r"[\x21-\x7e]{8,512}", key):
        raise ValueError("phone.live.key: that file should hold the key and nothing else")
    return str(raw["provider"]), key


def connect(p: Provider) -> socket.socket:
    """TLS that offers only HTTP/1.1: over HTTP/2 OpenAI refuses the upgrade (app/Sources/LiveWebSocket.swift has the measurement)."""
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx.wrap_socket(socket.create_connection((p.host, 443), CONNECT_SECS), server_hostname=p.host)


def dial(provider: str, key: str, nonce: str) -> socket.socket:
    """Connected, with the upgrade asked for. The provider's answer, a refusal too, goes to the phone as it comes."""
    p = PROVIDERS[provider]
    up = connect(p)
    try:
        up.settimeout(SEND_SECS)
        up.sendall((f"GET {p.path} HTTP/1.1\r\nHost: {p.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n{p.header}{key}\r\nUser-Agent: Greenlight\r\n\r\n").encode("ascii"))
    except OSError:
        up.close()
        raise
    return up


def _ready(s: socket.socket) -> bytes | None:
    """What has come in: b"" at the end, None when there's nothing whole yet (TLS has messages of its own)."""
    s.setblocking(False)
    try:
        return s.recv(CHUNK)
    except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
        return None


def _send(s: socket.socket, data: bytes) -> None:
    s.settimeout(SEND_SECS)
    s.sendall(data)


def pipe(phone: socket.socket, up: socket.socket, early: bytes, allowed: Callable[[], bool], stopped: threading.Event) -> str:
    """Bytes both ways until one side ends it, the phone is revoked or quiet too long, or the server stops. Says which."""
    if not allowed():  # revoked while the provider was being reached
        return "revoked"
    if early:
        _send(up, early)
    heard = checked = time.monotonic()
    while not stopped.is_set():
        now = time.monotonic()
        if now - checked >= CHECK_SECS:
            checked = now
            if not allowed():
                return "revoked"
        if now - heard >= IDLE_SECS:
            return "idle"
        held = isinstance(up, ssl.SSLSocket) and up.pending() > 0  # already decrypted: select doesn't see it
        ready = select.select([phone, up], [], [], 0 if held else min(1.0, CHECK_SECS))[0]
        if phone in ready and (data := _ready(phone)) is not None:
            if not data:
                return "phone"
            heard = time.monotonic()
            _send(up, data)
        if (held or up in ready) and (data := _ready(up)) is not None:
            if not data:
                return "provider"
            _send(phone, data)
    return "stopped"


class Calls:
    """One call for each phone: a new one ends the last, which a dropped network can leave open, or still reaching the provider."""
    def __init__(self) -> None:
        self._lock, self._open = threading.Lock(), dict[str, socket.socket]()

    def begin(self, device: str, s: socket.socket) -> None:
        with self._lock:
            old, self._open[device] = self._open.get(device), s
        if old:
            _shut(old)

    def end(self, device: str, s: socket.socket) -> None:
        with self._lock:
            if self._open.get(device) is s:
                del self._open[device]
        _shut(s)


def _shut(s: socket.socket) -> None:
    with contextlib.suppress(OSError):
        s.shutdown(socket.SHUT_RDWR)  # wakes the thread that reads it; that one closes it
