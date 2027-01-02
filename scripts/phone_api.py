#!/usr/bin/env python3
"""The iPhone app's server on this host: open questions out, answers in. Off until config.json has `"phone": {"enabled": true}`.

  phone_api.py serve [--service]     listen on 127.0.0.1 only (`tailscale serve` in front gives it HTTPS on your tailnet)
  phone_api.py pair [--url U]        a one-time link that pairs one phone, good for 10 minutes
  phone_api.py allow <id>            let in a phone that brought the code (on a Mac a dialog asks)
  phone_api.py devices               the paired phones
  phone_api.py revoke <id>           forget a phone: its next request is refused
  phone_api.py push                  send every phone a test push
  phone_api.py check [--json]        what's set up, and the next thing to do
  phone_api.py install | uninstall   the background service (a systemd user service, or a launch agent on a Mac)

Setup, step by step: docs/iphone.md. What a phone may answer is phone_answers.py's to say.

A phone proves itself with a 256-bit token kept in its Keychain; only the token's hash is stored here. There are no cookies, and a
request a web page could have made (Origin, Sec-Fetch-Site), that came in from the public internet (Tailscale Funnel) or from somebody
else's device on the tailnet is refused. A phone is unpaired 90 days after it was paired, or 30 days after it was last heard from."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import hmac
import http.client
import http.server
import json
import os
import plistlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import away
import bins
import chat_tabs
import diag
import phone_answers
import phone_center
import phone_chief
import phone_live
import phone_loft
import phone_origin
import phone_push
import phone_runway
import update
import _gl.paths as paths
import _gl.state_io as state_io
from _gl.config_store import config_path, get_section
from _gl.quick_http import LoginRateLimiter, QuickHTTPServer, is_allowed_host

API = 1
PORT = 8790
MAX_BODY = 16 * 1024
CODE_SECS = 600
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # nothing that reads as something else
CODE_LEN = 10
UNUSED_SECS = 30 * 86400  # a phone not heard from for this long is unpaired
PAIRED_SECS = 90 * 86400  # and so is every phone, this long after it was paired
OWNER_SECS = 600  # how long who owns this Tailscale node is remembered
OWNER_RETRY = 60  # and how long until Tailscale is asked again when it didn't say
SEEN_EVERY = 60  # how often a phone's "last seen" is written
WATCH_SECS = 15
PUSH_SECS = 5
RELAY_SECS = 2
RELAY_RETRY = 30
LET_GO_RETRY = 5
UPDATED = 75  # the service's exit code for "start me again on the new code"; 0 is "turned off"
UNIT = "greenlight-phone"
ANSWER_PATH = re.compile(r"/v1/questions/([0-9a-f]{1,32}-[0-9a-f]{1,16})/answer")
CENTER_PATH = re.compile(r"/v1/center/([0-9a-f]{16})(/terminal|/tell)?")
CHIEF_PATH = re.compile(r"/v1/chief/(send|decide|stop|clear)")
CHIEF_TAB_PATH = re.compile(r"/v1/chief/tabs/([^/]+)")
TURN_PATH = re.compile(r"/v1/chief/turns/([0-9a-f]{32})")
STATUS = {"tick": 200, "chief": 200, "sent": 200, "stopped": 200, "cleared": 200, "held": 403, "stale": 409, "changed": 409, "gone": 409, "busy": 409, "failed": 503}


def _section() -> dict[str, Any]:
    """config.json's "phone". Raises while the file is missing or half written: that isn't somebody turning it off."""
    whole = json.loads(config_path().read_text())  # read once: a second read could meet a half-written file and call it "off"
    if not isinstance(whole, dict):
        raise ValueError("config.json isn't an object")
    cfg = whole.get("phone")
    return cfg if isinstance(cfg, dict) else {}


def _is_enabled() -> bool:
    return _section().get("enabled") is True


def settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = get_section("phone") if cfg is None else cfg
    cfg = cfg if isinstance(cfg, dict) else {}
    port = cfg.get("port", PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError(f"config.json phone.port must be a port number, not {port!r}")
    return {"enabled": cfg.get("enabled") is True, "port": port}


# ---- paired phones

def _lasts(d: dict[str, Any], now: float) -> bool:
    """Whether this phone's pairing still holds. One nobody allowed goes when its code would have."""
    paired, seen = (v if isinstance(v := d.get(k), int | float) else 0 for k in ("paired", "seen"))
    return now - paired <= CODE_SECS if d.get("pending") else now - paired <= PAIRED_SECS and now - seen <= UNUSED_SECS


@contextlib.contextmanager
def _devices(write: bool = False) -> Iterator[dict[str, Any]]:
    """phone.json: {"devices": [{id, name, hash, paired, seen, pending?, push?}], "code": {hash, until}}. Written back when `write`.
    A phone whose time is up isn't in it."""
    paths.ensure_home()
    f = paths.state_path("phone.json")
    with open(paths.state_path("phone.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        doc = json.loads(f.read_text()) if f.exists() else {}  # unreadable: refuse everyone rather than start an empty list over it
        if not isinstance(doc, dict):
            raise ValueError("phone.json must be a JSON object")
        devices = doc.setdefault("devices", [])
        if not isinstance(devices, list) or any(not isinstance(d, dict) for d in devices):
            raise ValueError("phone.json devices must be a list of objects")
        now = time.time()
        doc["devices"] = [d for d in devices if _lasts(d, now)]
        yield doc
        if write:
            state_io.write_private_atomic(f, json.dumps(doc))


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_code(now: float | None = None) -> str:
    """A one-time pairing code; it replaces one not used yet."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
    with _devices(write=True) as doc:
        doc["code"] = {"hash": _hash(code), "until": (time.time() if now is None else now) + CODE_SECS}
    return code


def redeem(code: str, name: str, now: float | None = None, held: str = "") -> dict[str, Any] | None:
    """{"device", "token", "name", "pending"} for a phone that brought the live code, which is then spent. None: wrong, used or expired. The
    token opens nothing until somebody at the host allows the phone (allow), unless it also holds the token of a pairing already allowed."""
    now = time.time() if now is None else now
    given = _hash(re.sub(r"[\s-]", "", code).upper())
    with _devices(write=True) as doc:
        live = doc.get("code")
        if not isinstance(live, dict):
            return None
        try:
            until = float(live.get("until") or 0)
        except (TypeError, ValueError):
            return None
        if not hmac.compare_digest(str(live.get("hash") or ""), given) or not (now <= until):
            return None
        doc.pop("code")
        token, device = secrets.token_urlsafe(32), secrets.token_hex(4)
        name = " ".join("".join(c if c.isprintable() else " " for c in name).split())[:60] or "iPhone"
        mine = _hash(held)
        old = next((d for d in doc["devices"] if hmac.compare_digest(str(d.get("hash") or ""), mine) and not d.get("pending")), None)
        doc["devices"].append({"id": device, "name": name, "hash": _hash(token), "paired": int(now), "seen": int(now)}
                              | ({"was": [old["id"], *old.get("was", [])]} if old else {"pending": True}))
    return {"device": device, "token": token, "name": name, "pending": not old}


def allow(device: str) -> bool:
    """Let a phone that brought the code in: said at the host, by the dialog or `phone_api.py allow`."""
    with _devices(write=True) as doc:
        d = next((d for d in doc["devices"] if d.get("id") == device), None)
        if d:
            d.pop("pending", None)
    return d is not None


@contextlib.contextmanager
def _active_paired_lock() -> Iterator[set[str]]:
    """Currently active paired phone ids (excluding historical `was` ids) while holding phone.lock (SH)."""
    with _devices() as doc:
        yield {str(d["id"]) for d in doc["devices"] if not d.get("pending")}


@contextlib.contextmanager
def _paired_sets_lock() -> Iterator[tuple[set[str], set[str]]]:
    """(active_ids, known_ids) under one phone.lock (SH): active checks callers, known includes historical `was` ids."""
    with _devices() as doc:
        active = {str(d["id"]) for d in doc["devices"] if not d.get("pending")}
        known = {str(i) for d in doc["devices"] if not d.get("pending") for i in (d["id"], *d.get("was", []))}
        yield active, known


@contextlib.contextmanager
def _paired_lock() -> Iterator[set[str]]:
    """Paired phone ids while holding phone.lock (SH), so relay can take thread.lock before releasing it."""
    with _paired_sets_lock() as (_, known):
        yield known


def _paired() -> set[str]:
    """The phones whose answers count, by the ids they had before pairing again too: an answer may still be waiting for Chief."""
    with _paired_lock() as ids:
        return ids


def _holder(token: str) -> dict[str, Any] | None:
    """The phone this token belongs to, allowed yet or not."""
    given = _hash(token)
    with _devices() as doc:
        return next((d for d in doc["devices"] if (h := d.get("hash")) and hmac.compare_digest(str(h), given)), None)


def _touch_seen(dev: dict[str, Any]) -> None:
    if time.time() - dev.get("seen", 0) > SEEN_EVERY:
        with _devices(write=True) as doc:
            for d in doc["devices"]:
                if d.get("id") == dev.get("id"):
                    d["seen"] = int(time.time())


def revoke(device: str, waiting: bool = False) -> bool:
    """Take a phone off. `waiting`: only while nobody has allowed it."""
    with _devices(write=True) as doc:
        kept = [d for d in doc["devices"] if d["id"] != device or waiting and not d.get("pending")]
        gone = len(kept) < len(doc["devices"])
        doc["devices"] = kept
    return gone


def _let_go() -> bool:
    """Stop what Chief is doing for a phone that isn't paired any more. False: it couldn't be stopped.
    The two files are read one after the other, never one inside the other: phone_push.register locks them in the opposite order."""
    active = phone_chief.workers()
    if not active:
        return True
    paired = _paired()
    ok = True
    for tab_id, device in active:
        if not device or device in paired:
            continue
        did = phone_chief.stop(only=device, tab_id=tab_id)["did"]
        diag.event("phone", op="let_go", did=did, name_h=diag.h(device))
        if did != "stopped":
            ok = False
    return ok


def _ask_here(device: str, name: str) -> None:
    """Ask on this Mac's screen whether to let the phone in. No answer in time leaves it waiting for `phone_api.py allow`."""
    words = f"\u201c{name}\u201d wants to use Greenlight on this Mac.\n\nIt could see and answer the questions waiting for you. Allow it only if you are pairing this phone right now."
    script = ('on run argv', 'activate', 'display dialog (item 1 of argv) with title "Greenlight" buttons {"Don\u2019t Allow", "Allow"} '
              'default button 1 with icon caution giving up after 540', 'if gave up of result then return "late"', 'return button returned of result', 'end run')
    try:
        r = subprocess.run(["osascript", *[a for line in script for a in ("-e", line)], words], capture_output=True, text=True, timeout=560)
    except (subprocess.TimeoutExpired, OSError):
        diag.event("phone", op="allow", outcome="failed")
        return
    said = r.stdout.strip()
    if r.returncode != 0:
        outcome = "failed"
    elif said == "Allow":
        allow(device)
        outcome = "ok"
    elif said == "late":
        outcome = "late"
    else:
        revoke(device, waiting=True)  # it may have been allowed with the command meanwhile
        outcome = "denied"
    diag.event("phone", op="allow", outcome=outcome)


# ---- whose tailnet

_owner: tuple[float, str | None] = (0.0, None)  # (until when, login)


def owner() -> str | None:
    """The Tailscale login whose devices may talk to this server: config.json `phone.owner`, else whoever this node belongs to. "*" is
    anyone who can reach it. None: a tagged node belongs to nobody, or Tailscale didn't say, and then nobody may."""
    global _owner
    said = (get_section("phone") or {}).get("owner")
    if said is not None:
        return (said.strip().lower() or None) if isinstance(said, str) else None
    if time.monotonic() >= _owner[0]:
        doc = _tailscale_doc("status", "--json")
        me = s if isinstance(s := doc.get("Self"), dict) else {}
        users = u if isinstance(u := doc.get("User"), dict) else {}
        user = {} if me.get("Tags") else users.get(str(me.get("UserID"))) or {}
        login = str(user.get("LoginName") or "").lower() or None
        _owner = (time.monotonic() + (OWNER_SECS if login else OWNER_RETRY), login)
    return _owner[1]


# ---- the server

class Server(QuickHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    request_queue_size = 64  # the default of 5 has macOS reset the connections past it when a phone reconnects with several at once

    def __init__(self, port: int) -> None:
        self.tries = LoginRateLimiter()
        self.pair_lock = threading.Lock()
        self.updated = False
        self.calls = phone_live.Calls()
        self.stopped = threading.Event()
        self.confirm: Callable[[str, str], None] | None = None  # how somebody here is asked about a new phone (serve)
        super().__init__(("127.0.0.1", port), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "greenlight-phone"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30
    server: Server

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # never a peer, a path or a header on stderr

    def _reply(self, code: int, obj: dict[str, Any], etag: str = "") -> None:
        body = b"" if code == 304 else json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if etag:
            self.send_header("ETag", etag)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, code: int, error: str, why: str) -> None:
        self.close_connection = True  # its body may still be unread
        self._reply(code, {"error": error, "why": why, "message": why})  # "message" is where the voice code looks

    def _allowed(self) -> bool:
        h = self.headers
        if h.get("Tailscale-Funnel-Request") is not None:
            why = "funnel"
        elif h.get("Origin") is not None or h.get("Sec-Fetch-Site") is not None:
            why = "browser"
        elif not is_allowed_host(h.get("Host") or ""):
            why = "host"
        elif not self._owners():
            why = "owner"
        else:
            return True
        diag.event("phone", op="guard", outcome=why)
        self._refuse(403, "refused", "This server only answers the Greenlight app on your tailnet.")
        return False

    def _owners(self) -> bool:
        """Whether this came from the owner's own device. `tailscale serve` names the login, drops the header a caller made up, and always
        says it forwarded; a request without either was made on this host."""
        login = self.headers.get("Tailscale-User-Login")
        if login is None and not any(self.headers.get(f"X-Forwarded-{h}") for h in ("For", "Host", "Proto")):
            return True
        mine = owner()
        return mine == "*" or bool(mine and login) and str(login).strip().lower() == mine

    def _token(self) -> str:
        scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def _known(self) -> dict[str, Any] | None:
        token = self._token()
        dev = _holder(token) if token else None
        if dev is None:
            self._refuse(401, "unpaired", "This phone isn't paired with this host.")
        return dev

    def _device(self) -> str | None:
        dev = self._known()
        if dev is None:
            return None
        if dev.get("pending"):
            where = "your Mac." if sys.platform == "darwin" else f"the host: phone_api.py allow {dev['id']}"
            self._refuse(403, "unconfirmed", f"Allow this phone on {where}")
            return None
        _touch_seen(dev)
        return str(dev["id"])

    def _said(self) -> dict[str, Any] | None:
        """The body of a paired phone's request, or None once refused: a phone revoked while its body was on the way is refused too."""
        doc = self._body()
        return doc if doc is not None and self._device() else None

    def _reject_body(self) -> bool:
        """Refuse GET/DELETE requests carrying a body so persistent HTTP/1.1 framing cannot desync."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1 or any(v.strip() not in ("", "0") for v in lengths):
            self._refuse(400, "bad_request", "This request takes no body.")
            return True
        return False

    def _body(self) -> dict[str, Any] | None:
        """The request's JSON object; None once refused. A body cut short is refused whole, so half an answer is never recorded."""
        if self.headers.get("Transfer-Encoding") is not None:
            self._refuse(400, "bad_request", "Send a Content-Length.")
            return None
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            self._refuse(400, "bad_request", "Send one Content-Length.")
            return None
        n = (lengths[0] if lengths else "").strip()
        if not (n.isascii() and n.isdigit()):
            self._refuse(411, "bad_request", "Send a Content-Length.")
            return None
        if int(n) > MAX_BODY:
            self._refuse(413, "bad_request", "That's too long.")
            return None
        raw = self.rfile.read(int(n))
        with contextlib.suppress(ValueError):
            if len(raw) == int(n) and isinstance(doc := json.loads(raw), dict):
                return doc
        self._refuse(400, "bad_request", "That isn't a request this server understands.")
        return None

    def _handle(self, route: Any) -> None:
        try:
            if self._allowed():
                route(urllib.parse.urlsplit(self.path).path)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True  # the phone went away; what was recorded stands, and its retry hears about it
        except Exception as e:  # noqa: BLE001 - one request's failure is its own
            diag.event("phone", op="request", **diag.failure(e))
            with contextlib.suppress(OSError):
                self._refuse(500, "failed", "Something went wrong on the host. Its diagnostics have the details.")

    def do_GET(self) -> None:  # noqa: N802
        self._handle(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._handle(self._post)

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle(self._delete)

    def _get(self, path: str) -> None:
        if self._reject_body() or not (device := self._device()):
            return
        if path == "/v1/host":
            return self._reply(200, {"api": API, "name": host_name(), "version": diag.version(), "live": live_voice()})
        if path == "/v1/away":
            return self._reply(200, away.load())
        if path == "/v1/live":
            return self._live(device)
        if m := TURN_PATH.fullmatch(path):
            return self._turn(m[1])
        if path == "/v1/chief":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            tab = qs.get("tab", [None])[0]
            if tab is not None and not chat_tabs.valid_id(tab):
                return self._refuse(400, "bad_request", "Unknown tab id.")
            chief_doc = phone_chief.thread(tab)
            etag = f'"{hashlib.sha256(json.dumps(chief_doc, sort_keys=True).encode()).hexdigest()[:32]}"'
            return self._reply(304 if self.headers.get("If-None-Match") == etag else 200, chief_doc, etag)
        if (doc := self._page(path)) is not None:
            etag = f'"{hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:32]}"'
            return self._reply(304 if self.headers.get("If-None-Match") == etag else 200, doc, etag)
        return self._refuse(404, "not_found", "No such page.")

    def _page(self, path: str) -> dict[str, Any] | None:
        """What a screen shows, or None when there's no such page (or no longer)."""
        if path == "/v1/questions":
            return {"questions": phone_answers.questions()}
        if path == "/v1/loft":
            return phone_loft.current()
        if path == "/v1/runway":
            return phone_runway.current()
        if path == "/v1/center":
            return phone_center.board()
        m = CENTER_PATH.fullmatch(path)
        return None if not m or m[2] == "/tell" else (phone_center.terminal if m[2] else phone_center.workspace)(m[1])

    def _post(self, path: str) -> None:
        if path == "/v1/pair":
            return self._pair()
        device = self._device()
        if not device:
            return None
        if (m := CENTER_PATH.fullmatch(path)) and m[2] == "/tell":
            return self._tell(m[1], device)
        if path == "/v1/chief/tabs":
            return self._chief_tab_add(device)
        if path == "/v1/chief/tabs/fork":
            return self._chief_tab_fork(device)
        if path == "/v1/chief/tabs/reorder":
            return self._chief_tab_reorder(device)
        if m := CHIEF_PATH.fullmatch(path):
            return self._chief(m[1], device)
        m = ANSWER_PATH.fullmatch(path)
        if not m and path not in ("/v1/away", "/v1/device/push"):
            return self._refuse(404, "not_found", "No such page.")
        if (doc := self._said()) is None:
            return None
        if not m:
            return self._settings(path, device, doc)
        shown, answer = doc.get("seen"), doc.get("answer")
        if not isinstance(shown, str) or not isinstance(answer, str) or not 0 < len(answer.strip()) <= phone_answers.MAX_TEXT:
            return self._refuse(400, "bad_request", "An answer needs the question it's for and up to 4,000 characters.")
        with diag.span("phone", op="answer", name_h=diag.h(device)) as sp:
            res = phone_answers.answer(m[1], shown, answer.strip(), device)
            sp["did"] = res["did"]
        return self._reply(STATUS.get(res["did"], 500), res)

    def _tell(self, ws: str, device: str) -> None:
        if (doc := self._said()) is None:
            return None
        text, key = doc.get("text"), doc.get("key")
        words = isinstance(text, str) and 0 < len(text.strip()) <= phone_center.MAX_TEXT
        if not re.fullmatch(r"[\w-]{8,64}", str(doc.get("id") or "")) or not isinstance(doc.get("seen"), str | None) \
                or (not words if key is None else not isinstance(key, str)):
            return self._refuse(400, "bad_request", "A message needs its id and up to 4,000 characters, or one of the choices shown.")
        with diag.span("phone", op="tell", name_h=diag.h(device)) as sp:
            res = phone_center.tell(ws, {"id": f"{device}:{doc['id']}", "seen": doc.get("seen"), "key": key, "text": text.strip() if isinstance(text, str) else ""})
            sp["did"] = res["did"]
        return self._reply(STATUS.get(res["did"], 500), res)

    def _turn(self, tid: str) -> None:
        """Chief's reply so far, once there's more than `after` (its `rev`): the phone asks again until it's over."""
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        after = qs.get("after", ["0"])[0]
        tab = qs.get("tab", [None])[0]
        raw_rev = qs.get("tabs_rev", [None])[0]
        if tab is not None and not chat_tabs.valid_id(tab):
            return self._refuse(400, "bad_request", "Unknown tab id.")
        tabs_rev = int(raw_rev) if raw_rev is not None and re.fullmatch(r"[0-9]{1,18}", raw_rev) else None
        got = phone_chief.wait(tid, int(after) if re.fullmatch(r"[0-9]{1,9}", after) else 0, self.server.stopped, tab_id=tab, tabs_rev=tabs_rev)
        if not self._device():  # revoked while it waited
            return None
        return self._reply(200, got) if got else self._refuse(404, "not_found", "That reply is no longer there.")

    def _live(self, device: str) -> None:
        """Live Chat: this connection becomes the phone's WebSocket to the voice provider (phone_live.py)."""
        token = self._token()
        nonce = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        if (self.headers.get("Upgrade") or "").lower() != "websocket" or not phone_live.NONCE.fullmatch(nonce):
            return self._refuse(400, "bad_request", "Live Chat needs a WebSocket.")
        cfg = live_settings()
        if not cfg:
            return self._refuse(404, "not_found", "Live Chat isn't set up on this host.")
        self.close_connection = True
        self.server.calls.begin(device, self.connection)  # before the provider is reached: a slow attempt mustn't end one made after it
        try:
            up = phone_live.dial(cfg[0], cfg[1], nonce)
            with contextlib.closing(up), diag.span("phone", op="live", name_h=diag.h(device)) as sp, contextlib.suppress(OSError, ValueError):
                sp["outcome"] = "dropped"  # unless it ends in one of pipe's ways
                self.connection.setblocking(False)
                early = self.rfile.read1(phone_live.CHUNK)  # sent with the request, before the socket was ours
                sp["outcome"] = phone_live.pipe(self.connection, up, early or b"", lambda: (_holder(token) or {}).get("id") == device, self.server.stopped)
        except OSError as e:  # only dial's
            diag.event("phone", op="live", **diag.failure(e))
            self._refuse(502, "failed", f"The host couldn't reach {phone_live.PROVIDERS[cfg[0]].name}.")
        finally:
            self.server.calls.end(device, self.connection)

    def _chief_tab_add(self, device: str) -> None:
        if (doc := self._said()) is None:
            return None
        title = doc.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > chat_tabs.MAX_TITLE * 2):
            return self._refuse(400, "bad_request", "A tab title must be short text.")
        with diag.span("phone", op="chief_tab_add", name_h=diag.h(device)) as sp:
            res = chat_tabs.add(title=title)
            sp["did"] = "created" if res.get("ok") else "failed"
        if res.get("ok"):
            return self._reply(200, {"did": "created", "tab": res["tab"], "tabs": res["tabs"], "rev": res.get("rev", 0)})
        return self._reply(409, {"did": "failed", "why": res.get("error") or "Couldn't add a tab."})

    def _chief_tab_fork(self, device: str) -> None:
        if (doc := self._said()) is None:
            return None
        source = doc.get("from")
        if not isinstance(source, str) or not chat_tabs.valid_id(source):
            return self._refuse(400, "bad_request", "A tab fork needs a valid source tab id.")
        title = doc.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > chat_tabs.MAX_TITLE * 2):
            return self._refuse(400, "bad_request", "A tab title must be short text.")
        with diag.span("phone", op="chief_tab_fork", name_h=diag.h(device)) as sp:
            res = chat_tabs.fork(source, title=title)
            sp["did"] = "forked" if res.get("ok") else "failed"
        if res.get("ok"):
            return self._reply(200, {"did": "forked", "tab": res["tab"], "tabs": res["tabs"], "rev": res.get("rev", 0)})
        return self._reply(409, {"did": "failed", "why": res.get("error") or "Couldn't fork that tab."})

    def _chief_tab_reorder(self, device: str) -> None:
        if (doc := self._said()) is None:
            return None
        order = doc.get("order")
        if not isinstance(order, list) or not (1 <= len(order) <= chat_tabs.MAX_TABS) or not all(chat_tabs.valid_id(t) for t in order):
            return self._refuse(400, "bad_request", "A tab reorder needs a list of valid tab ids.")
        with diag.span("phone", op="chief_tab_reorder", name_h=diag.h(device)) as sp:
            res = chat_tabs.reorder(order)
            sp["did"] = "reordered" if res.get("ok") else "failed"
        if res.get("ok"):
            return self._reply(200, {"did": "reordered", "tabs": res["tabs"], "rev": res.get("rev", 0)})
        return self._reply(409, {"did": "failed", "why": res.get("error") or "Couldn't reorder tabs."})

    def _chief(self, op: str, device: str) -> None:
        if (doc := self._said()) is None:
            return None
        tab = doc.get("tab")
        if tab is not None and not chat_tabs.valid_id(tab):
            return self._refuse(400, "bad_request", "Unknown tab id.")
        text, ids, yes = doc.get("text"), doc.get("ids"), doc.get("allow")
        if op in ("send", "decide") and not re.fullmatch(r"[\w-]{8,64}", str(doc.get("id") or "")):
            return self._refuse(400, "bad_request", "A message needs its id.")
        if op == "send" and not (isinstance(text, str) and 0 < len(text.strip()) <= phone_answers.MAX_TEXT):
            return self._refuse(400, "bad_request", "A message can be up to 4,000 characters.")
        if op == "decide" and not (isinstance(ids, list) and ids and all(isinstance(i, str) for i in ids) and isinstance(yes, bool)):
            return self._refuse(400, "bad_request", "Say which requests, and whether to allow them.")
        of = doc.get("of")  # what to stop, by the id it was sent or is listed with; older apps don't say
        if op == "stop" and not (of is None or (isinstance(of, str) and of)):
            return self._refuse(400, "bad_request", "Say which message to stop.")
        with diag.span("phone", op=f"chief_{op}", name_h=diag.h(device)) as sp:
            mid = f"{device}:{doc.get('id')}"
            if op == "send":
                res = phone_chief.send(mid, str(text).strip(), by=device, paired=_active_paired_lock, tab_id=tab)
            elif op == "decide":
                res = phone_chief.decide(mid, str(doc.get("asked") or ""), ids or [], yes is True, by=device, paired=_active_paired_lock, tab_id=tab)
            elif op == "stop":
                res = phone_chief.stop((of, f"{device}:{of}") if of else (), by=device, paired=_paired_sets_lock, tab_id=tab)
            else:
                res = phone_chief.clear(by=device, paired=_paired_sets_lock, tab_id=tab)
            sp["did"] = res["did"]
        if res["did"] == "revoked":
            return self._refuse(401, "unpaired", "This phone isn't paired with this host.")
        return self._reply(STATUS.get(res["did"], 500), res)

    def _settings(self, path: str, device: str, doc: dict[str, Any]) -> None:
        if path == "/v1/device/push":
            if not phone_push.register(_devices, device, doc):
                return self._refuse(400, "bad_request", "That isn't a push token.")
            return self._reply(200, {"did": "saved"})
        try:
            return self._reply(200, away.save(doc))
        except ValueError as e:
            return self._refuse(400, "bad_request", str(e))

    def _pair(self) -> None:
        # one count for everyone: behind `tailscale serve` every caller is 127.0.0.1
        if self.server.tries.blocked("pair"):
            return self._refuse(429, "slow_down", "Too many tries. Wait a minute.")
        if (doc := self._body()) is None:
            return None
        with self.server.pair_lock:
            if self.server.tries.blocked("pair"):
                return self._refuse(429, "slow_down", "Too many tries. Wait a minute.")
            got = redeem(str(doc.get("code") or ""), str(doc.get("name") or ""), held=self._token())
            diag.event("phone", op="pair", outcome="ok" if got else "denied")
            if not got:
                self.server.tries.record_failure("pair")
                return self._refuse(403, "bad_code", "That code is wrong, used or older than 10 minutes. Make a new one on the host.")
        if self.server.confirm and got["pending"]:
            threading.Thread(target=self.server.confirm, args=(got["device"], got["name"]), daemon=True).start()
        return self._reply(200, {"device": got["device"], "token": got["token"], "api": API, "name": host_name()})

    def _delete(self, path: str) -> None:
        if self._reject_body():
            return
        if path == "/v1/device":
            if not (dev := self._known()):
                return
            revoke(str(dev["id"]))  # allowed or still waiting: a phone may always take itself off
            return self._reply(200, {"did": "revoked"})
        if not (device := self._device()):
            return
        if m := CHIEF_TAB_PATH.fullmatch(path):
            if not chat_tabs.valid_id(m[1]):
                return self._refuse(400, "bad_request", "Unknown tab id.")
            with diag.span("phone", op="chief_tab_close", name_h=diag.h(device)) as sp:
                res = chat_tabs.close(m[1])
                sp["did"] = "closed" if res.get("ok") else ("gone" if res.get("gone") else "failed")
            if res.get("ok"):
                return self._reply(200, {"did": "closed", "tabs": res["tabs"], "rev": res.get("rev", 0)})
            return self._reply(409, {"did": "gone" if res.get("gone") else "failed", "why": res.get("error") or "Couldn't close that tab."})
        return self._refuse(404, "not_found", "No such page.")


def live_settings() -> tuple[str, str] | None:
    """Live Chat's provider and its key. None: it's off here, or set up wrong, which `check` explains."""
    try:
        return phone_live.settings()
    except (OSError, ValueError):
        return None


def live_voice() -> str | None:
    """Which provider Live Chat talks to here, if any: the app speaks that one's protocol."""
    cfg = live_settings()
    return cfg[0] if cfg else None


def host_name() -> str:
    return socket.gethostname().split(".", 1)[0]


def _code_stamp() -> tuple[str, int]:
    """Changes when this checkout's scripts do."""
    here = update.stable_script("phone_api.py", __file__).resolve().parent
    return str(here), max((f.stat().st_mtime_ns for f in here.rglob("*.py") if "__pycache__" not in f.parts), default=0)


def _watch(srv: Server, service: bool = False) -> None:
    """Stop when it's turned off in config.json, or (under a service manager) when Greenlight has updated and settled."""
    first: tuple[str, int] | None = None
    last: tuple[str, int] | None = None
    if service:
        with contextlib.suppress(OSError, ValueError):
            first = last = _code_stamp()
    while True:
        time.sleep(WATCH_SECS)
        with contextlib.suppress(OSError, ValueError):  # a file replaced as we looked: look again
            if not _is_enabled():
                return srv.shutdown()
            if service:
                now = _code_stamp()
                if first is None:
                    first = last = now
                    continue
                srv.updated = now != first and now == last
                if srv.updated:
                    return srv.shutdown()
                last = now


def _push(srv: Server) -> None:
    """Send what's due for as long as the server runs. A failure is noted and tried again: it must not end the thread."""
    said = ""
    while not srv.stopped.wait(PUSH_SECS):
        try:
            phone_push.tick(_devices)
            said = ""
        except Exception as e:  # noqa: BLE001 - see above
            if said != (said := type(e).__name__):  # a bad setting fails every time: once in the trail is enough
                diag.event("phone", op="push", **diag.failure(e))


def _relay(srv: Server) -> None:
    """Hand Chief the answers it acts on, one at a time, for as long as the server runs."""
    pause: float = RELAY_SECS
    sweep_err = ""
    while not srv.stopped.wait(pause):
        try:
            chat_tabs.sweep_orphans()
            sweep_err = ""
        except Exception as e:  # noqa: BLE001 - orphan cleanup must never block relaying answers
            if sweep_err != (sweep_err := type(e).__name__):
                diag.event("phone", op="sweep_orphans", **diag.failure(e))
        try:
            phone_chief.relay(_paired_lock)
            pause = RELAY_SECS
        except Exception as e:  # noqa: BLE001 - it must not end the thread
            if pause == RELAY_SECS:
                diag.event("phone", op="relay", **diag.failure(e))
            pause = RELAY_RETRY


def _watch_work(srv: Server) -> None:
    """End a removed phone's work within seconds, however it went: unpaired there, revoked here, or its time was up. Apart from
    _relay, which waits longer after a failure."""
    pause: float = RELAY_SECS
    while not srv.stopped.wait(pause):
        try:
            pause = RELAY_SECS if _let_go() else LET_GO_RETRY
        except Exception as e:  # noqa: BLE001 - it must not end the thread
            if pause == RELAY_SECS:
                diag.event("phone", op="let_go", **diag.failure(e))
            pause = LET_GO_RETRY


def serve(service: bool = False) -> int:
    section = None
    while service and section is None:  # stopping here would look like "turned off", and nothing would start it again
        try:
            section = _section()
        except (OSError, ValueError):
            time.sleep(WATCH_SECS)
    cfg = settings(section)
    if not cfg["enabled"]:
        print('The phone server is off. Turn it on with `"phone": {"enabled": true}` in config.json.', file=sys.stderr)
        return 0 if service else 2
    srv = Server(cfg["port"])
    if sys.platform == "darwin":
        srv.confirm = _ask_here
    threading.Thread(target=_watch, args=(srv, service), daemon=True).start()
    threading.Thread(target=_push, args=(srv,), daemon=True).start()
    threading.Thread(target=_relay, args=(srv,), daemon=True).start()
    threading.Thread(target=_watch_work, args=(srv,), daemon=True).start()
    diag.event("phone", op="serve", outcome="listening")
    print(f"Greenlight's phone server is listening on 127.0.0.1:{srv.server_address[1]}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()
    srv.stopped.set()
    srv.server_close()
    return UPDATED if service and srv.updated else 0


# ---- setup

def _tailscale_doc(*args: str) -> dict[str, Any]:
    ts = bins.find("tailscale") or shutil.which("tailscale")
    if not ts:
        return {}
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        r = subprocess.run([ts, *args], capture_output=True, text=True, timeout=10)
        doc = json.loads(r.stdout) if r.returncode == 0 else {}
        return doc if isinstance(doc, dict) else {}
    return {}


def tailnet_url(port: int, doc: dict[str, Any]) -> tuple[str | None, bool]:
    """(the https address `tailscale serve` gives this server, whether Funnel opens it to the internet)."""
    targets = (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
    web_map = w if isinstance(w := doc.get("Web"), dict) else {}
    allow_funnel = af if isinstance(af := doc.get("AllowFunnel"), dict) else {}
    url: str | None = None
    funnel = False
    for host, web in web_map.items():
        if not isinstance(web, dict):
            continue
        handlers = h if isinstance(h := web.get("Handlers"), dict) else {}
        root = r if isinstance(r := handlers.get("/"), dict) else {}
        target = str(root.get("Proxy") or "").rstrip("/")
        if target in targets:
            if url is None:
                url = "https://" + str(host).removesuffix(":443")
            if allow_funnel.get(host):
                funnel = True
    return url, funnel


def _listening(port: int) -> bool:
    """Whether this server (not some other one) answers there: it refuses a caller with no token in its own words."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        c.request("GET", "/v1/host")
        return json.loads(c.getresponse().read()).get("error") == "unpaired"
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False
    finally:
        c.close()


NO_OWNER = ('Say whose devices may connect: "phone": {"owner": "you@example.com"} in config.json, your Tailscale login. '
            'This host belongs to a tag, or Tailscale did not answer.')


def check() -> dict[str, Any]:
    cfg = settings()
    url, funnel = tailnet_url(cfg["port"], _tailscale_doc("serve", "status", "--json"))
    with _devices() as doc:
        waiting = [str(d["id"]) for d in doc["devices"] if d.get("pending")]
        n = len(doc["devices"]) - len(waiting)
    up = _listening(cfg["port"])
    try:
        push = "on" if phone_push.settings() else "off: no push key in config.json"
    except (OSError, ValueError) as e:
        push = f"off: {e}"
    try:
        live = f"on, with {phone_live.PROVIDERS[got[0]].name}" if (got := phone_live.settings()) else "off: no voice key in config.json"
    except (OSError, ValueError) as e:
        live = f"off: {e}"
    if not cfg["enabled"]:
        todo = 'Turn it on: "phone": {"enabled": true} in config.json.'
    elif not up:
        todo = "Start it: phone_api.py install"
    elif funnel:
        todo = "Funnel opens this address to the internet. Turn it off: tailscale funnel reset"
    elif not url:
        todo = f"Give it an address on your tailnet: tailscale serve --bg --https=8443 http://127.0.0.1:{cfg['port']}"
    elif not owner():
        todo = NO_OWNER
    elif not n:
        todo = f"Allow your phone: phone_api.py allow {waiting[-1]}" if waiting else "Pair your phone: phone_api.py pair"
    else:
        todo = ""
    return {"enabled": cfg["enabled"], "listening": up, "port": cfg["port"], "url": url, "funnel": funnel, "phones": n, "push": push, "live": live, "next": todo}


def pair(url: str | None) -> int:
    st = check()
    url = url or st["url"]
    if not st["enabled"] or not st["listening"] or st["funnel"] or not url:
        print(st["next"], file=sys.stderr)
        return 2
    if not owner():  # the server would refuse the phone, so a code is no use yet
        print(NO_OWNER, file=sys.stderr)
        return 2
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        print("The address must start with https://", file=sys.stderr)
        return 2
    code = new_code()
    link = f"greenlight://pair?{urllib.parse.urlencode({'url': url, 'code': code})}"
    if sys.stdout.isatty() and (qr := shutil.which("qrencode")):  # optional: the link and the code below work without it
        print("Scan this with your iPhone's camera:\n", flush=True)
        subprocess.run([qr, "-t", "ANSIUTF8"], input=link, text=True, check=False)  # through stdin: argv is visible to other users
    print(f"Open this link on your iPhone (or copy it there and tap Paste link in Greenlight):\n\n"
          f"  {link}\n\n"
          f"Or type them in:\n  Address  {url}\n  Code     {code[:5]}-{code[5:]}\n\nIt works once, for the next {CODE_SECS // 60} minutes. "
          + ("Then allow the phone in the dialog on this Mac." if sys.platform == "darwin" else "Then run the command the phone shows, to allow it."))
    return 0


def _unit_text(argv: list[str], env: dict[str, str]) -> str:
    def quote(s: str) -> str:
        if any(c in s for c in "\n\r\0"):
            raise ValueError("a control character in a path systemd would run")
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
    # KillMode=process: a tick this server started must outlive its restart
    return ("[Unit]\nDescription=Greenlight's phone server\n[Service]\nRestart=on-failure\nRestartSec=2\nKillMode=process\n"
            + "".join(f"Environment={quote(f'{k}={v}')}\n" for k, v in env.items())
            + f"ExecStart={' '.join(quote(a).replace('$', '$$') for a in argv)}\n[Install]\nWantedBy=default.target\n")


def _service_file() -> Path:
    return Path.home() / ("Library/LaunchAgents" if sys.platform == "darwin" else ".config/systemd/user") / \
        (f"{UNIT}.plist" if sys.platform == "darwin" else f"{UNIT}.service")


def _install_warnings(script: Path) -> list[str]:
    out = []
    if (script.parent.parent / ".git").is_file():  # a linked worktree: git's own is a folder
        out.append(f"it runs from the worktree {script.parent.parent}, and stops working when that is removed. Install it from a checkout you keep.")
    if not (shutil.which("claude") or shutil.which("codex")):
        out.append("neither claude nor codex is on this shell's PATH, so Chief won't answer the phone. Run this again from a shell where one of them works.")
    return out


def install() -> int:
    if not settings()["enabled"]:
        print('Turn it on first: "phone": {"enabled": true} in config.json.', file=sys.stderr)
        return 2
    argv = [sys.executable, str(update.stable_script("phone_api.py", __file__)), "serve", "--service"]
    env = {k: v for k in ("PATH", "GREENLIGHT_HOME") if (v := os.environ.get(k))}  # a service starts with a bare PATH
    for warning in _install_warnings(Path(argv[1])):
        print(f"Note: {warning}", file=sys.stderr)
    f = _service_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        f.write_bytes(plistlib.dumps({"Label": UNIT, "ProgramArguments": argv, "EnvironmentVariables": env, "KeepAlive": {"SuccessfulExit": False}, "RunAtLoad": True,
                                      "AbandonProcessGroup": True}))
    else:
        f.write_text(_unit_text(argv, env))
    if not paths.own_home():
        print(f"{f} written. {paths.FILES_ONLY}")
        return 0
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "unload", str(f)], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", str(f)], check=True)
    else:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", UNIT], check=True)
        subprocess.run(["systemctl", "--user", "restart", UNIT], check=True)
    print(f"{UNIT} is running ({f})")
    return 0


def uninstall() -> int:
    f = _service_file()
    if not paths.own_home():
        f.unlink(missing_ok=True)
        print(f"{f} removed. {paths.FILES_ONLY}")
        return 0
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            subprocess.run(["launchctl", "unload", str(f)], capture_output=True)
        f.unlink(missing_ok=True)
    else:
        with contextlib.suppress(OSError):  # no systemd: only the file is left to remove
            subprocess.run(["systemctl", "--user", "disable", "--now", UNIT], capture_output=True)
        f.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    print(f"{UNIT} removed")
    return 0


def _show_devices() -> int:
    with _devices() as doc:
        for d in doc["devices"]:
            print(f"{d['id']}  {d['name']}  paired {time.strftime('%Y-%m-%d', time.localtime(d['paired']))}, "
                  f"last seen {time.strftime('%Y-%m-%d %H:%M', time.localtime(d['seen']))}"
                  + (f"  not allowed yet: phone_api.py allow {d['id']}" if d.get("pending") else ""))
        if not doc["devices"]:
            print("No phones are paired.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="phone_api.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").add_argument("--service", action="store_true", help="started by the service manager, which starts it again after an update")
    sub.add_parser("pair").add_argument("--url", help="the server's https address, when `tailscale serve` isn't what gives it one")
    sub.add_parser("check").add_argument("--json", action="store_true")
    sub.add_parser("allow").add_argument("device")
    sub.add_parser("revoke").add_argument("device")
    for name in ("devices", "install", "push", "uninstall"):
        sub.add_parser(name)
    a = ap.parse_args(argv)
    if a.cmd in ("allow", "pair"):
        phone_origin.refuse()  # a phone can't let another one in
    try:
        if a.cmd == "allow":
            ok = allow(a.device)
            print("Allowed. It can use Greenlight now." if ok else "No phone is waiting with that id; pair it again: phone_api.py pair.")
            return 0 if ok else 1
        if a.cmd == "serve":
            return serve(a.service)
        if a.cmd == "pair":
            return pair(a.url)
        if a.cmd == "check":
            st = check()
            print(json.dumps(st, indent=1) if a.json else "\n".join(f"{k:10} {v}" for k, v in st.items() if k != "next") + f"\n\n{st['next'] or 'Ready.'}")
            return 1 if st["next"] else 0
        if a.cmd == "revoke":
            ok = revoke(a.device)
            if not _let_go():  # also when the server is off, and nothing else would
                msg = "Revoked, but what Chief is doing for it couldn't be stopped. Run this again." if ok else \
                    "No paired phone has that id, and what Chief is doing for an unpaired phone couldn't be stopped. Run this again."
                print(msg, file=sys.stderr)
                return 2
            print("Revoked. Its next request is refused, and what Chief was doing for it has stopped." if ok else "No paired phone has that id; see phone_api.py devices.")
            return 0 if ok else 1
        return {"devices": _show_devices, "install": install, "push": lambda: phone_push.test(_devices), "uninstall": uninstall}[a.cmd]()
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        print(f"phone_api: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    diag.install("phone_api")
    sys.exit(main())
