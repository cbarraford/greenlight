"""Push for the iPhone app, from this host straight to Apple (phone_api.py runs it).

A phone hears about a question when attention.py says it interrupts you, and once more for its one reminder; away hours hold both. The
push names the question by id and says nothing about it; the phone fetches the words over Tailscale. When a question it was told about closes, a silent push lets the phone take the notification down.

config.json `phone.push`: {"key": "~/.greenlight/apns.p8", "key_id": "…", "team_id": "…"}, from developer.apple.com › Keys. Without it
nothing is sent. Apple needs HTTP/2 and an ES256 signature, which Python's standard library has neither of: curl and openssl do them."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import attention
import away
import decisions
import diag
from _gl import config_store

APPLE = {False: "https://api.push.apple.com", True: "https://api.sandbox.push.apple.com"}
JWT_SECS = 40 * 60  # Apple takes one between 20 and 60 minutes old
RETRY_SECS = 60
EXPIRES_SECS = 12 * 3600
MAX_IDS = 50  # in one push: Apple takes 4 KB
FRESH_SECS = 15  # a question newer than this may have come after the phone last asked for the list
GONE = {"Unregistered", "BadDeviceToken", "DeviceTokenNotForTopic", "ExpiredToken"}  # this phone's push token is no good: it sends a new one when it opens
_jwt: tuple[str, float, str] = ("", 0.0, "")  # (settings it was made from, when, token)
_quiet_until = 0.0


class NotSent(Exception):
    """Apple didn't take it; `gone`: and never will for this push token."""
    def __init__(self, why: str, gone: bool = False) -> None:
        super().__init__(why)
        self.gone = gone


def settings() -> dict[str, str] | None:
    """The push key's settings, or None when there are none. ValueError: they're there and wrong."""
    raw = (config_store.get_section("phone") or {}).get("push")
    if raw is None:
        return None
    out = {f: v for f in ("key", "key_id", "team_id") if isinstance(raw, dict) and isinstance(v := raw.get(f), str) and v}
    if len(out) != 3 or not all(re.fullmatch(r"[A-Z0-9]{10}", out[f]) for f in ("key_id", "team_id")):
        raise ValueError('config.json phone.push needs "key" (the .p8 file), "key_id" and "team_id" (10 characters each)')
    key = Path(out["key"]).expanduser()
    if not key.is_file():
        raise ValueError(f"phone.push.key: there is no file at {out['key']}")
    if key.stat().st_mode & 0o077:
        raise ValueError(f"phone.push.key can be read by others. Run: chmod 600 {out['key']}")
    return out | {"key": str(key)}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _raw_signature(der: bytes) -> bytes:
    """openssl's DER SEQUENCE of two INTEGERs as the 64 bytes JWT wants."""
    out, at = b"", 2
    for _ in range(2):
        n = der[at + 1] if at + 1 < len(der) else 0
        out += der[at + 2:at + 2 + n].lstrip(b"\0").rjust(32, b"\0")
        at += 2 + n
    if len(out) != 64 or at != len(der):
        raise ValueError("openssl's signature isn't a P-256 one; is phone.push.key an APNs key?")
    return out


def token(cfg: dict[str, str], now: float | None = None) -> str:
    global _jwt
    now = time.time() if now is None else now
    made_from = json.dumps(cfg, sort_keys=True)
    if _jwt[0] != made_from or not 0 <= now - _jwt[1] < JWT_SECS:
        head, claims = {"alg": "ES256", "kid": cfg["key_id"]}, {"iss": cfg["team_id"], "iat": int(now)}
        body = ".".join(_b64(json.dumps(d, separators=(",", ":")).encode()) for d in (head, claims))
        p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", cfg["key"]], input=body.encode(), capture_output=True, timeout=15, check=False)
        if p.returncode:
            raise ValueError("openssl couldn't sign with phone.push.key; is it the .p8 file from Apple?")
        _jwt = (made_from, now, f"{body}.{_b64(_raw_signature(p.stdout))}")
    return _jwt[2]


def _curl(url: str, headers: dict[str, str], body: str) -> tuple[int, str]:
    """(status, body). Everything goes in on stdin: argv is visible to other users, and these are secrets."""
    def quoted(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "") + '"'
    conf = "\n".join([f"url = {quoted(url)}", *(f"header = {quoted(f'{k}: {v}')}" for k, v in headers.items()), f"data-raw = {quoted(body)}"])
    p = subprocess.run(["curl", "--config", "-", "--http2", "--silent", "--max-time", "15", "--write-out", "\n%{http_code}"],
                       input=conf, capture_output=True, text=True, timeout=30, check=False)
    text, _, code = p.stdout.rpartition("\n")
    if p.returncode or not code.isdigit():
        raise NotSent("no connection to Apple")
    return int(code), text


def send(cfg: dict[str, str], to: dict[str, Any], payload: dict[str, Any], collapse: str, now: float | None = None) -> None:
    """One push to one phone: `to` is its {"token", "topic", "sandbox"}. NotSent when Apple refuses it."""
    global _jwt
    now = time.time() if now is None else now
    silent = "alert" not in payload["aps"]
    code, text = _curl(f"{APPLE[to['sandbox']]}/3/device/{to['token']}", {
        "authorization": f"bearer {token(cfg, now)}", "apns-topic": to["topic"], "apns-push-type": "background" if silent else "alert",
        "apns-priority": "5" if silent else "10", "apns-expiration": str(int(now) + EXPIRES_SECS), "apns-collapse-id": collapse[:64],
        "content-type": "application/json"}, json.dumps(payload, separators=(",", ":")))
    if code == 200:
        return
    try:
        why = str(json.loads(text)["reason"])
    except (ValueError, KeyError, TypeError):
        why = f"HTTP {code}"
    if code == 403:
        _jwt = ("", 0.0, "")
    raise NotSent(why, gone=why in GONE)


def news(rec: dict[str, Any], att: dict[str, Any] | None) -> str | None:
    """What a phone is told of this open question: its origin id, `id+` for its reminder, None while it doesn't interrupt you."""
    if not isinstance(att, dict):
        return None
    origin = str(att.get("origin") or rec["id"])
    return f"{origin}+" if att.get("reminded") else origin


def payload(device: str, ids: list[str]) -> dict[str, Any]:
    """`host`: this phone's own id here, so it knows which of its hosts is asking. Never a word of the question."""
    body = "Something needs your answer." if len(ids) == 1 else f"{len(ids)} things need your answer."
    return {"aps": {"alert": {"title": "Greenlight", "body": body}, "sound": "default", "mutable-content": 1, "category": "question", "thread-id": "questions"},
            "host": device, **({"question": ids[0]} if len(ids) == 1 else {"questions": ids})}


def _stale_closures(told: list[str], ids: dict[str, list[str]], open_origins: set[str], active_rids: set[str]) -> tuple[list[str], list[str]]:
    """(told entries fully closed, record ids to retract) excluding any record id that is still active."""
    closed: list[str] = []
    closed_ids: list[str] = []
    seen: set[str] = set()
    for i in told:
        origin = i.rstrip("+")
        if origin in open_origins:
            continue
        mapped = ids.get(origin) or [origin]
        dead = [rid for rid in mapped if rid not in active_rids]
        if not dead:
            continue
        extra = [rid for rid in dead if rid not in seen]
        if closed_ids and len(closed_ids) + len(extra) > MAX_IDS:
            break
        if len(dead) == len(mapped):
            closed.append(i)
        for rid in extra:
            seen.add(rid)
            closed_ids.append(rid)
        if len(closed_ids) >= MAX_IDS:
            break
    return closed, closed_ids[:MAX_IDS]


def _retire_replaced(told: list[str], ids: dict[str, list[str]], new: list[tuple[str, str]]) -> list[str]:
    """Drop initial tags replaced by a reminder `+` and strip record ids taken over by a newer reopened origin."""
    replaced = {tag.rstrip("+") for tag, _ in new if tag.endswith("+")}
    new_origin_by_rid = {rid: tag.rstrip("+") for tag, rid in new}
    out = []
    for i in told:
        if i in replaced:
            continue
        origin = i.rstrip("+")
        mapped = ids.get(origin) or [origin]
        kept = [rid for rid in mapped if new_origin_by_rid.get(rid) in (None, origin)]
        if not kept:
            continue
        if len(kept) < len(mapped):
            ids[origin] = kept
        out.append(i)
    return out


def tick(devices: Any, now: float | None = None) -> None:
    """Tell each phone what's new since the last tick, and what closed. `devices`: phone_api's, which keeps each phone's
    `push` {"token", "topic", "sandbox", "told": [question ids]}."""
    global _quiet_until
    now = time.time() if now is None else now
    with devices() as doc:
        phones = [d for d in doc["devices"] if d.get("push")]
    if not phones or now < _quiet_until or (cfg := settings()) is None:
        return
    hours = away.load()
    all_recs = decisions.load()
    open_pings = [(idx, r) for idx, r in enumerate(all_recs) if r.get("via") == "ping" and decisions.is_open(r)]
    open_items = [(n, r["id"]) for idx, r in open_pings if (n := news(r, attention.sent(r, all_recs, idx)))]
    open_origins = {tag.rstrip("+") for tag, _ in open_items} | {r["id"] for _, r in open_pings}
    active_rids = {rid for _, rid in open_items}
    due = [] if away.holds("", now, hours) else open_items
    for d in phones:
        told = list(d["push"].get("told") or ())
        ids = {k: list(v) for k, v in (d["push"].get("ids") or {}).items() if isinstance(v, list)}
        told_set = set(told)
        new = [(tag, rid) for tag, rid in due if tag not in told_set][:MAX_IDS]
        closed, closed_ids = _stale_closures(told, ids, open_origins, active_rids)
        if not new and not closed_ids:
            continue
        with diag.span("phone", op="push", outcome="new" if new else "closed", name_h=diag.h(d["id"])) as sp:
            try:
                if closed_ids:
                    send(cfg, d["push"], {"aps": {"content-available": 1}, "host": d["id"], "closed": closed_ids}, f"closed {closed_ids[0]}", now)
                    closed_set = set(closed_ids)
                    for k, v in list(ids.items()):
                        if k not in open_origins:
                            ids[k] = [rid for rid in v if rid not in closed_set]
                    told = [i for i in told if i not in closed]
                    _note(devices, d, told, ids)
                if new:
                    new_tags, new_ids = [tag for tag, _ in new], [rid for _, rid in new]
                    send(cfg, d["push"], payload(d["id"], new_ids), new_tags[0] if len(new_tags) == 1 else f"several {new_tags[0]}", now)
                    for tag, rid in new:
                        origin = tag.rstrip("+")
                        pushed = list(ids.get(origin) or ([origin] if origin in told_set else []))
                        if rid not in pushed:
                            pushed.append(rid)
                        ids[origin] = pushed
                    told = _retire_replaced(told, ids, new) + new_tags
                    _note(devices, d, told, ids)
            except NotSent as e:
                sp["did"] = "gone" if e.gone else "retry"
                if e.gone:
                    _note(devices, d, None)
                else:
                    _quiet_until = now + RETRY_SECS


def _note(devices: Any, phone: dict[str, Any], told: list[str] | None, ids: dict[str, list[str]] | None = None) -> None:
    """Remember what this phone was told; None: its push token is dead. Left alone if the phone sent a new token meanwhile."""
    with devices(write=True) as doc:
        for d in doc["devices"]:
            if d["id"] == phone["id"] and (d.get("push") or {}).get("token") == phone["push"]["token"]:
                if told is None:
                    d.pop("push")
                else:
                    d["push"]["told"] = told
                    if ids is not None:
                        live = {t.rstrip("+") for t in told}
                        kept = {k: v for k, v in ids.items() if k in live and v != [k]}
                        if kept:
                            d["push"]["ids"] = kept
                        else:
                            d["push"].pop("ids", None)


def register(devices: Any, device: str, doc: dict[str, Any]) -> bool:
    """Keep a phone's push token; an empty one stops pushes to it. False: it isn't one. What's open now is on its screen already,
    but for what was asked a moment ago."""
    tok, topic, sandbox = doc.get("token"), doc.get("topic"), doc.get("sandbox")
    if tok != "" and not (isinstance(tok, str) and re.fullmatch(r"[0-9a-f]{32,200}", tok) and isinstance(topic, str)
                          and re.fullmatch(r"[A-Za-z0-9.-]{1,155}", topic) and isinstance(sandbox, bool)):
        return False
    with devices(write=True) as book:
        for d in book["devices"]:
            if d["id"] != device:
                continue
            was = d.pop("push", None) or {}
            if tok:
                if was.get("token") == tok:
                    push: dict[str, Any] = {"token": tok, "topic": topic, "sandbox": sandbox, "told": was["told"]}
                    if was.get("ids"):
                        push["ids"] = was["ids"]
                else:
                    all_recs = decisions.load()
                    told, ids, cutoff = [], {}, time.time() - FRESH_SECS
                    for idx, r in enumerate(all_recs):
                        if not decisions.is_open(r):
                            continue
                        att = attention.sent(r, all_recs, idx)
                        if att and (n := news(r, att)) and max(att.get("ts") or 0, att.get("reminded") or 0) < cutoff:
                            told.append(n)
                            if r["id"] != (origin := n.rstrip("+")):
                                ids[origin] = [r["id"]]
                    push = {"token": tok, "topic": topic, "sandbox": sandbox, "told": told} | ({"ids": ids} if ids else {})
                d["push"] = push
    return True


def test(devices: Any) -> int:
    """`phone_api.py push`: send every phone a test, and say what Apple said."""
    if (cfg := settings()) is None:
        print("There is no push key. Add phone.push to config.json; docs/iphone.md has the steps.")
        return 2
    with devices() as doc:
        phones = list(doc["devices"])
    bad = not phones
    for d in phones:
        try:
            if d.get("pending"):
                raise NotSent(f"it isn't allowed yet; run phone_api.py allow {d['id']}")
            if not d.get("push"):
                raise NotSent("notifications are off on that phone, or Greenlight hasn't been opened there since it was paired")
            send(cfg, d["push"], {"aps": {"alert": {"title": "Greenlight", "body": "Push works."}, "sound": "default"}}, "test")
            print(f"{d['name']}: Apple took it")
        except NotSent as e:
            bad = True
            print(f"{d['name']}: not sent, {e}")
    if not phones:
        print("No phones are paired.")
    return 1 if bad else 0
