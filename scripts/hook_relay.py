"""Host-local, metadata-only wakeups from Greenlight-launched harness hooks to dashboard streams."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pwd
import re
import secrets
import socket
import stat
import time
from pathlib import Path
from typing import Any

import diag

EVENTS = frozenset({"permission", "question", "stop", "start", "submit", "interrupt", "edit", "artifact"})
SESSION = re.compile(r"mc-[a-z0-9]{1,16}\Z")
FALLBACK_DIR = re.compile(r"gl-relay-[0-9a-f]{16}\Z")
MAX_PACKET = 2048


def home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _fallback_parent() -> Path | None:
    try:
        parent = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        info = parent.stat()
        if parent.is_dir() and info.st_uid == os.getuid() and not info.st_mode & 0o022:
            return parent
    except (OSError, KeyError):
        pass
    return None


def directory() -> Path:
    root = home() / "relay"
    # macOS AF_UNIX paths cap at 103 bytes. Isolated homes and custom installs
    # can be longer; keep the socket short while config remains in its real home.
    if len(os.fsencode(str(root / "s-999999-ffffff"))) >= 100:
        digest = hashlib.sha256(os.fsencode(os.path.realpath(home()))).hexdigest()[:16]
        if parent := _fallback_parent():
            short = parent / f"gl-relay-{digest}"
            if len(os.fsencode(str(short / "s-999999-ffffff"))) < 100:
                return short
    return root


def enabled() -> bool:
    try:
        with open(home() / "config.json", encoding="utf-8") as fh:
            value = json.load(fh).get("hook_relay")
        return isinstance(value, dict) and value.get("enabled") is True
    except (OSError, ValueError, AttributeError):
        return False


def _sweep(root: Path) -> None:
    """Remove the sockets killed streams left in `root`, and in the short fallback folders (one per long home, so
    a test run leaves many). A folder goes once it's empty and a minute old: a younger one may be about to get its socket."""
    parent = root.parent if FALLBACK_DIR.fullmatch(root.name) else _fallback_parent()
    siblings = [d for d in parent.glob("gl-relay-*") if d != root and FALLBACK_DIR.fullmatch(d.name)] if parent else []
    for d in (root, *siblings):
        with contextlib.suppress(OSError):
            st = d.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                continue
            old = time.time() - st.st_mtime > 60
            for path in d.glob("s-*"):
                with contextlib.suppress(OSError):
                    if not stat.S_ISSOCK(path.lstat().st_mode):
                        continue
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
                        try:
                            probe.connect(str(path))
                        except ConnectionRefusedError:  # nobody has it open
                            path.unlink(missing_ok=True)
            if d != root and old:
                d.rmdir()


def listen() -> socket.socket | None:
    """Give each stream its own socket; another stream on this host receives the same wakeup."""
    root = directory()
    sock = None
    try:
        for attempt in range(2):
            try:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                st = root.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                    return None
                os.chmod(root, 0o700)
                path = root / f"s-{os.getpid()}-{secrets.token_hex(3)}"
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.bind(str(path))
                break
            except (FileNotFoundError, FileExistsError):
                if sock is not None:
                    sock.close()
                    sock = None
                if attempt:
                    raise
        assert sock is not None
        os.chmod(path, 0o600)
        sock.setblocking(False)
        _sweep(root)
        return sock
    except OSError:
        if sock is not None:
            sock.close()
        return None


def close(sock: socket.socket | None) -> None:
    if sock is None:
        return
    path = sock.getsockname()
    sock.close()
    with contextlib.suppress(OSError):
        Path(path).unlink()


def _send_packet(ws: str, session: str, event: str, op: str) -> bool:
    if event not in EVENTS or not SESSION.fullmatch(session) or not ws.startswith("/") or not Path(ws).is_dir():
        return False
    root = directory()
    try:
        if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid():
            return False
    except OSError:
        return False
    packet = json.dumps({"event": event, "ws": ws, "session": session, "at": time.time()}, separators=(",", ":")).encode()
    if len(packet) > MAX_PACKET:
        return False
    sent = False
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.05)
        for path in root.glob("s-*"):
            if not path.is_socket():
                continue
            with contextlib.suppress(OSError):
                sock.sendto(packet, str(path))
                sent = True
    diag.event("relay", op=op, reason=event, ws_h=diag.h(ws), ok=sent)
    return sent


def send(event: str) -> bool:
    """Never read hook stdin. Only our launch environment and an allowlisted event cross the socket."""
    if not enabled():
        return False
    ws = os.environ.get("GREENLIGHT_WORKSPACE") or ""
    session = os.environ.get("GREENLIGHT_SESSION") or ""
    return _send_packet(ws, session, event, "send")


def poke(ws: str, session: str, event: str = "start") -> bool:
    """Wake local dashboard streams after an internal Greenlight dispatch (does not require external hook_relay opt-in)."""
    return _send_packet(ws, session, event, "poke")


def artifact_ready(ws_path: str | Path) -> bool:
    """Signal a new preview image only for the workspace that launched this process."""
    launched = os.environ.get("GREENLIGHT_WORKSPACE")
    if not launched or Path(launched).resolve() != Path(ws_path).resolve():
        return False
    return send("artifact")


def receive(sock: socket.socket) -> list[dict[str, Any]]:
    """Drain one burst. Bad or oversized packets cannot make the stream read hook content."""
    out = []
    for _ in range(64):
        try:
            raw = sock.recv(MAX_PACKET + 1)
        except BlockingIOError:
            break
        except OSError:
            break
        if len(raw) > MAX_PACKET:
            continue
        try:
            item = json.loads(raw)
        except (UnicodeError, ValueError):
            continue
        if (isinstance(item, dict) and isinstance(item.get("event"), str) and item["event"] in EVENTS
                and isinstance(item.get("ws"), str) and item["ws"].startswith("/")
                and isinstance(item.get("session"), str) and SESSION.fullmatch(item["session"])):
            out.append({k: item[k] for k in ("event", "ws", "session")}
                       | ({"at": item["at"]} if isinstance(item.get("at"), (int, float)) else {}))
    return out
