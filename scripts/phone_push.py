"""Push for the iPhone app, from this host straight to Apple (phone_api.py runs it).

A phone hears about a question when attention.py says it interrupts you, and once more for its one reminder; away hours hold both. The
push names the question by id and says nothing about it; the phone fetches the words over Tailscale. When an already-told question is
superseded by the same question, a passive soundless push hands the phone the live id (including during away hours) and retracts the
superseded id. When a question it was told about closes, a silent push lets the phone take the notification down.

config.json `phone.push`: {"key": "~/.greenlight/apns.p8", "key_id": "…", "team_id": "…"}, from developer.apple.com › Keys. Without it
nothing is sent. Apple needs HTTP/2 and an ES256 signature, which Python's standard library has neither of: curl and openssl do them."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from typing import Any, NamedTuple

import attention
import away
import decisions
import diag
import phone_chief
import phone_live
from _gl import config_store

APPLE = {False: "https://api.push.apple.com", True: "https://api.sandbox.push.apple.com"}
JWT_SECS = 40 * 60  # Apple takes one between 20 and 60 minutes old
RETRY_SECS = 60
EXPIRES_SECS = 12 * 3600
MAX_IDS = 50  # in one push: Apple takes 4 KB
FRESH_SECS = 15  # a question newer than this may have come after the phone last asked for the list
GONE = {"Unregistered", "BadDeviceToken", "DeviceTokenNotForTopic", "ExpiredToken"}  # this phone's push token is no good: it sends a new one when it opens
_jwt: tuple[str, float, str] = ("", 0.0, "")  # (settings it was made from, when, token)
_quiet: dict[str, float] = {}  # by phone: not tried again until then
CHIEF = "chief:"  # what a phone was told: a question's id, or this and the message Chief waits under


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
    return out | {"key": str(phone_live.private_file("phone.push.key", out["key"]))}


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
    aps = payload["aps"]
    silent = "alert" not in aps
    passive = aps.get("interruption-level") == "passive"
    code, text = _curl(f"{APPLE[to['sandbox']]}/3/device/{to['token']}", {
        "authorization": f"bearer {token(cfg, now)}", "apns-topic": to["topic"], "apns-push-type": "background" if silent else "alert",
        "apns-priority": "5" if silent or passive else "10", "apns-expiration": str(int(now) + EXPIRES_SECS), "apns-collapse-id": collapse[:64],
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


def payload(device: str, ids: list[str], *, quiet: bool = False) -> dict[str, Any]:
    """`host`: this phone's own id here, so it knows which of its hosts is asking. Never a word of the question.
    `quiet`: passive replacement for a superseded question so the phone keeps the live id without a second buzz."""
    if ids[0].startswith(CHIEF):
        return {"aps": {"alert": {"title": "Greenlight", "body": "Chief needs your OK to go on."}, "sound": "default", "mutable-content": 1, "thread-id": "chief"},
                "host": device, "chief": ids[0]}
    body = "Something needs your answer." if len(ids) == 1 else f"{len(ids)} things need your answer."
    aps: dict[str, Any] = {"alert": {"title": "Greenlight", "body": body}, "mutable-content": 1, "category": "question", "thread-id": "questions"}
    if quiet:
        aps["interruption-level"] = "passive"
    else:
        aps["sound"] = "default"
    return {"aps": aps, "host": device, **({"question": ids[0]} if len(ids) == 1 else {"questions": ids})}


class _OpenSnap(NamedTuple):
    items: list[tuple[str, str]]
    due: list[tuple[str, str]]
    origins: set[str]
    active_rids: set[str]
    ping_ids: set[str]


def _dead_ids(origin: str, mapped: list[str], snap: _OpenSnap) -> list[str]:
    """Dead record ids under `origin`: for an open origin, only superseded ids once a live active id is already pushed."""
    if origin in snap.origins and not any(rid in snap.active_rids for rid in mapped):
        return []
    return [rid for rid in mapped if rid not in snap.ping_ids]


def _stale_closures(told: list[str], ids: dict[str, list[str]], snap: _OpenSnap) -> tuple[list[str], list[str]]:
    """(told entries fully closed, record ids to retract) excluding active or still-open record ids."""
    closed: list[str] = []
    closed_ids: list[str] = []
    seen: set[str] = set()
    for i in told:
        origin = i.rstrip("+")
        mapped = ids.get(origin) or [origin]
        dead = _dead_ids(origin, mapped, snap)
        if not dead:
            continue
        extra = [rid for rid in dead if rid not in seen]
        if closed_ids and len(closed_ids) + len(extra) > MAX_IDS:
            break
        take = extra[:MAX_IDS - len(closed_ids)]
        seen.update(take)
        closed_ids.extend(take)
        if origin not in snap.origins and len(dead) == len(mapped) and len(take) == len(extra):
            closed.append(i)
        if len(closed_ids) >= MAX_IDS:
            break
    return closed, closed_ids


def _superseded_updates(
    open_items: list[tuple[str, str]],
    told: list[str],
    told_set: set[str],
    ids: dict[str, list[str]],
    skip_origins: set[str],
) -> list[tuple[str, str]]:
    """Already-told interrupting questions whose live open record id changed (superseded), needing a quiet id refresh.
    Matches by origin (skipping origins handled by `new`) so a pending reminder held by away hours still refreshes its live id."""
    told_by_origin = {t.rstrip("+"): t for t in told}
    out: list[tuple[str, str]] = []
    for tag, rid in open_items:
        origin = tag.rstrip("+")
        if origin in skip_origins:
            continue
        existing = tag if tag in told_set else told_by_origin.get(origin)
        if existing is None:
            continue
        if rid not in (ids.get(origin) or [origin]):
            out.append((existing, rid))
            if len(out) >= MAX_IDS:
                break
    return out


def _record_pushed(ids: dict[str, list[str]], origin: str, rid: str, *, seed_origin: bool) -> None:
    """Append `rid` to `ids[origin]` if not already tracked, seeding `[origin]` when that origin was already told."""
    pushed = list(ids.get(origin) or ([origin] if seed_origin else []))
    if rid not in pushed:
        pushed.append(rid)
    ids[origin] = pushed


def _retract_closed(
    cfg: dict[str, str],
    devices: Any,
    phone: dict[str, Any],
    told: list[str],
    ids: dict[str, list[str]],
    closed: list[str],
    closed_ids: list[str],
    snap: _OpenSnap,
    now: float,
) -> list[str]:
    """Send a silent closure push, strip retracted ids from `ids`, and persist the phone's updated push state."""
    send(cfg, phone["push"], {"aps": {"content-available": 1}, "host": phone["id"], "closed": closed_ids}, f"closed {closed_ids[0]}", now)
    closed_set = set(closed_ids)
    for k, v in list(ids.items()):
        if k not in snap.origins or any(rid in snap.active_rids for rid in v):
            ids[k] = [rid for rid in v if rid not in closed_set]
    told = [i for i in told if i not in closed]
    _note(devices, phone, told, ids)
    return told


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


def _push_new(
    cfg: dict[str, str], devices: Any, phone: dict[str, Any], told: list[str], ids: dict[str, list[str]], new: list[tuple[str, str]], now: float,
) -> list[str]:
    """One push for all of `new`, remembered as told."""
    tags = [tag for tag, _ in new]
    send(cfg, phone["push"], payload(phone["id"], [rid for _, rid in new]), tags[0] if len(tags) == 1 else f"several {tags[0]}", now)
    before = set(told)
    for tag, rid in new:
        origin = tag.rstrip("+")
        _record_pushed(ids, origin, rid, seed_origin=origin in before)
    told = _retire_replaced(told, ids, new) + tags
    _note(devices, phone, told, ids)
    return told


def _push_phone(cfg: dict[str, str], devices: Any, d: dict[str, Any], snap: _OpenSnap, now: float) -> bool:
    """Sync one phone's notifications; returns False on a retryable NotSent failure."""
    told = list(d["push"].get("told") or ())
    ids = {k: list(v) for k, v in (d["push"].get("ids") or {}).items() if isinstance(v, list)}
    told_set = set(told)
    new = [(tag, rid) for tag, rid in snap.due if tag not in told_set][:MAX_IDS]
    new_origins = {tag.rstrip("+") for tag, _ in new}
    updates = _superseded_updates(snap.items, told, told_set, ids, new_origins)
    closed, closed_ids = _stale_closures(told, ids, snap)
    if not new and not updates and not closed_ids:
        return True
    outcome = "new" if new else "update" if updates else "closed"
    with diag.span("phone", op="push", outcome=outcome, name_h=diag.h(d["id"])) as sp:
        try:
            if closed_ids:
                told = _retract_closed(cfg, devices, d, told, ids, closed, closed_ids, snap, now)
            # Chief's is a push of its own: the phone finds the others' words among the questions, and would drop it
            for batch in ([n for n in new if not n[0].startswith(CHIEF)], [n for n in new if n[0].startswith(CHIEF)]):
                if batch:
                    told = _push_new(cfg, devices, d, told, ids, batch, now)
            for tag, rid in updates:
                send(cfg, d["push"], payload(d["id"], [rid], quiet=True), tag, now)
                _record_pushed(ids, tag.rstrip("+"), rid, seed_origin=True)
                _note(devices, d, told, ids)
            if touched := {tag.rstrip("+") for tag, _ in updates + new}:
                post_told = [i for i in told if i.rstrip("+") in touched]
                post_closed, post_ids = _stale_closures(post_told, ids, snap)
                if post_ids:
                    _retract_closed(cfg, devices, d, told, ids, post_closed, post_ids, snap, now)
        except NotSent as e:
            sp["did"] = "gone" if e.gone else "retry"
            if e.gone:
                _note(devices, d, None)
            else:
                return False
    return True


def _waiting_ids() -> list[str]:
    if phone_chief.waiting is not phone_chief._default_waiting:
        w = phone_chief.waiting()
        return [w] if w else []
    return phone_chief.waiting_all()


def tick(devices: Any, now: float | None = None) -> None:
    """Tell each phone what's new since the last tick, and what closed. `devices`: phone_api's, which keeps each phone's
    `push` {"token", "topic", "sandbox", "told": [question ids]}."""
    now = time.time() if now is None else now
    with devices() as doc:
        phones = [d for d in doc["devices"] if d.get("push")]
    if not phones or (cfg := settings()) is None:
        return
    hours = away.load()
    all_recs = decisions.load()
    open_pings = [(idx, r) for idx, r in enumerate(all_recs) if r.get("via") == "ping" and decisions.is_open(r)]
    open_items = [(n, r["id"]) for idx, r in open_pings if (n := news(r, attention.sent(r, all_recs, idx)))]
    ping_ids = {r["id"] for _, r in open_pings}
    due = [] if away.holds("", now, hours) else list(open_items)
    for waits in _waiting_ids():  # its approval is no question of the journal's, but it blocks Chief the same way
        chief = (CHIEF + waits, CHIEF + waits)
        open_items.append(chief)
        ping_ids.add(chief[1])
        due += [] if away.holds("chief", now, hours) else [chief]
    snap = _OpenSnap(
        items=open_items,
        due=due,
        origins={tag.rstrip("+") for tag, _ in open_items} | ping_ids,
        active_rids={rid for _, rid in open_items},
        ping_ids=ping_ids,
    )
    for d in phones:
        if now >= _quiet.get(d["id"], 0) and not _push_phone(cfg, devices, d, snap, now):
            _quiet[d["id"]] = now + RETRY_SECS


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
                    for waits in _waiting_ids():
                        told.append(CHIEF + waits)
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
