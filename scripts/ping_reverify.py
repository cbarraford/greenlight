#!/usr/bin/env python3
"""Event-triggered System-One re-verification for unstructured / freeform open pings.

Deterministic pings are cleared by `ping_validity.py` (`valid_while` predicates and fast local checks).
Unstructured pings (such as `task-due` reminders, `bughunt-summary`, Chief asks, or keyless/freeform
notifications) have no reliable deterministic predicate, so this module checks them ONLY when new
evidence arrives after the ping was sent, with a strict fail-open confidence threshold (>= 0.9),
per-record cooldown, and per-tick cap.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import ping_validity  # noqa: E402

REVERIFY_COOLDOWN = 900  # s between checks on the same record
MAX_PER_TICK = 3
MIN_CONFIDENCE = 0.9
UNSTRUCTURED_KINDS = frozenset({
    "task-due", "task-stalled", "bughunt-summary", "check-in", "watch", "proactive", "other", "custom",
})
_ALLOWED_AT_PREFIXES = ("@bughunt", "@task:")
_DEFAULT_WHY = "superseded by newer activity"


def _cache_path() -> Path:
    return diag.home() / "ping_reverify.json"


def _load_cache() -> dict[str, Any]:
    try:
        with open(_cache_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(data: dict[str, Any]) -> None:
    p = _cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _is_candidate(rec: dict[str, Any]) -> bool:
    if rec.get("via") != "ping" or rec.get("valid_while") or rec.get("user_reopened") or rec.get("reopened_ts"):
        return False
    key = str(rec.get("key") or "")
    if key.startswith("@") and not key.startswith(_ALLOWED_AT_PREFIXES):
        return False
    kind = str(rec.get("kind") or "other").lower()
    return not key or kind in UNSTRUCTURED_KINDS or key.startswith(_ALLOWED_AT_PREFIXES)


def _mentions_workspace(name: str, q_text: str) -> bool:
    if len(name) < 4 or not q_text:
        return False
    return bool(re.search(rf"(?<![\w/.-]){re.escape(name)}(?![\w/-])", q_text, re.I))


def _gather_evidence(
    rec: dict[str, Any],
    rows: list[dict[str, Any]],
    recent_decisions: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Collect stable structured evidence relevant to `rec`, plus whether any matched row reported `changed`."""
    ping_ts = ping_validity.effective_ping_ts(rec)
    q_text = str(rec.get("question") or "")
    ws_names = {str(rec.get("workspace") or "")} | {
        str(w.get("workspace") or "") for w in (rec.get("workspaces") or []) if isinstance(w, dict)
    }
    ws_names.discard("")
    matched_rows: list[dict[str, Any]] = []
    has_changed = False
    for r in rows:
        if ping_validity.row_uncertain(r):
            continue
        name = str(r.get("name") or "")
        if not name:
            continue
        if name in ws_names or _mentions_workspace(name, q_text):
            mr = r.get("mr") or {}
            nxt = r.get("next") or {}
            if r.get("changed"):
                has_changed = True
            matched_rows.append({
                "workspace": name,
                "owner": nxt.get("owner"),
                "step": nxt.get("step"),
                "action": str(nxt.get("action") or "")[:120],
                "mr_state": mr.get("state"),
                "mr_sha": str(mr.get("sha") or "")[:12],
            })
            if len(matched_rows) >= 5:
                break
    newer_answers: list[dict[str, Any]] = []
    for d in recent_decisions:
        if d.get("id") == rec.get("id"):
            continue
        ans_ts = d.get("answered") or d.get("closed_ts") or 0
        if not ping_validity.is_num(ans_ts) or float(ans_ts) <= ping_ts:
            continue
        d_ws = str(d.get("workspace") or "")
        if (d_ws and d_ws in ws_names) or (d.get("key") and d.get("key") == rec.get("key")):
            newer_answers.append({
                "workspace": d_ws,
                "question": str(d.get("question") or "")[:120],
                "answer": str(d.get("answer") or d.get("closed") or "")[:120],
            })
    if not matched_rows and not newer_answers:
        return {}, False
    return {"workspaces": matched_rows, "newer_decisions": newer_answers[:5]}, has_changed


def _has_post_ping_change(
    ev: dict[str, Any],
    *,
    has_changed: bool,
    ping_ts: float,
    scan_started: float | None,
) -> bool:
    if ev.get("newer_decisions"):
        return True
    return bool(has_changed and scan_started is not None and ping_ts > 0 and ping_ts < int(scan_started))


def _evidence_digest(evidence: dict[str, Any]) -> str:
    raw = json.dumps(evidence, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]  # noqa: S324 - cache key, not security


def _asked_count(rec: dict[str, Any]) -> int:
    return int(rec["asked"]) if ping_validity.is_num(rec.get("asked")) else 1


def _cache_reasked(rec: dict[str, Any], prev: Any) -> tuple[float, bool]:
    """Return `(prev_ts, reasked)` for a cached reverify entry."""
    if not isinstance(prev, dict):
        return 0.0, False
    prev_ts = float(prev["ts"]) if ping_validity.is_num(prev.get("ts")) else 0.0
    ping_ts = ping_validity.effective_ping_ts(rec)
    asked = _asked_count(rec)
    if ping_validity.is_num(prev.get("ping_ts")) or ping_validity.is_num(prev.get("asked")):
        prev_ping_ts = float(prev["ping_ts"]) if ping_validity.is_num(prev.get("ping_ts")) else 0.0
        prev_asked = int(prev["asked"]) if ping_validity.is_num(prev.get("asked")) else 1
        return prev_ts, (ping_ts > prev_ping_ts) or (asked > prev_asked)
    return prev_ts, prev_ts > 0 and ping_ts > prev_ts


def _baseline_entry(rec: dict[str, Any], digest: str) -> dict[str, Any]:
    return {
        "baseline": digest,
        "ts": 0,
        "ping_ts": ping_validity.effective_ping_ts(rec),
        "asked": _asked_count(rec),
    }


def find_candidates(
    recs: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    now: float | None = None,
    cache: dict[str, Any] | None = None,
    scan_started: float | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], str]]:
    """Return up to `MAX_PER_TICK` `(rec, evidence, digest)` tuples ready for re-verification."""
    import decisions  # noqa: PLC0415
    t = time.time() if now is None else now
    seen = _load_cache() if cache is None else cache
    out: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for rec in recs:
        if len(out) >= MAX_PER_TICK:
            break
        if not decisions.is_open(rec) or not _is_candidate(rec):
            continue
        rid = str(rec.get("id") or rec.get("key") or "")
        if not rid:
            continue
        prev = seen.get(rid)
        prev_ts, reasked = _cache_reasked(rec, prev)
        if prev_ts > 0 and not reasked and t - prev_ts < REVERIFY_COOLDOWN:
            continue
        ev, has_changed = _gather_evidence(rec, rows, recs)
        if not ev:
            continue
        digest = _evidence_digest(ev)
        ping_ts = ping_validity.effective_ping_ts(rec)
        if ping_validity.scan_predates_ping(rec, scan_started) and not ev.get("newer_decisions"):
            legacy_base = (
                isinstance(prev, dict)
                and prev_ts == 0
                and not (ping_validity.is_num(prev.get("ping_ts")) or ping_validity.is_num(prev.get("asked")))
            )
            if not isinstance(prev, dict) or reasked or legacy_base:
                seen[rid] = _baseline_entry(rec, digest)
            continue
        if not isinstance(prev, dict) or reasked:
            if not _has_post_ping_change(ev, has_changed=has_changed, ping_ts=ping_ts, scan_started=scan_started):
                seen[rid] = _baseline_entry(rec, digest)
                continue
        elif prev.get("digest") == digest or prev.get("baseline") == digest:
            continue
        out.append((rec, ev, digest))
    return out


def _judge_obsolete(
    rec: dict[str, Any],
    evidence: dict[str, Any],
    *,
    judge_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
) -> tuple[bool, bool]:
    """Return `(obsolete, evaluated)` where `evaluated` is False on judge errors or unconfigured local fallback."""
    if judge_fn is None:
        import decide  # noqa: PLC0415
        judge_fn = decide.bool
    state = {
        "open_notification": str(rec.get("question") or "")[:400],
        "kind": str(rec.get("kind") or "other"),
        "asked_ts": rec.get("ts"),
        "newer_evidence": evidence,
    }
    question = (
        "Has this open notification already been resolved, completed, or made obsolete by the newer evidence? "
        "Answer true ONLY if you are certain the user no longer needs to act on it."
    )
    try:
        verdict = judge_fn(state, question)
    except Exception as e:  # noqa: BLE001 - fail open on judge errors
        diag.event("ping_reverify", op="judge", err=type(e).__name__)
        return False, False
    if not isinstance(verdict, dict) or verdict.get("provider") == "local":
        return False, False
    prob = verdict.get("prob")
    if verdict.get("value") is True and ping_validity.is_num(prob) and float(prob) >= MIN_CONFIDENCE:
        return True, True
    return False, True


def reverify_open(
    rows: list[dict[str, Any]],
    *,
    judge_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    now: float | None = None,
    scan_started: float | None = None,
) -> int:
    """Re-verify bounded unstructured open pings and clear confirmed-obsolete ones."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    t = time.time() if now is None else now
    recs = decisions.load()
    open_ids = {
        str(r.get("id") or r.get("key") or "")
        for r in recs
        if decisions.is_open(r) and _is_candidate(r)
    } - {""}
    raw_cache = _load_cache()
    cache = {k: v for k, v in raw_cache.items() if k in open_ids}
    dirty = len(cache) != len(raw_cache)
    before = dict(cache)
    candidates = find_candidates(recs, rows, now=t, cache=cache, scan_started=scan_started)
    if cache != before:
        dirty = True
    closed = 0
    if candidates:
        open_pings = greenlight.pinged()
        for rec, ev, digest in candidates:
            rid = str(rec.get("id") or rec.get("key") or "")
            obsolete, evaluated = _judge_obsolete(rec, ev, judge_fn=judge_fn)
            if evaluated:
                prev_entry = cache.get(rid) if isinstance(cache.get(rid), dict) else None
                _, reasked = _cache_reasked(rec, prev_entry)
                prev_base = prev_entry.get("baseline") if prev_entry and not reasked else None
                entry: dict[str, Any] = {
                    "ts": t,
                    "digest": digest,
                    "ping_ts": ping_validity.effective_ping_ts(rec),
                    "asked": _asked_count(rec),
                }
                if prev_base:
                    entry["baseline"] = prev_base
                cache[rid] = entry
                dirty = True
            if not obsolete:
                continue
            key = rec.get("key")
            kind = str(rec.get("kind") or "other")
            ws_id = str(rec.get("worktree_id") or rec.get("workspace") or "") or None
            if key and key in open_pings:
                greenlight.resolve(key, f"auto-cleared: {_DEFAULT_WHY}")
                diag.event("ping_clear", ping_kind=ping_validity.ping_kind_token(kind), via="llm", reason="obsolete",
                           ws_h=diag.h(ws_id) if ws_id else None)
                cache.pop(rid, None)
                dirty = True
                closed += 1
            elif not key and rec.get("id"):
                if ping_validity.resolve_keyless_record(str(rec["id"]), f"auto-cleared: {_DEFAULT_WHY}", "obsolete", kind, ws_id, via="llm"):
                    cache.pop(rid, None)
                    dirty = True
                    closed += 1
    if dirty:
        try:
            _save_cache(cache)
        except OSError as e:
            diag.event("ping_reverify", op="save_cache", err=type(e).__name__)
    return closed
