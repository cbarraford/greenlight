#!/usr/bin/env python3
"""Event-triggered System-One re-verification for unstructured / freeform open pings.

Deterministic pings are cleared by `ping_validity.py` (`valid_while` predicates and fast local checks).
Unstructured pings (such as `task-due` reminders, `bughunt-summary`, Chief asks, or keyless/freeform
notifications) have no reliable deterministic predicate, so this module checks them ONLY when new
evidence arrives after the ping was sent, with a strict fail-open confidence threshold (>= 0.9),
per-record cooldown, and per-tick cap.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

REVERIFY_COOLDOWN = 900  # s between checks on the same record
MAX_PER_TICK = 3
MIN_CONFIDENCE = 0.9
UNSTRUCTURED_KINDS = frozenset({
    "task-due", "task-stalled", "bughunt-summary", "check-in", "watch", "proactive", "other", "custom",
})


def _state_dir() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _cache_path() -> Path:
    return _state_dir() / "ping_reverify.json"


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
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, p)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _is_candidate(rec: dict[str, Any]) -> bool:
    if rec.get("valid_while") or rec.get("reopened_ts"):
        return False
    kind = str(rec.get("kind") or "other").lower()
    key = str(rec.get("key") or "")
    return not key or kind in UNSTRUCTURED_KINDS or key.startswith(("@bughunt", "@task:"))


def _iso_ts(val: Any) -> float | None:
    if not isinstance(val, str) or not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _row_has_post_ping_activity(row: dict[str, Any], ping_ts: float, active_ws: set[str]) -> bool:
    if row.get("changed"):
        return True
    name = str(row.get("name") or "")
    if name and name in active_ws:
        return True
    mr = row.get("mr") or {}
    for field in ("merged_at", "updated_at"):
        ts = _iso_ts(mr.get(field))
        if ts is not None and ts > ping_ts:
            return True
    return False


def _gather_evidence(rec: dict[str, Any], rows: list[dict[str, Any]], recent_decisions: list[dict[str, Any]]) -> dict[str, Any]:
    """Collect structured post-ping evidence relevant to `rec`, or empty dict if nothing new happened."""
    ping_ts = float(rec.get("ts") or 0)
    q_text = str(rec.get("question") or "").lower()
    ws_names = {str(rec.get("workspace") or "")} | {
        str(w.get("workspace") or "") for w in (rec.get("workspaces") or []) if isinstance(w, dict)
    }
    ws_names.discard("")
    newer_answers: list[dict[str, Any]] = []
    active_ws: set[str] = set()
    for d in recent_decisions:
        if d.get("id") == rec.get("id"):
            continue
        ans_ts = d.get("answered") or d.get("closed_ts") or 0
        if not isinstance(ans_ts, int | float) or isinstance(ans_ts, bool) or float(ans_ts) <= ping_ts:
            continue
        d_ws = str(d.get("workspace") or "")
        if (d_ws and d_ws in ws_names) or (d.get("key") and d.get("key") == rec.get("key")):
            if d_ws:
                active_ws.add(d_ws)
            newer_answers.append({
                "workspace": d_ws,
                "question": str(d.get("question") or "")[:120],
                "answer": str(d.get("answer") or d.get("closed") or "")[:120],
            })
    matched_rows: list[dict[str, Any]] = []
    for r in rows:
        name = str(r.get("name") or "")
        if not name:
            continue
        mentioned = name in ws_names or (
            len(name) >= 4 and re.search(rf"(?<![\w-]){re.escape(name.lower())}(?![\w-])", q_text) is not None
        )
        if not mentioned or not _row_has_post_ping_activity(r, ping_ts, active_ws):
            continue
        mr = r.get("mr") or {}
        nxt = r.get("next") or {}
        matched_rows.append({
            "workspace": name,
            "owner": nxt.get("owner"),
            "step": nxt.get("step"),
            "action": str(nxt.get("action") or "")[:120],
            "mr_state": mr.get("state"),
            "mr_sha": str(mr.get("sha") or "")[:12],
            "changed": r.get("changed"),
        })
    if not matched_rows and not newer_answers:
        return {}
    return {"workspaces": matched_rows[:5], "newer_decisions": newer_answers[:5]}


def _evidence_digest(evidence: dict[str, Any]) -> str:
    raw = json.dumps(evidence, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]  # noqa: S324 - cache key, not security


def find_candidates(
    recs: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    now: float | None = None,
    cache: dict[str, Any] | None = None,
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
        prev = seen.get(rid) or {}
        if isinstance(prev.get("ts"), int | float) and t - float(prev["ts"]) < REVERIFY_COOLDOWN:
            continue
        ev = _gather_evidence(rec, rows, recs)
        if not ev:
            continue
        digest = _evidence_digest(ev)
        if prev.get("digest") == digest:
            continue
        out.append((rec, ev, digest))
    return out


def reverify_ping(
    rec: dict[str, Any],
    evidence: dict[str, Any],
    *,
    judge_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Ask System One whether `rec` is definitively obsolete given `evidence`. Fails open."""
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
    except Exception:  # noqa: BLE001 - fail open on judge errors
        return False, ""
    if not isinstance(verdict, dict):
        return False, ""
    prob = verdict.get("prob")
    if verdict.get("value") is True and isinstance(prob, int | float) and not isinstance(prob, bool) and float(prob) >= MIN_CONFIDENCE:
        why = str(verdict.get("reason") or verdict.get("why") or "superseded by newer activity").strip()[:120]
        return True, why or "superseded by newer activity"
    return False, ""


def reverify_open(
    rows: list[dict[str, Any]],
    *,
    judge_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    now: float | None = None,
) -> int:
    """Re-verify bounded unstructured open pings and clear confirmed-obsolete ones."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import ping_validity  # noqa: PLC0415
    t = time.time() if now is None else now
    recs = decisions.load()
    cache = _load_cache()
    open_ids = {str(r.get("id") or r.get("key") or "") for r in recs if decisions.is_open(r)}
    open_ids.discard("")
    pruned = {k: v for k, v in cache.items() if k in open_ids}
    cache_changed = len(pruned) != len(cache)
    cache = pruned
    candidates = find_candidates(recs, rows, now=t, cache=cache)
    if not candidates:
        if cache_changed:
            with contextlib.suppress(OSError):
                _save_cache(cache)
        return 0
    open_pings = greenlight.pinged()
    closed = 0
    for rec, ev, digest in candidates:
        rid = str(rec.get("id") or rec.get("key") or "")
        cache[rid] = {"ts": t, "digest": digest}
        obsolete, why = reverify_ping(rec, ev, judge_fn=judge_fn)
        if not obsolete:
            continue
        key = rec.get("key")
        kind = str(rec.get("kind") or "other")
        ws_id = str(rec.get("worktree_id") or rec.get("workspace") or "") or None
        if key and key in open_pings:
            greenlight.resolve(key, f"auto-cleared: {why}")
            diag.event("ping_clear", ping_kind=ping_validity.diag_kind(kind), via="llm", reason="obsolete",
                       ws_h=diag.h(ws_id) if ws_id else None)
            cache.pop(rid, None)
            closed += 1
        elif not key and rec.get("id"):
            if ping_validity.resolve_keyless_record(str(rec["id"]), f"auto-cleared: {why}", "obsolete", kind, ws_id, via="llm"):
                cache.pop(rid, None)
                closed += 1
    with contextlib.suppress(OSError):
        _save_cache(cache)
    return closed
