#!/usr/bin/env python3
"""Weekly fleet review: zombies, loopers, harness-by-step results, throughput, and at most 3 one-tap proposals.

    bench.py review [--since 7d] [--out FILE] [--no-desk] [--json]
    diag.py  review [--since 7d] [--out FILE] [--no-desk] [--json]
    bench.py review apply <proposal_id> [--mode park|kill] [--json]
    bench.py review undo [<action_id>] [--latest] [--json]
    bench.py review proposals [--json]

Builds a private HTML report in $GREENLIGHT_HOME/reports/ (mode 0600, using brand/DESIGN.md tokens)
and one Desk item (kind `fleet-review`, delivery `desk`) from:
  - zombies: active workspaces with no step change in 7+ days
  - loopers: workspaces with the most dispatches or stuck asks without a step change
  - pass rate and average rounds by harness per step, always beside sample count `n`
  - merges per day and dispatches per merge
ending in at most 3 one-tap proposals:
  - park or kill named zombies (proposals only, park as default)
  - a guardrails routing change for a step when n >= 20 on both sides
  - finish-first: hold new intake until the land queue drains

Stdlib only; lazy-imported by bench.py and diag.py.
"""
from __future__ import annotations

import argparse
import bisect
import contextlib
import datetime
import hashlib
import hmac
import html as html_mod
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench  # noqa: E402
import decisions as decisions_mod  # noqa: E402
import diag  # noqa: E402
import greenlight as greenlight_mod  # noqa: E402
import guardrails as guardrails_mod  # noqa: E402
import harness as harness_mod  # noqa: E402
import intake as intake_mod  # noqa: E402
import tokens as tokens_mod  # noqa: E402
import ws_state  # noqa: E402
from _gl import state_io  # noqa: E402

ZOMBIE_DAYS = 7
LOOPER_MIN_DISPATCHES = 2
LOOPER_MIN_STUCK_ASKS = 2
ROUTING_MIN_N = 20
ROUTING_MIN_DELTA = 0.10
FINISH_FIRST_THRESHOLD = 2
MAX_PROPOSALS = 3
TOP_LOOPERS = 15

INACTIVE_OWNERS = frozenset({"done", "parked"})
INACTIVE_STEPS = frozenset({"done", "parked", "plan"})
NON_ROUTABLE_STEPS = frozenset({"unknown", "done", "parked", "error", "custom", "plan", "automation", "goal"})
STUCK_ASK_KINDS = frozenset({
    "agent-stuck", "agent-stalled", "agent-waiting", "audit-blocked", "review-verdict", "task-stalled",
})
VERIFY_STEPS = frozenset({"verified", "verify"})
SAFE_URL_RE = re.compile(r"^https?://", re.I)
_DS_TOKENS_RE = re.compile(r'<style id="ds-tokens">.*?</style><!-- /ds-tokens -->', re.S)


def _base(state: Path | None = None) -> Path:
    return Path(state) if state is not None else diag.home()


def reports_dir(state: Path | None = None) -> Path:
    return _base(state) / "reports"


def _ensure_private_dir(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def _num(x: Any) -> float | None:
    return bench._num(x)


def _is_default_state(state: Path | None) -> bool:
    if state is None:
        return True
    try:
        return Path(state).resolve() == diag.home().resolve()
    except OSError:
        return Path(state) == diag.home()


def _hash_for_state(value: Any, state: Path | None = None) -> str | None:
    if value is None or value == "":
        return None
    if _is_default_state(state):
        return diag.h(value)
    try:
        salt_bytes = (_base(state) / "diag" / "salt").read_bytes()
        if len(salt_bytes) < 16:
            return None
        digest = hmac.new(salt_bytes, str(value).encode(), hashlib.sha256).hexdigest()
        return next((digest[i:i + 10] for i in range(len(digest) - 9) if not digest[i:i + 10].isdigit()), digest[:10])
    except OSError:
        return None


def _read_diag_events(after: float, now: float, state: Path | None = None) -> list[dict[str, Any]]:
    if _is_default_state(state):
        raw = diag.read(after)
    else:
        base = _base(state) / "diag" / "events.jsonl"
        raw = []
        for f in [Path(f"{base}.{i}") for i in range(diag.KEEP, 0, -1)] + [base]:
            raw.extend(e for e in _read_jsonl(f) if (ts := _num(e.get("ts"))) is not None and ts >= after)
        raw.sort(key=lambda e: _num(e.get("ts")) or 0.0)
    return [e for e in raw if (ts := _num(e.get("ts"))) is not None and ts <= now]


def _canonical_harness(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        return "unknown"
    canon = harness_mod.canonical(name.strip())
    return canon if canon in harness_mod.H else name.strip()


def _parse_iso_ts(val: Any) -> float | None:
    if (n := _num(val)) is not None:
        return n / 1000.0 if n > 1e12 else n
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    with contextlib.suppress(ValueError):
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return dt.timestamp()
    return None


def _read_config(state: Path | None = None) -> dict[str, Any]:
    raw = state_io.read_json(_base(state) / "config.json", {})
    return raw if isinstance(raw, dict) else {}


def _read_last_rows(state: Path | None = None) -> list[dict[str, Any]]:
    raw = state_io.read_json(_base(state) / "last.json", {})
    rows = raw.get("rows") if isinstance(raw, dict) else None
    return [r for r in rows if isinstance(r, dict) and r.get("name")] if isinstance(rows, list) else []


def _card_candidates(r: dict[str, Any]) -> list[str]:
    name, wid = str(r.get("name") or ""), str(r.get("id") or "")
    keys: list[str] = []
    if r.get("card"):
        keys.append(str(r["card"]))
    if wid and name:
        keys.append(f"{name}@id-{ws_state.digest(wid)}")
    if name:
        keys.append(name)
    return list(dict.fromkeys(keys))


def _read_cards(rows: list[dict[str, Any]], state: Path | None = None) -> dict[str, dict[str, Any]]:
    """Map workspace id (or bare name when id is absent) -> card dict without cross-contaminating duplicates."""
    cards: dict[str, dict[str, Any]] = {}
    sdir = _base(state) / "state"
    for r in rows:
        wid = str(r.get("id") or "")
        for key in _card_candidates(r):
            raw = state_io.read_json(sdir / f"{ws_state.safe(key)}.json", None)
            if isinstance(raw, dict) and (not wid or raw.get("id") in (None, wid)):
                cards[wid or str(r["name"])] = raw
                break
    return cards


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with contextlib.suppress(OSError), open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip():
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        out.append(rec)
    return out


def _as_dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _is_active_row(r: dict[str, Any]) -> bool:
    nxt = _as_dict(r.get("next"))
    mr = _as_dict(r.get("mr"))
    if nxt.get("hidden") or nxt.get("owner") in INACTIVE_OWNERS or nxt.get("step") in INACTIVE_STEPS:
        return False
    if mr.get("state") in ("merged", "closed"):
        return False
    return not any(isinstance(r.get(f), str) and greenlight_mod.PARKED_RE.search(r[f]) for f in ("goal", "comment"))


def _land_queue_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Active, unparked workspaces sitting in the land phase / waiting to merge (shared with intake.land_queue)."""
    out = []
    for r in intake_mod.land_queue(rows):
        nxt, mr = _as_dict(r.get("next")), _as_dict(r.get("mr"))
        url = mr.get("web_url")
        out.append({
            "name": str(r["name"]),
            "repo": r.get("project") or None,
            "step": str(nxt.get("step") or "unknown"),
            "owner": str(nxt.get("owner") or "unknown"),
            "mr": mr.get("ref") or None,
            "mr_url": url if isinstance(url, str) and SAFE_URL_RE.match(url) else None,
        })
    return out


def _row_hashes(r: dict[str, Any], state: Path | None = None) -> tuple[str | None, str | None]:
    ws_h = _hash_for_state(r.get("name"), state) if r.get("name") else None
    path = r.get("path")
    wt_h = None
    if isinstance(path, str) and path:
        with contextlib.suppress(OSError, ValueError):
            wt_h = _hash_for_state(os.path.realpath(path), state)
    return ws_h, wt_h


def _is_stuck_decision(rec: dict[str, Any]) -> bool:
    kind = decisions_mod.slug(rec.get("kind") or "")
    return kind in STUCK_ASK_KINDS or rec.get("loop_breaker") is True or rec.get("outcome") == "restuck"


def _decision_ts(rec: dict[str, Any], now: float) -> float | None:
    """Latest decision timestamp <= now (falling back to creation ts when last_ts is after now)."""
    last_ts, ts = _num(rec.get("last_ts")), _num(rec.get("ts"))
    if last_ts is not None and last_ts <= now:
        return last_ts
    return ts if ts is not None and ts <= now else None


def _member_matches_ws(item: dict[str, Any], name: str, wid: str | None) -> bool:
    rwid = item.get("worktree_id")
    if wid and rwid:
        return bool(rwid == wid)
    return bool(name and item.get("workspace") == name)


def _decision_matches_ws(rec: dict[str, Any], name: str, wid: str | None) -> bool:
    members = rec.get("workspaces")
    if isinstance(members, list) and members:
        return any(isinstance(m, dict) and _member_matches_ws(m, name, wid) for m in members)
    return _member_matches_ws(rec, name, wid)


def _decision_asked_count(rec: dict[str, Any]) -> int:
    asked = _num(rec.get("asked"))
    return max(1, int(asked)) if asked is not None else 1


def _step_move_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        e for e in events
        if e.get("kind") == "step_move"
        and _num(e.get("ts")) is not None
        and e.get("to") not in (None, "", "error", e.get("step"))
    ]


def _matching_events(ev_list: list[dict[str, Any]], ws_h: str | None, wt_h: str | None) -> list[dict[str, Any]]:
    out = []
    for e in ev_list:
        ewt, ews = e.get("wt_h"), e.get("ws_h")
        if (wt_h and ewt and ewt == wt_h) or (ws_h and ews and ews == ws_h and (not wt_h or not ewt)):
            out.append(e)
    return out


def _real_card_dispatches(card: dict[str, Any], step: str, since: float | None = None) -> list[dict[str, Any]]:
    out = []
    for d in card.get("dispatches") or []:
        if not isinstance(d, dict) or d.get("quota") is True or d.get("pending") is True:
            continue
        ts = _num(d.get("ts"))
        if ts is None or (since is not None and ts < since):
            continue
        if step and d.get("step") not in (None, step):
            continue
        out.append(d)
    return out


def _last_step_change(
    card: dict[str, Any],
    step: str,
    step_moves: list[dict[str, Any]],
    ws_dispatches: list[dict[str, Any]],
    ws_decisions: list[dict[str, Any]],
    now: float,
) -> float | None:
    """When this workspace last changed lifecycle step (owner flips on the same step don't reset the clock)."""
    raw_tr = card.get("transitions")
    transitions = [tr for tr in raw_tr if isinstance(tr, dict)] if isinstance(raw_tr, list) else []
    card_since = _num(ws_state.step_since(transitions, step)) if transitions and step else None
    if card_since is None and transitions:
        card_since = _num(transitions[0].get("ts"))
    trail_move = max((ts for e in step_moves if (ts := _num(e.get("ts"))) is not None and ts <= now), default=None)
    candidates = [t for t in (card_since, trail_move) if t is not None and t <= now]
    if candidates:
        return max(candidates)
    fallback = [
        ts for d in _real_card_dispatches(card, step)
        if (ts := _num(d.get("ts"))) is not None and ts <= now
    ]
    fallback.extend(
        ts for d in ws_dispatches
        if (not step or d.get("step") in (None, "unknown", step)) and (ts := _num(d.get("ts"))) is not None and ts <= now
    )
    fallback.extend(
        ts for rec in ws_decisions
        if (not step or rec.get("step") in (None, step)) and (ts := _num(rec.get("ts"))) is not None and ts <= now
    )
    return min(fallback) if fallback else None


def _count_without_move(
    card: dict[str, Any],
    step: str,
    last_change: float | None,
    ws_dispatches: list[dict[str, Any]],
    ws_decisions: list[dict[str, Any]],
    after: float,
    now: float,
) -> tuple[int, int]:
    since = last_change if last_change is not None else after
    trail_d = sum(
        1 for d in ws_dispatches
        if (ts := _num(d.get("ts"))) is not None and since <= ts <= now and (not step or d.get("step") in (None, "unknown", step))
    )
    card_d = sum(1 for d in _real_card_dispatches(card, step, since=since) if (_num(d.get("ts")) or 0) <= now)
    dispatches_n = max(trail_d, card_d)
    stuck_n = 0
    for rec in ws_decisions:
        if not _is_stuck_decision(rec):
            continue
        ts = _decision_ts(rec, now)
        if ts is not None and ts >= since:
            stuck_n += _decision_asked_count(rec)
    return dispatches_n, stuck_n


def _last_moves_by_ws(all_moves: list[dict[str, Any]]) -> dict[str, tuple[float, str]]:
    last_move: dict[str, tuple[float, str]] = {}
    for m in all_moves:
        ws_h, ts = m.get("ws_h"), _num(m.get("ts"))
        if isinstance(ws_h, str) and ws_h and ts is not None and ts >= last_move.get(ws_h, (-1.0, ""))[0]:
            last_move[ws_h] = (ts, str(m.get("to") or ""))
    return last_move


def _index_decision_names(
    decisions_recs: list[dict[str, Any]],
    state: Path | None = None,
) -> tuple[dict[str, str], set[str]]:
    name_by_h: dict[str, str] = {}
    closed_ws: set[str] = set()
    for rec in decisions_recs:
        ws = rec.get("workspace")
        if not isinstance(ws, str) or not ws:
            continue
        if ws_h := _hash_for_state(ws, state):
            name_by_h[ws_h] = ws
        if rec.get("outcome") in ("merged", "removed"):
            closed_ws.add(ws)
    return name_by_h, closed_ws


def _unlisted_loopers(
    all_dispatches: list[dict[str, Any]],
    all_moves: list[dict[str, Any]],
    decisions_recs: list[dict[str, Any]],
    listed_names: set[str],
    after: float,
    now: float,
    state: Path | None = None,
) -> list[dict[str, Any]]:
    """Detect loopers from decisions.jsonl/events.jsonl that aren't in last.json (excluding merged/done/parked/removed)."""
    name_by_h, closed_ws = _index_decision_names(decisions_recs, state)
    last_move = _last_moves_by_ws(all_moves)
    skip = listed_names | closed_ws
    by_ws: dict[str, dict[str, Any]] = {}

    for rec in decisions_recs:
        ws = rec.get("workspace")
        if not isinstance(ws, str) or not ws or ws in skip or not _is_stuck_decision(rec):
            continue
        ws_h = _hash_for_state(ws, state)
        mv_ts, mv_to = last_move.get(ws_h, (-1.0, "")) if ws_h else (-1.0, "")
        ts = _decision_ts(rec, now)
        if mv_to in INACTIVE_STEPS or ts is None or ts < max(after, mv_ts):
            continue
        item = by_ws.setdefault(ws, {"name": ws, "step": rec.get("step") or "unknown", "dispatches": 0, "stuck_asks": 0,
                                     "last_ts": mv_ts if mv_ts >= 0 else None, "repo": rec.get("repo")})
        item["stuck_asks"] += _decision_asked_count(rec)
        item["step"] = rec.get("step") or item["step"]

    for d in all_dispatches:
        ws_h = d.get("ws_h")
        ws = name_by_h.get(ws_h) if isinstance(ws_h, str) else None
        if not ws or ws in skip:
            continue
        mv_ts, mv_to = last_move.get(str(ws_h), (-1.0, ""))
        ts = _num(d.get("ts"))
        if mv_to in INACTIVE_STEPS or ts is None or ts > now or ts < max(after, mv_ts):
            continue
        item = by_ws.setdefault(ws, {"name": ws, "step": d.get("step") or "unknown", "dispatches": 0, "stuck_asks": 0,
                                     "last_ts": mv_ts if mv_ts >= 0 else None, "repo": None})
        item["dispatches"] += 1

    return [
        {
            "name": it["name"], "worktree_id": None, "path": None, "repo": it["repo"],
            "step": it["step"], "owner": "unknown", "mr": None, "mr_url": None, "goal": "",
            "last_step_change_ts": int(it["last_ts"]) if it["last_ts"] is not None else None,
            "stale_days": round((now - it["last_ts"]) / 86400, 1) if it["last_ts"] is not None else None,
            "dispatches": it["dispatches"], "stuck_asks": it["stuck_asks"], "active": False,
        }
        for it in by_ws.values()
        if it["dispatches"] >= LOOPER_MIN_DISPATCHES or it["stuck_asks"] >= LOOPER_MIN_STUCK_ASKS
    ]


def _looper_stuck_stats(
    loopers: list[dict[str, Any]],
    decisions_recs: list[dict[str, Any]],
    after: float,
    now: float,
) -> dict[str, Any]:
    """Compute deduplicated in-window looper share of stuck asks (guaranteed 0 <= share <= 1)."""
    in_window = [
        (rec, _decision_asked_count(rec))
        for rec in decisions_recs
        if _is_stuck_decision(rec) and (dts := _decision_ts(rec, now)) is not None and after <= dts <= now
    ]
    total_stuck = sum(cnt for _, cnt in in_window)
    looper_keys = [(x["name"], x.get("worktree_id")) for x in loopers]
    looper_stuck = sum(
        cnt for rec, cnt in in_window
        if any(_decision_matches_ws(rec, name, wid) for name, wid in looper_keys)
    )
    return {
        "total_stuck_asks": total_stuck,
        "looper_stuck_asks": looper_stuck,
        "looper_stuck_share": round(looper_stuck / total_stuck, 3) if total_stuck else None,
    }


def detect_zombies_and_loopers(
    rows: list[dict[str, Any]],
    cards: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
    decisions_recs: list[dict[str, Any]],
    after: float,
    now: float,
    *,
    zombie_days: int = ZOMBIE_DAYS,
    state: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Detect zombies (no step change in >= zombie_days) and loopers (most dispatches/stuck asks without a step change)."""
    all_moves = _step_move_events(events)
    all_dispatches = bench.dispatches(events)
    bounded_decs = [r for r in decisions_recs if _decision_ts(r, now) is not None]
    zombie_cut = zombie_days * 86400
    zombies: list[dict[str, Any]] = []
    loopers: list[dict[str, Any]] = []
    listed_names = {str(r["name"]) for r in rows}

    for r in rows:
        if not _is_active_row(r):
            continue
        name, wid = str(r["name"]), str(r.get("id") or "")
        nxt, mr = _as_dict(r.get("next")), _as_dict(r.get("mr"))
        step, owner = str(nxt.get("step") or ""), str(nxt.get("owner") or "")
        card = (cards.get(wid) if wid else cards.get(name)) or {}
        ws_h, wt_h = _row_hashes(r, state)
        ws_moves = _matching_events(all_moves, ws_h, wt_h)
        ws_ds = _matching_events(all_dispatches, ws_h, wt_h)
        ws_decs = [d for d in bounded_decs if _decision_matches_ws(d, name, wid)]
        last_change = _last_step_change(card, step, ws_moves, ws_ds, ws_decs, now)
        dispatches_n, stuck_n = _count_without_move(card, step, last_change, ws_ds, ws_decs, after, now)
        stale_secs = (now - last_change) if last_change is not None else None
        stale_days = round(stale_secs / 86400, 1) if stale_secs is not None else None
        url = mr.get("web_url")
        entry = {
            "name": name,
            "worktree_id": wid or None,
            "path": r.get("path") or None,
            "repo": r.get("project") or None,
            "step": step or "unknown",
            "owner": owner or "unknown",
            "mr": mr.get("ref") or None,
            "mr_url": url if isinstance(url, str) and SAFE_URL_RE.match(url) else None,
            "goal": str(r.get("goal") or "")[:160],
            "last_step_change_ts": int(last_change) if last_change is not None else None,
            "stale_days": stale_days,
            "dispatches": dispatches_n,
            "stuck_asks": stuck_n,
            "active": True,
        }
        if stale_secs is not None and stale_secs >= zombie_cut:
            zombies.append(entry)
        if dispatches_n >= LOOPER_MIN_DISPATCHES or stuck_n >= LOOPER_MIN_STUCK_ASKS:
            loopers.append(entry)

    loopers.extend(_unlisted_loopers(all_dispatches, all_moves, bounded_decs, listed_names, after, now, state))
    zombies.sort(key=lambda x: (-(x["stale_days"] or 0.0), -x["stuck_asks"], -x["dispatches"], x["name"]))
    loopers.sort(key=lambda x: (-(x["stuck_asks"] * 2 + x["dispatches"]), -x["stuck_asks"], -x["dispatches"], x["name"]))
    stats = _looper_stuck_stats(loopers, bounded_decs, after, now)
    return zombies, loopers[:TOP_LOOPERS], stats


# ---- harness-by-step pass rate and rounds -----------------------------------------------------------------------------

def _new_step_bucket(step: str, h_name: str) -> dict[str, Any]:
    return {
        "step": step,
        "harness": h_name,
        "dispatches": 0,
        "workspaces": set(),
        "retries": 0,
        "episodes": 0,
        "episode_dispatches": 0,
        "verify": {"n": 0, "pass": 0, "score_n": 0, "score_sum": 0.0, "round_n": 0, "round_sum": 0.0},
        "audit": {"n": 0, "pass": 0},
        "advance": {"n": 0, "pass": 0},
    }


def _index_step_moves(events: list[dict[str, Any]]) -> dict[tuple[str, str], list[float]]:
    moves: dict[tuple[str, str], list[float]] = {}
    for e in events:
        if e.get("kind") != "step_move":
            continue
        ws_h, step, to, ts = e.get("ws_h"), e.get("step"), e.get("to"), _num(e.get("ts"))
        if isinstance(ws_h, str) and isinstance(step, str) and ts is not None and to not in (None, "", "error", step):
            moves.setdefault((ws_h, step), []).append(ts)
    for lst in moves.values():
        lst.sort()
    return moves


def _record_episodes(
    buckets: dict[tuple[str, str], dict[str, Any]],
    step: str,
    episodes: list[list[dict[str, Any]]],
) -> None:
    for ep in episodes:
        by_h: dict[str, int] = {}
        for d in ep:
            h_name = _canonical_harness(d.get("harness"))
            by_h[h_name] = by_h.get(h_name, 0) + 1
        for h_name, cnt in by_h.items():
            b = buckets.setdefault((step, h_name), _new_step_bucket(step, h_name))
            b["episodes"] += 1
            b["episode_dispatches"] += cnt


def _accumulate_step_dispatches(
    buckets: dict[tuple[str, str], dict[str, Any]],
    ds: list[dict[str, Any]],
    moves: dict[tuple[str, str], list[float]],
) -> None:
    by_ws_step: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in ds:
        ws_h = d.get("ws_h")
        if not ws_h:
            h_name = _canonical_harness(d.get("harness"))
            b = buckets.setdefault((d["step"], h_name), _new_step_bucket(d["step"], h_name))
            b["dispatches"] += 1
            continue
        by_ws_step.setdefault((str(ws_h), d["step"]), []).append(d)

    for (ws_h, step), grp in by_ws_step.items():
        grp.sort(key=lambda x: x["ts"])
        mv_ts = moves.get((ws_h, step), [])
        episodes: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        for i, d in enumerate(grp):
            cur.append(d)
            next_ts = grp[i + 1]["ts"] if i + 1 < len(grp) else float("inf")
            pos = bisect.bisect_right(mv_ts, d["ts"])
            moved = pos < len(mv_ts) and mv_ts[pos] <= next_ts
            h_name = _canonical_harness(d.get("harness"))
            b = buckets.setdefault((step, h_name), _new_step_bucket(step, h_name))
            b["dispatches"] += 1
            b["workspaces"].add(ws_h)
            b["retries"] += int(len(cur) > 1)
            b["advance"]["n"] += 1
            b["advance"]["pass"] += int(moved)
            if moved:
                episodes.append(cur)
                cur = []
        if cur:
            episodes.append(cur)
        _record_episodes(buckets, step, episodes)


def _verify_harness_and_step(e: dict[str, Any], idx: bench.Index) -> tuple[str, str]:
    d = idx.latest("mrid_h", e.get("mr_h"), e["ts"])
    direct = e.get("harness")
    h_name = (
        harness_mod.canonical(direct)
        if isinstance(direct, str) and harness_mod.canonical(direct) in harness_mod.H
        else harness_mod.canonical((d or {}).get("harness") or "unknown")
    )
    if h_name not in harness_mod.H:
        h_name = "unknown"
    step = (d or {}).get("step")
    if not step or step == "unknown":
        step = "verified"
    return h_name, step


def _accumulate_audits_and_verifies(
    buckets: dict[tuple[str, str], dict[str, Any]],
    events: list[dict[str, Any]],
    idx: bench.Index,
) -> None:
    for e in events:
        kind = e.get("kind")
        if kind == "audit" and e.get("op") in bench.GATE_OPS and e.get("verdict") in ("pass", "blocked"):
            raw_h, _model, step, _repo, _sub = bench._audit_who(e, idx)
            h_name = _canonical_harness(raw_h)
            b = buckets.setdefault((step, h_name), _new_step_bucket(step, h_name))
            b["audit"]["n"] += 1
            b["audit"]["pass"] += int(e["verdict"] == "pass")
        elif kind == "verify" and e.get("verdict") in ("pass", "fail", "uncertain"):
            h_name, step = _verify_harness_and_step(e, idx)
            b = buckets.setdefault((step, h_name), _new_step_bucket(step, h_name))
            b["verify"]["n"] += 1
            b["verify"]["pass"] += int(e["verdict"] == "pass")
            if (sc := _num(e.get("score"))) is not None:
                b["verify"]["score_n"] += 1
                b["verify"]["score_sum"] += sc
            if (rd := _num(e.get("round"))) is not None and rd >= 0:
                b["verify"]["round_n"] += 1
                b["verify"]["round_sum"] += 1.0 if rd == 0 else rd


def _choose_primary_metric(b: dict[str, Any]) -> tuple[str | None, int, float | None]:
    v, a, adv = b["verify"], b["audit"], b["advance"]
    if b["step"] in VERIFY_STEPS and v["n"] > 0:
        return "verify", v["n"], round(v["pass"] / v["n"], 3)
    if adv["n"] > 0:
        return "step_advance", adv["n"], round(adv["pass"] / adv["n"], 3)
    if v["n"] > 0:
        return "verify", v["n"], round(v["pass"] / v["n"], 3)
    if a["n"] > 0:
        return "audit", a["n"], round(a["pass"] / a["n"], 3)
    return None, 0, None


def harness_by_step(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per (step, harness): pass rate (with n), average rounds (with rounds_n), dispatches, retries, verify & audit."""
    ds = bench.dispatches(events)
    idx = bench.Index(ds)
    moves = _index_step_moves(events)
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    _accumulate_step_dispatches(buckets, ds, moves)
    _accumulate_audits_and_verifies(buckets, events, idx)

    out: list[dict[str, Any]] = []
    for b in buckets.values():
        metric, n, pass_rate = _choose_primary_metric(b)
        v, a, adv = b["verify"], b["audit"], b["advance"]
        if b["episodes"] > 0:
            rounds_n, rounds_avg = b["episodes"], round(b["episode_dispatches"] / b["episodes"], 2)
        elif v["round_n"] > 0:
            rounds_n, rounds_avg = v["round_n"], round(v["round_sum"] / v["round_n"], 2)
        else:
            rounds_n, rounds_avg = 0, None
        out.append({
            "step": b["step"],
            "harness": b["harness"],
            "metric": metric,
            "n": n,
            "pass_rate": pass_rate,
            "rounds": rounds_avg,
            "rounds_n": rounds_n,
            "dispatches": b["dispatches"],
            "workspaces": len(b["workspaces"]),
            "retries": b["retries"],
            "verify": {
                "n": v["n"],
                "pass_rate": round(v["pass"] / v["n"], 3) if v["n"] else None,
                "score_n": v["score_n"],
                "avg_score": round(v["score_sum"] / v["score_n"], 2) if v["score_n"] else None,
            },
            "audit": {"n": a["n"], "pass_rate": round(a["pass"] / a["n"], 3) if a["n"] else None},
            "advance": {"n": adv["n"], "pass_rate": round(adv["pass"] / adv["n"], 3) if adv["n"] else None},
        })
    out.sort(key=lambda r: (r["step"], -(r["n"] or 0), -(r["dispatches"] or 0), r["harness"]))
    return out


# ---- throughput -------------------------------------------------------------------------------------------------------

def _ws_merge_key(ws_name: Any, state: Path | None, fallback: str | None = None) -> str | None:
    if isinstance(ws_name, str) and ws_name:
        ws_h = _hash_for_state(ws_name, state)
        return f"ws:{ws_h}" if ws_h else f"name:{ws_name}"
    return fallback


def compute_throughput(
    events: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    log_entries: list[dict[str, Any]],
    after: float,
    now: float,
    *,
    state: Path | None = None,
) -> dict[str, Any]:
    """Merges per day and dispatches per merge over [after, now], deduping merges across trails."""
    ds = bench.dispatches(events)
    merge_keys: set[str] = set()
    anon = 0
    for e in events:
        ts = _num(e.get("ts"))
        if e.get("kind") == "step_move" and e.get("to") == "done" and e.get("step") != "done" and ts is not None and after <= ts <= now:
            ws_h = e.get("ws_h")
            if isinstance(ws_h, str) and ws_h:
                merge_keys.add(f"ws:{ws_h}")
            else:
                anon += 1
                merge_keys.add(f"ev:{anon}")
    for r in rows:
        mr = _as_dict(r.get("mr"))
        if mr.get("state") == "merged" and (mt := _parse_iso_ts(mr.get("merged_at"))) is not None and after <= mt <= now:
            if key := _ws_merge_key(r.get("name"), state, f"mr:{r.get('project')}:{mr.get('iid')}"):
                merge_keys.add(key)
    for entry in log_entries:
        ts = _num(entry.get("ts"))
        did = str(entry.get("did") or "")
        if ts is not None and after <= ts <= now and entry.get("ok") is not False and decisions_mod._MERGE_CMD_RE.match(did):
            if key := _ws_merge_key(entry.get("ws"), state):
                merge_keys.add(key)
    days = max(0.0, (now - after) / 86400.0)
    merges, dispatches_n = len(merge_keys), len(ds)
    return {
        "days": round(days, 2),
        "merges": merges,
        "dispatches": dispatches_n,
        "merges_per_day": round(merges / days, 2) if days > 0 else None,
        "dispatches_per_merge": round(dispatches_n / merges, 2) if merges > 0 else None,
    }


# ---- proposals (strictly at most 3, each one tap) ---------------------------------------------------------------------

def _proposal_tag(parts: Any) -> str:
    raw = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:6]


def _parse_route_specs(items: list[Any]) -> list[tuple[str, str]]:
    parsed: list[tuple[str, str]] = []
    seen_specs: set[tuple[str, str | None]] = set()
    for item in items:
        if (spec := guardrails_mod.parse(item)) and spec not in seen_specs:
            seen_specs.add(spec)
            parsed.append((spec[0], str(item).strip()))
    return parsed


def _current_step_route(step: str, config: dict[str, Any]) -> tuple[list[tuple[str, str]], str]:
    """([(canonical_harness, raw_spec)], source) preserving multi-model specs validated by guardrails.parse."""
    steps = _as_dict(_as_dict(config.get("routing")).get("steps"))
    raw_step = steps.get(step)
    if isinstance(raw_step, str):
        raw_step = [raw_step]
    if isinstance(raw_step, list) and (parsed := _parse_route_specs(raw_step)):
        return parsed, "routing.steps"
    raw_agents = config.get("agents")
    agents = raw_agents if isinstance(raw_agents, list) else list(greenlight_mod.DEFAULT_AGENTS)
    return _parse_route_specs(agents), "agents"


def _metric_slice(row: dict[str, Any], metric: str) -> tuple[int, float | None]:
    if metric == "verify":
        return row["verify"]["n"], row["verify"]["pass_rate"]
    if metric == "step_advance":
        return row["advance"]["n"], row["advance"]["pass_rate"]
    if metric == "audit":
        return row["audit"]["n"], row["audit"]["pass_rate"]
    return 0, None


def _qualified_for_step(step: str, rows: list[dict[str, Any]], min_n: int) -> tuple[str, list[tuple[dict[str, Any], int, float]]]:
    metrics = ("verify",) if step in VERIFY_STEPS else ("step_advance", "audit")
    for m in metrics:
        qualified = [
            (row, pair[0], pair[1])
            for row in rows
            if (pair := _metric_slice(row, m))[0] >= min_n and pair[1] is not None
        ]
        if len(qualified) >= 2:
            return m, qualified
    return metrics[0], []


def _routing_proposal_for_step(
    step: str,
    rows: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    min_n: int,
    min_delta: float,
) -> dict[str, Any] | None:
    cur_pairs, _src = _current_step_route(step, config)
    cur_primary = cur_pairs[0][0] if cur_pairs else None
    metric, qualified = _qualified_for_step(step, rows, min_n)
    if len(qualified) < 2:
        return None
    qualified.sort(key=lambda t: (-t[2], t[0]["rounds"] if t[0]["rounds"] is not None else 999.0, -t[1], t[0]["harness"]))
    best_row, best_n, best_rate = qualified[0]
    if best_row["harness"] == cur_primary:
        return None
    if cur_primary:
        base_tuple = next((t for t in qualified if t[0]["harness"] == cur_primary), None)
        if base_tuple is None:
            return None  # incumbent itself must have n >= min_n before demoting it
    else:
        others = [t for t in qualified if t[0]["harness"] != best_row["harness"]]
        if not others:
            return None
        base_tuple = max(others, key=lambda t: (t[1], -t[2]))
    base_row, base_n, base_rate = base_tuple
    delta = round(best_rate - base_rate, 3)
    if delta < min_delta:
        return None
    best_specs = [spec for h, spec in cur_pairs if h == best_row["harness"]] or [best_row["harness"]]
    new_route = [*best_specs, *[spec for h, spec in cur_pairs if h != best_row["harness"]]]
    pct_best, pct_base = round(best_rate * 100), round(base_rate * 100)
    tag = _proposal_tag([step, new_route])
    return {
        "id": f"route-{step}-{best_row['harness']}-{tag}",
        "kind": "routing",
        "step": step,
        "metric": metric,
        "from_harness": base_row["harness"],
        "to_harness": best_row["harness"],
        "route": new_route,
        "best": {"harness": best_row["harness"], "n": best_n, "pass_rate": best_rate, "rounds": best_row["rounds"]},
        "incumbent": {"harness": base_row["harness"], "n": base_n, "pass_rate": base_rate, "rounds": base_row["rounds"]},
        "delta": delta,
        "impact": round(delta * min(best_n, base_n), 3),
        "label": f"Route {step} -> {best_row['harness']}",
        "title": f"Route {step} to {best_row['harness']} first",
        "rationale": (
            f"{best_row['harness']} passes {pct_best}% (n={best_n}) vs {base_row['harness']} "
            f"{pct_base}% (n={base_n}) on {step} ({metric.replace('_', ' ')})."
        ),
        "does": f"Sets config.json routing.steps.{step} = {new_route} (undoable).",
    }


def _routing_candidates(
    step_rows: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    min_n: int = ROUTING_MIN_N,
    min_delta: float = ROUTING_MIN_DELTA,
) -> list[dict[str, Any]]:
    by_step: dict[str, list[dict[str, Any]]] = {}
    for row in step_rows:
        h_name = harness_mod.canonical(row["harness"])
        if h_name not in harness_mod.H or row["step"] in NON_ROUTABLE_STEPS:
            continue
        by_step.setdefault(row["step"], []).append({**row, "harness": h_name})
    proposals = [
        prop for step, rows in sorted(by_step.items())
        if (prop := _routing_proposal_for_step(step, rows, config, min_n=min_n, min_delta=min_delta)) is not None
    ]
    proposals.sort(key=lambda p: (-p["impact"], -p["delta"], -(p["best"]["n"] + p["incumbent"]["n"]), p["step"]))
    return proposals


def _git_head(path: Any) -> str | None:
    if not isinstance(path, str) or not path or not os.path.isdir(path):
        return None
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "HEAD"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _zombie_proposal(zombies: list[dict[str, Any]], zombie_days: int) -> dict[str, Any] | None:
    if not zombies:
        return None
    names = [z["name"] for z in zombies]
    shown = ", ".join(names[:5]) + (f" (+{len(names) - 5} more)" if len(names) > 5 else "")
    plural = "zombie" if len(zombies) == 1 else "zombies"
    targets = [
        {
            "name": z["name"], "worktree_id": z.get("worktree_id"), "path": z.get("path"),
            "step": z.get("step"), "head": _git_head(z.get("path")), "stale_days": z["stale_days"],
        }
        for z in zombies
    ]
    tag = _proposal_tag([(t["name"], t["worktree_id"]) for t in targets])
    return {
        "id": f"zombies-park-{tag}",
        "kind": "zombies",
        "mode": "park",
        "actions": ["park", "kill"],
        "targets": targets,
        "label": f"Park {len(zombies)} {plural}",
        "title": f"Park {len(zombies)} {plural}: {shown}",
        "rationale": f"{len(zombies)} workspace(s) have had no step change in {zombie_days}+ days (oldest: {zombies[0]['stale_days']}d).",
        "does": f"Parks {shown} (default; explicit --mode kill removes clean worktrees). Undoable.",
    }


def _finish_first_proposal(
    land_queue: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    threshold: int = FINISH_FIRST_THRESHOLD,
) -> dict[str, Any] | None:
    intake_cfg = _as_dict(config.get("intake"))
    if intake_cfg.get("enabled") is not True or intake_cfg.get("finish_first") is True:
        return None
    if len(land_queue) < threshold:
        return None
    names = [r["name"] for r in land_queue[:4]]
    tag = _proposal_tag([r["name"] for r in land_queue])
    return {
        "id": f"finish-first-intake-{tag}",
        "kind": "finish_first",
        "land_queue": names,
        "land_queue_count": len(land_queue),
        "label": "Hold intake (finish-first)",
        "title": f"Finish-first: hold new intake until {len(land_queue)} landing PRs drain",
        "rationale": f"{len(land_queue)} PRs are in the land queue ({', '.join(names)}); hold new intake until they merge.",
        "does": "Sets config.json intake.finish_first = true so intake.py holds new issues until the land queue drains (undoable).",
    }


def build_proposals(
    zombies: list[dict[str, Any]],
    step_rows: list[dict[str, Any]],
    land_queue: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    zombie_days: int = ZOMBIE_DAYS,
    min_n: int = ROUTING_MIN_N,
    min_delta: float = ROUTING_MIN_DELTA,
    finish_first_threshold: int = FINISH_FIRST_THRESHOLD,
) -> list[dict[str, Any]]:
    """Build at most MAX_PROPOSALS (3) one-tap proposals."""
    routing_list = _routing_candidates(step_rows, config, min_n=min_n, min_delta=min_delta)
    z_prop = _zombie_proposal(zombies, zombie_days)
    ff_prop = _finish_first_proposal(land_queue, config, threshold=finish_first_threshold)
    picked: list[dict[str, Any]] = []
    if routing_list:
        picked.append(routing_list[0])
    if z_prop:
        picked.append(z_prop)
    if ff_prop:
        picked.append(ff_prop)
    for extra in routing_list[1:]:
        if len(picked) >= MAX_PROPOSALS:
            break
        picked.append(extra)
    return picked[:MAX_PROPOSALS]


# ---- compute ----------------------------------------------------------------------------------------------------------

def compute(
    after: float,
    *,
    now: float | None = None,
    zombie_days: int = ZOMBIE_DAYS,
    min_n: int = ROUTING_MIN_N,
    min_delta: float = ROUTING_MIN_DELTA,
    state: Path | None = None,
) -> dict[str, Any]:
    """Compute the weekly fleet review payload over [after, now]."""
    t = time.time() if now is None else float(now)
    events = _read_diag_events(after, t, state)
    rows = _read_last_rows(state)
    cards = _read_cards(rows, state)
    decisions_recs = _read_jsonl(_base(state) / "decisions.jsonl")
    log_entries = _read_jsonl(_base(state) / "log.jsonl")
    config = _read_config(state)

    zombies, loopers, looper_stats = detect_zombies_and_loopers(
        rows, cards, events, decisions_recs, after, t, zombie_days=zombie_days, state=state,
    )
    step_rows = harness_by_step(events)
    tp = compute_throughput(events, rows, log_entries, after, t, state=state)
    lq = _land_queue_rows(rows)
    proposals = build_proposals(
        zombies, step_rows, lq, config, zombie_days=zombie_days, min_n=min_n, min_delta=min_delta,
    )

    dt_now = datetime.datetime.fromtimestamp(t, tz=datetime.UTC)
    iso_y, iso_w, _ = dt_now.isocalendar()
    date_s = dt_now.strftime("%Y-%m-%d")
    return {
        "generated_at": int(t),
        "date": date_s,
        "week_key": f"{iso_y}-W{iso_w:02d}",
        "since": int(after),
        "until": int(t),
        "days": round(max(0.0, (t - after) / 86400.0), 1),
        "throughput": tp,
        "zombies": zombies,
        "loopers": loopers,
        "looper_stats": looper_stats,
        "by_step": step_rows,
        "land_queue": lq,
        "proposals": proposals,
        "rules": {"zombie_days": zombie_days, "routing_min_n": min_n, "max_proposals": MAX_PROPOSALS},
    }


# ---- private HTML report in brand/DESIGN.md tokens --------------------------------------------------------------------

def _tokens_css() -> str:
    try:
        return tokens_mod.css_block(tokens_mod.load(), "weekly-review")
    except Exception:  # noqa: BLE001 - fallback to generated block from app/dashboard.html when DESIGN.md is absent
        dash_html = Path(__file__).resolve().parent.parent / "app" / "dashboard.html"
        with contextlib.suppress(OSError):
            if m := _DS_TOKENS_RE.search(dash_html.read_text(encoding="utf-8", errors="replace")):
                return m.group(0)
        return '<style id="ds-tokens">:root{color-scheme:light dark}</style><!-- /ds-tokens -->'


def _e(v: Any) -> str:
    return html_mod.escape(str(v if v is not None else ""), quote=True)


def _fmt_pct(rate: float | None, n: int) -> str:
    if rate is None or n <= 0:
        return "—"
    return f'{round(rate * 100)}% <span class="dim">(n={n})</span>'


def _fmt_rounds(avg: float | None, n: int) -> str:
    if avg is None or n <= 0:
        return "—"
    return f'{avg:.1f} <span class="dim">(n={n})</span>'


def _ws_cell(item: dict[str, Any]) -> str:
    name_html = f"<strong>{_e(item['name'])}</strong>"
    mr_url, mr = item.get("mr_url"), item.get("mr")
    if mr_url and SAFE_URL_RE.match(mr_url) and mr:
        mr_link = f'<a href="{_e(mr_url)}">{_e(mr)}</a>'
        sub_html = f"{_e(item.get('repo') or '')} · {mr_link}" if item.get("repo") else mr_link
    else:
        sub_html = _e(" · ".join(p for p in (item.get("repo"), mr) if p))
    return f'{name_html}<div class="sub">{sub_html}</div>' if sub_html else name_html


def _render_proposals_html(proposals: list[dict[str, Any]]) -> str:
    if not proposals:
        return '<p class="empty">No fleet changes proposed this week — all thresholds are within bounds.</p>'
    cards = []
    badge_cls = {"routing": "working", "zombies": "needs", "finish_first": "needs"}
    badge_txt = {"routing": "Routing", "zombies": "Zombies", "finish_first": "Finish-first"}
    for i, p in enumerate(proposals, 1):
        cls = badge_cls.get(p["kind"], "done")
        tag = badge_txt.get(p["kind"], p["kind"])
        cmd = f"bench.py review apply {p['id']}"
        extra = f" · alt: <code>{_e(cmd)} --mode kill</code>" if p["kind"] == "zombies" else ""
        cards.append(
            f'<article class="prop">'
            f'<div class="prop-hd"><span class="idx">{i}</span><span class="pill p-{cls}">{_e(tag)}</span>'
            f'<h3>{_e(p["title"])}</h3></div>'
            f'<p class="copy">{_e(p["rationale"])}</p>'
            f'<div class="prop-act">One tap on Desk: <strong>{_e(p["label"])}</strong> · CLI: <code>{_e(cmd)}</code>{extra}</div>'
            "</article>"
        )
    return f'<div class="props">{"".join(cards)}</div>'


def _render_zombies_html(zombies: list[dict[str, Any]], days: int) -> str:
    if not zombies:
        return f'<p class="empty">No zombies — every active workspace moved step within {days} days.</p>'
    trs = "".join(
        f"<tr><td>{_ws_cell(z)}</td><td><code>{_e(z['step'])}</code></td>"
        f'<td class="num">{z["stale_days"]:.1f}d</td><td class="num">{z["dispatches"]}</td>'
        f'<td class="num">{z["stuck_asks"]}</td><td class="goal">{_e(z.get("goal") or "—")}</td></tr>'
        for z in zombies
    )
    return (
        '<table><thead><tr><th>Workspace</th><th>Step</th><th class="num">Stale</th>'
        '<th class="num">Dispatches</th><th class="num">Stuck asks</th><th>Goal</th></tr></thead>'
        f"<tbody>{trs}</tbody></table>"
    )


def _render_loopers_html(loopers: list[dict[str, Any]]) -> str:
    if not loopers:
        return '<p class="empty">No looping workspaces detected in this window.</p>'
    rows_html = []
    for x in loopers:
        stale = "—" if x["stale_days"] is None else f"{x['stale_days']:.1f}d"
        rows_html.append(
            f"<tr><td>{_ws_cell(x)}</td><td><code>{_e(x['step'])}</code></td>"
            f'<td class="num">{x["dispatches"]}</td><td class="num">{x["stuck_asks"]}</td>'
            f'<td class="num">{stale}</td></tr>'
        )
    return (
        '<table><thead><tr><th>Workspace</th><th>Step</th><th class="num">Dispatches</th>'
        '<th class="num">Stuck asks</th><th class="num">In step</th></tr></thead>'
        f"<tbody>{''.join(rows_html)}</tbody></table>"
    )


def _render_harness_table_html(step_rows: list[dict[str, Any]], min_n: int) -> str:
    if not step_rows:
        return '<p class="empty">No harness-by-step events recorded in this window.</p>'
    trs = []
    for r in step_rows:
        low_cls = ' class="low-n"' if (r["n"] or 0) < min_n else ""
        metric_lbl = (r.get("metric") or "—").replace("_", " ")
        trs.append(
            f"<tr{low_cls}><td><code>{_e(r['step'])}</code></td><td>{_e(r['harness'])}</td>"
            f'<td class="num">{_fmt_pct(r["pass_rate"], r["n"])}</td>'
            f'<td class="num">{_fmt_rounds(r["rounds"], r["rounds_n"])}</td>'
            f'<td class="num">{r["dispatches"]}</td><td class="num">{r["retries"]}</td>'
            f'<td class="dim">{_e(metric_lbl)}</td></tr>'
        )
    return (
        '<table><thead><tr><th>Step</th><th>Harness</th><th class="num">Pass rate</th>'
        '<th class="num">Avg rounds</th><th class="num">Dispatches</th><th class="num">Retries</th>'
        "<th>Metric</th></tr></thead>"
        f"<tbody>{''.join(trs)}</tbody></table>"
        f'<p class="note">Routing proposals require n ≥ {min_n} on both sides; dimmed rows have smaller samples.</p>'
    )


def render_html(review: dict[str, Any]) -> str:
    """Render the private standalone weekly review HTML page using brand/DESIGN.md tokens."""
    tp = review["throughput"]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(review["generated_at"]))
    mpd = "—" if tp["merges_per_day"] is None else f"{tp['merges_per_day']:.2f}"
    dpm = "—" if tp["dispatches_per_merge"] is None else f"{tp['dispatches_per_merge']:.1f}"
    share = review["looper_stats"].get("looper_stuck_share")
    share_s = f"{round(share * 100)}% of stuck asks" if share is not None else f"{review['looper_stats']['total_stuck_asks']} stuck asks"
    lq = review["land_queue"]
    lq_html = ", ".join(f"<code>{_e(x['name'])}</code> ({_e(x['step'])})" for x in lq) if lq else "Empty"
    css = (
        "*{box-sizing:border-box}"
        "body{margin:0;padding:var(--ds-space-24) var(--ds-space-16);background:var(--ds-bg-canvas);"
        "color:var(--ds-fg-default);font:var(--ds-type-body);font-variant-numeric:tabular-nums}"
        "main{max-width:1040px;margin:0 auto;display:grid;gap:var(--ds-space-16)}"
        "header{display:grid;gap:var(--ds-space-4)}"
        "h1{margin:0;font:var(--ds-type-title-lg);letter-spacing:var(--ds-type-title-lg-track,0)}"
        "h2{margin:0 0 var(--ds-space-12);font:var(--ds-type-title-sm);letter-spacing:var(--ds-type-title-sm-track,0)}"
        "h3{margin:0;font:var(--ds-type-strong)}"
        ".meta,.sub,.note,.empty,.dim{color:var(--ds-fg-muted);font:var(--ds-type-caption)}"
        ".copy{margin:var(--ds-space-4) 0;font:var(--ds-type-body-copy);max-width:68ch}"
        ".kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:var(--ds-space-12)}"
        ".kpi,.card{background:var(--ds-bg-surface);border:1px solid var(--ds-border-subtle);border-radius:var(--ds-radius-md);padding:var(--ds-space-16)}"
        ".kpi{display:grid;gap:var(--ds-space-4)}"
        ".kpi .lbl{font:var(--ds-type-label);color:var(--ds-fg-muted)}"
        ".kpi .val{font:var(--ds-type-display);letter-spacing:var(--ds-type-display-track,0)}"
        ".props{display:grid;gap:var(--ds-space-12)}"
        ".prop{background:var(--ds-bg-sunken);border:1px solid var(--ds-border-subtle);border-radius:var(--ds-radius-sm);padding:var(--ds-space-12);display:grid;gap:var(--ds-space-4)}"
        ".prop-hd{display:flex;align-items:center;gap:var(--ds-space-8);flex-wrap:wrap}"
        ".idx{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:var(--ds-radius-full);"
        "background:var(--ds-accent-solid);color:var(--ds-accent-on-solid);font:var(--ds-type-label-sm)}"
        ".pill{padding:2px var(--ds-space-8);border-radius:var(--ds-radius-full);font:var(--ds-type-label-sm);border:1px solid transparent}"
        ".p-needs{background:var(--ds-status-needs-bg);border-color:var(--ds-status-needs-border);color:var(--ds-status-needs-fg)}"
        ".p-working{background:var(--ds-status-working-bg);border-color:var(--ds-status-working-border);color:var(--ds-status-working-fg)}"
        ".p-done{background:var(--ds-status-done-bg);border-color:var(--ds-status-done-border);color:var(--ds-status-done-fg)}"
        ".prop-act{font:var(--ds-type-caption);color:var(--ds-fg-muted)}"
        "table{width:100%;border-collapse:collapse;font:var(--ds-type-body)}"
        "th,td{padding:var(--ds-space-8);text-align:left;border-top:1px solid var(--ds-border-subtle);vertical-align:top}"
        "thead th{border-top:0;font:var(--ds-type-label-sm);color:var(--ds-fg-muted)}"
        ".num{text-align:right;white-space:nowrap}"
        "tr.low-n td{opacity:0.72}"
        "code{font:var(--ds-type-code);background:var(--ds-bg-sunken);padding:1px var(--ds-space-4);border-radius:var(--ds-radius-xs)}"
        "a{color:var(--ds-accent-fg);text-decoration:none}a:hover{text-decoration:underline}"
        ".goal{max-width:34ch;overflow-wrap:anywhere}"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
        f"<title>Greenlight Weekly Fleet Review · {_e(review['date'])}</title>"
        f"{_tokens_css()}<style>{css}</style></head><body><main>"
        f"<header><h1>Weekly Fleet Review · {_e(review['date'])}</h1>"
        f'<div class="meta">Private report (~/.greenlight/reports/) · Generated {_e(when)} · '
        f"{review['days']}d window</div></header>"
        '<section class="kpis" aria-label="Summary">'
        f'<div class="kpi"><span class="lbl">Merges / day</span><span class="val">{mpd}</span>'
        f'<span class="sub">{tp["merges"]} merged in {tp["days"]}d</span></div>'
        f'<div class="kpi"><span class="lbl">Dispatches / merge</span><span class="val">{dpm}</span>'
        f'<span class="sub">{tp["dispatches"]} total dispatches</span></div>'
        f'<div class="kpi"><span class="lbl">Zombies ({review["rules"]["zombie_days"]}d+ stale)</span>'
        f'<span class="val">{len(review["zombies"])}</span>'
        f'<span class="sub">No step change in {review["rules"]["zombie_days"]}+ days</span></div>'
        f'<div class="kpi"><span class="lbl">Loopers</span><span class="val">{len(review["loopers"])}</span>'
        f'<span class="sub">{_e(share_s)}</span></div>'
        "</section>"
        f'<section class="card"><h2>Proposals ({len(review["proposals"])} of {MAX_PROPOSALS} max)</h2>'
        f"{_render_proposals_html(review['proposals'])}</section>"
        f'<section class="card"><h2>Zombies ({len(review["zombies"])})</h2>'
        f"{_render_zombies_html(review['zombies'], review['rules']['zombie_days'])}</section>"
        f'<section class="card"><h2>Loopers ({len(review["loopers"])})</h2>'
        f"{_render_loopers_html(review['loopers'])}</section>"
        f'<section class="card"><h2>Harness by Step</h2>'
        f"{_render_harness_table_html(review['by_step'], review['rules']['routing_min_n'])}</section>"
        f'<section class="card"><h2>Land Queue ({len(lq)})</h2>'
        f'<p class="copy">{lq_html}</p></section>'
        "</main></body></html>\n"
    )


def write_report(review: dict[str, Any], *, out_path: str | Path | None = None, state: Path | None = None) -> Path:
    rdir = _ensure_private_dir(reports_dir(state))
    dest = Path(out_path) if out_path else rdir / f"weekly-{review['date']}.html"
    if out_path is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
    page = render_html(review)
    state_io.atomic_write_text(dest, page, mode=0o600)
    if out_path is None:
        state_io.atomic_write_text(rdir / "latest.html", page, mode=0o600)
    state_io.write_json_atomic(rdir / "latest.json", review, indent=1, mode=0o600, trailing_newline=True)
    with state_io.file_lock(rdir / "proposals.lock", mode=0o600):
        raw_idx = state_io.read_json(rdir / "proposals.json", {})
        idx = dict(raw_idx) if isinstance(raw_idx, dict) else {}
        for prop in review.get("proposals") or ():
            if isinstance(prop, dict) and prop.get("id"):
                pid = str(prop["id"])
                idx.pop(pid, None)
                idx[pid] = prop
        if len(idx) > 100:
            idx = dict(list(idx.items())[-100:])
        state_io.write_json_atomic(rdir / "proposals.json", idx, indent=1, mode=0o600, trailing_newline=True)
    return dest


# ---- Desk item --------------------------------------------------------------------------------------------------------

def post_desk_item(review: dict[str, Any], html_path: Path) -> dict[str, Any] | None:
    """Emit one Desk item (kind='fleet-review', delivery='desk') with one-tap proposal buttons."""
    tp = review["throughput"]
    mpd = "0" if not tp["merges_per_day"] else f"{tp['merges_per_day']:.2f}"
    dpm = f"{tp['dispatches_per_merge']:.1f} dispatches/merge" if tp["dispatches_per_merge"] is not None else f"{tp['dispatches']} dispatches, 0 merges"
    lines = [
        f"Weekly fleet review ({review['date']}): {mpd} merges/day ({dpm}), "
        + ", ".join(f"{len(review[k])} {k[:-1] if len(review[k]) == 1 else k}" for k in ("zombies", "loopers")) + ".",
    ]
    proposals = review["proposals"]
    review_proposals: list[dict[str, Any]] = []
    if proposals:
        lines.append("")
        for i, p in enumerate(proposals, 1):
            lines.append(f"{i}. {p['title']} — {p['rationale']}")
            review_proposals.append({"proposal_id": p["id"], "label": p["label"], "action": "apply", "proposal": p})
    else:
        lines.append("No fleet changes proposed this week.")
    review_proposals.append({"label": "Dismiss", "action": "dismiss"})
    lines.append(f"\nReport: {html_path.resolve().as_uri()}")
    lines.append("Options: " + " | ".join(p["label"] for p in review_proposals))
    text = "\n".join(lines)
    key = f"@fleet-review:{review['date']}"
    with contextlib.redirect_stdout(sys.stderr):
        return greenlight_mod.ping(
            text, key=key, ws=(), kind="fleet-review", verbatim=True, extra={"review_proposals": review_proposals},
        )


# ---- apply & undo -----------------------------------------------------------------------------------------------------

def _actions_file(state: Path | None = None) -> Path:
    return reports_dir(state) / "actions.jsonl"


def _load_actions(state: Path | None = None) -> list[dict[str, Any]]:
    return _read_jsonl(_actions_file(state))


def _save_actions(items: list[dict[str, Any]], state: Path | None = None) -> None:
    rdir = _ensure_private_dir(reports_dir(state))
    body = "".join(json.dumps(x) + "\n" for x in items)
    state_io.atomic_write_text(rdir / "actions.jsonl", body, mode=0o600)


def _record_action(action: dict[str, Any], state: Path | None = None) -> None:
    rdir = _ensure_private_dir(reports_dir(state))
    with state_io.file_lock(rdir / "actions.lock", mode=0o600):
        items = _load_actions(state)
        items.append(action)
        _save_actions(items[-200:], state)


def _sync_live_config(data: dict[str, Any], state: Path | None = None) -> None:
    """Keep in-process greenlight.CONFIG in sync when modifying the active GREENLIGHT_HOME config.json."""
    if not _is_default_state(state):
        return
    if not isinstance(getattr(greenlight_mod, "CONFIG", None), dict):
        return
    for key in ("routing", "intake"):
        if key in data:
            greenlight_mod.CONFIG[key] = data[key]
        else:
            greenlight_mod.CONFIG.pop(key, None)


def _edit_config(state: Path | None, fn: Any) -> Any:
    """Lock config.json, load strictly (fail closed on corrupt/unreadable JSON), mutate, and write atomically."""
    cfg_path = _base(state) / "config.json"
    _ensure_private_dir(cfg_path.parent)
    with state_io.file_lock(cfg_path.with_suffix(".lock"), mode=0o600):
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("config.json must contain a JSON object")
        else:
            data = {}
        changed, result = fn(data)
        if changed:
            state_io.write_json_atomic(cfg_path, data, indent=2, mode=0o600, trailing_newline=True)
            _sync_live_config(data, state)
        return result


def _find_proposal(proposal_id: str, state: Path | None = None) -> dict[str, Any] | None:
    rdir = reports_dir(state)
    latest = state_io.read_json(rdir / "latest.json", {})
    raw_props = latest.get("proposals") if isinstance(latest, dict) else None
    props = [p for p in raw_props if isinstance(p, dict)] if isinstance(raw_props, list) else []
    if exact := next((p for p in props if p.get("id") == proposal_id), None):
        return exact
    idx = state_io.read_json(rdir / "proposals.json", {})
    cand = idx.get(proposal_id) if isinstance(idx, dict) else None
    if isinstance(cand, dict):
        return cand
    # Convenience shorthand on CLI (e.g. `zombies-park` or `route-verified-agy` -> unique match in latest.json).
    prefix_hits = [p for p in props if str(p.get("id") or "").startswith(f"{proposal_id}-")]
    return prefix_hits[0] if len(prefix_hits) == 1 else None


def _apply_routing(proposal: dict[str, Any], state: Path | None = None) -> dict[str, Any]:
    step = str(proposal.get("step") or "").strip()
    raw_route = proposal.get("route")
    parsed_specs = [guardrails_mod.parse(x) for x in raw_route] if isinstance(raw_route, list) else []
    if not step or step in NON_ROUTABLE_STEPS or not parsed_specs or any(p is None for p in parsed_specs):
        return {"ok": False, "error": f"invalid routing proposal for step {step!r}: {raw_route!r}"}
    assert isinstance(raw_route, list)
    new_route = [str(x).strip() for x in raw_route]
    primary_h, primary_m = parsed_specs[0] or (None, None)

    def _mutate(data: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        prev_had_routing = "routing" in data
        rt = dict(data["routing"]) if isinstance(data.get("routing"), dict) else {}
        prev_had_steps = "steps" in rt
        steps = dict(rt["steps"]) if isinstance(rt.get("steps"), dict) else {}
        if steps.get(step) == new_route:
            return False, {"already": True}
        prev_had_step, prev_value = step in steps, steps.get(step)
        steps[step] = new_route
        rt["steps"] = steps
        data["routing"] = rt
        return True, {"already": False, "prev_had_routing": prev_had_routing, "prev_had_steps": prev_had_steps,
                      "prev_had_step": prev_had_step, "prev_value": prev_value}

    try:
        meta = _edit_config(state, _mutate)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"could not update config.json: {exc}"}
    if meta["already"]:
        return {"ok": True, "already_applied": True, "kind": "routing", "step": step, "route": new_route,
                "summary": f"Routing for {step} already set to {new_route[0]}."}
    action_id = f"act-{int(time.time())}-{secrets.token_hex(3)}"
    summary = f"Routed {step} -> {new_route[0]} (undo: bench.py review undo {action_id})"
    _record_action({
        "action_id": action_id, "ts": int(time.time()), "proposal_id": proposal.get("id"), "kind": "routing",
        "step": step, "new_route": new_route, "prev_had_routing": meta["prev_had_routing"],
        "prev_had_steps": meta["prev_had_steps"], "prev_had_step": meta["prev_had_step"], "prev_value": meta["prev_value"],
        "reversible": True, "undone": False,
    }, state)
    ev_fields: dict[str, Any] = {"harness": primary_h, **guardrails_mod.step_fields(step)}
    if primary_m and (mtok := guardrails_mod.model_token(primary_m)):
        ev_fields["model"] = mtok
    diag.event("guard", guard="routing", did="review_apply", **ev_fields)
    return {"ok": True, "action_id": action_id, "kind": "routing", "step": step, "route": new_route, "summary": summary}


def _undo_routing(act: dict[str, Any], state: Path | None = None) -> dict[str, Any]:
    step = str(act["step"])
    expected = act.get("new_route")

    def _mutate(data: dict[str, Any]) -> tuple[bool, str | None]:
        rt = dict(data["routing"]) if isinstance(data.get("routing"), dict) else {}
        steps = dict(rt["steps"]) if isinstance(rt.get("steps"), dict) else {}
        if expected is not None and steps.get(step) != expected:
            return False, f"routing.steps.{step} changed since apply; refusing to overwrite current config"
        if act.get("prev_had_step"):
            steps[step] = act.get("prev_value")
            rt["steps"] = steps
            data["routing"] = rt
        else:
            steps.pop(step, None)
            if steps or act.get("prev_had_steps"):
                rt["steps"] = steps
            else:
                rt.pop("steps", None)
            if rt or act.get("prev_had_routing"):
                data["routing"] = rt
            else:
                data.pop("routing", None)
        return True, None

    try:
        err = _edit_config(state, _mutate)
    except (OSError, ValueError) as exc:
        return {"ok": False, "action_id": act["action_id"], "error": f"could not update config.json: {exc}"}
    if err:
        return {"ok": False, "action_id": act["action_id"], "kind": "routing", "step": step, "error": err}
    diag.event("guard", guard="routing", did="review_undo", **guardrails_mod.step_fields(step))
    return {"ok": True, "action_id": act["action_id"], "kind": "routing", "step": step, "undone": True}


def _apply_finish_first(proposal: dict[str, Any], state: Path | None = None) -> dict[str, Any]:
    def _mutate(data: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        prev_had_intake = "intake" in data
        intake = dict(data["intake"]) if isinstance(data.get("intake"), dict) else {}
        if intake.get("finish_first") is True:
            return False, {"already": True}
        prev_had_ff, prev_ff = "finish_first" in intake, intake.get("finish_first")
        intake["finish_first"] = True
        data["intake"] = intake
        return True, {"already": False, "prev_had_intake": prev_had_intake, "prev_had_ff": prev_had_ff, "prev_ff": prev_ff}

    try:
        meta = _edit_config(state, _mutate)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"could not update config.json: {exc}"}
    if meta["already"]:
        return {"ok": True, "already_applied": True, "kind": "finish_first", "summary": "Finish-first intake hold is already enabled."}
    action_id = f"act-{int(time.time())}-{secrets.token_hex(3)}"
    summary = f"Enabled finish-first intake hold until land queue drains (undo: bench.py review undo {action_id})"
    _record_action({
        "action_id": action_id, "ts": int(time.time()), "proposal_id": proposal.get("id"), "kind": "finish_first",
        "prev_had_intake": meta["prev_had_intake"], "prev_had_ff": meta["prev_had_ff"], "prev_ff": meta["prev_ff"],
        "reversible": True, "undone": False,
    }, state)
    return {"ok": True, "action_id": action_id, "kind": "finish_first", "summary": summary}


def _undo_finish_first(act: dict[str, Any], state: Path | None = None) -> dict[str, Any]:
    def _mutate(data: dict[str, Any]) -> tuple[bool, str | None]:
        intake = dict(data["intake"]) if isinstance(data.get("intake"), dict) else {}
        if intake.get("finish_first") is not True:
            return False, "intake.finish_first changed since apply; refusing to overwrite current config"
        if act.get("prev_had_ff"):
            intake["finish_first"] = act.get("prev_ff")
            data["intake"] = intake
        else:
            intake.pop("finish_first", None)
            if intake or act.get("prev_had_intake"):
                data["intake"] = intake
            else:
                data.pop("intake", None)
        return True, None

    try:
        err = _edit_config(state, _mutate)
    except (OSError, ValueError) as exc:
        return {"ok": False, "action_id": act["action_id"], "error": f"could not update config.json: {exc}"}
    if err:
        return {"ok": False, "action_id": act["action_id"], "kind": "finish_first", "error": err}
    return {"ok": True, "action_id": act["action_id"], "kind": "finish_first", "undone": True}


def _is_dirty_worktree(path: Any) -> bool:
    """True when `path` is a git worktree with uncommitted/untracked files (or unreadable -> fail safe)."""
    if not isinstance(path, str) or not path or not os.path.isdir(path):
        return True
    try:
        p = subprocess.run(["git", "-C", path, "status", "--porcelain", "--untracked-files=normal"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return p.returncode != 0 or bool(p.stdout.strip())


def _has_unpushed_commits(path: str) -> bool:
    """True when `path` has committed work not reachable from any remote (fail closed on git error)."""
    try:
        head = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "HEAD"], capture_output=True, text=True, timeout=10)
        if head.returncode != 0:
            return False  # unborn clean repo with zero commits
        up = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "--quiet", "@{u}"], capture_output=True, text=True, timeout=10)
        rev_cmd = (["git", "-C", path, "rev-list", "--count", "@{u}..HEAD"]
                   if up.returncode == 0
                   else ["git", "-C", path, "rev-list", "--count", "HEAD", "--not", "--remotes"])
        cnt = subprocess.run(rev_cmd, capture_output=True, text=True, timeout=10)
        return cnt.returncode != 0 or int(cnt.stdout.strip() or "0") > 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _live_agent_error(path: str, wid: str, live_map: dict[str, Any] | None) -> str | None:
    """Return refusal reason if an active agent is running or live-agent verification failed (fail closed)."""
    if live_map is None:
        return "could not verify live agents"
    try:
        import ade_basement  # noqa: PLC0415
        live_fn = getattr(ade_basement, "_live_working_agent", None)
        if callable(live_fn) and live_fn(path):
            return "active agent running in worktree"
    except Exception:  # noqa: BLE001 - tmux server may not be running; dash.live_agents still guards below
        pass
    if entry := live_map.get(wid):
        _w, ag = entry
        if isinstance(ag, dict) and ag.get("state") in ("working", "waiting", "running", "asking"):
            return "active agent running in worktree"
    return None


def _kill_safety_error(
    target: dict[str, Any],
    live_map: dict[str, Any] | None,
    last_rows: list[dict[str, Any]],
) -> str | None:
    """Verify worktree is safe to permanently remove; return refusal reason or None."""
    wid, path = target.get("worktree_id"), target.get("path")
    if not wid:
        return "missing worktree_id"
    if not isinstance(path, str) or _is_dirty_worktree(path):
        return "dirty or unreadable worktree"
    if _has_unpushed_commits(path):
        return "unpushed local commits"
    if live_err := _live_agent_error(path, str(wid), live_map):
        return live_err
    if "head" in target and _git_head(path) != target["head"]:
        return "worktree HEAD changed since review"
    if expected_step := target.get("step"):
        cur_row = next((r for r in last_rows if str(r.get("id") or "") == str(wid)), None)
        if cur_row is not None and str(_as_dict(cur_row.get("next")).get("step") or "") != str(expected_step):
            return "workspace step changed since review"
    return None


def _apply_zombies(proposal: dict[str, Any], *, mode: str | None = None, state: Path | None = None) -> dict[str, Any]:
    import dash  # noqa: PLC0415

    eff_mode = mode or proposal.get("mode") or "park"
    if eff_mode not in ("park", "kill"):
        raise ValueError(f"unsupported zombie mode: {eff_mode!r} (use park or kill)")
    targets = proposal.get("targets") or []
    acted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    live_map: dict[str, Any] | None = None
    last_rows: list[dict[str, Any]] = []
    if eff_mode == "kill":
        last_rows = _read_last_rows(state)
        try:
            raw_live = dash.live_agents()
            live_map = raw_live if isinstance(raw_live, dict) else None
        except Exception:  # noqa: BLE001 - fail closed when live-agent check cannot run
            live_map = None
    for t in targets:
        name, wid = t.get("name"), t.get("worktree_id")
        if eff_mode == "park":
            try:
                res = dash.park(name, True, worktree_id=wid)
            except Exception as exc:  # noqa: BLE001 - keep going so earlier parked items still get recorded
                skipped.append({"name": name, "reason": str(exc)[:160]})
                continue
            if res.get("ok"):
                acted.append({"name": name, "worktree_id": wid})
            else:
                skipped.append({"name": name, "reason": res.get("error") or "park failed"})
        else:
            if reason := _kill_safety_error(t, live_map, last_rows):
                skipped.append({"name": name, "reason": reason})
                continue
            try:
                greenlight_mod.orca("worktree", "rm", "--worktree", f"id:{wid}")
                acted.append({"name": name, "worktree_id": wid})
            except Exception as exc:  # noqa: BLE001
                skipped.append({"name": name, "reason": str(exc)[:160]})
    key = "parked" if eff_mode == "park" else "killed"
    if not acted and skipped:
        reasons = "; ".join(f"{s['name']}: {s['reason']}" for s in skipped[:3])
        return {"ok": False, "kind": "zombies", "mode": eff_mode, key: [], "skipped": skipped, "error": f"skipped all zombies ({reasons})"}
    action_id = f"act-{int(time.time())}-{secrets.token_hex(3)}"
    _record_action({
        "action_id": action_id, "ts": int(time.time()), "proposal_id": proposal.get("id"), "kind": "zombies",
        "mode": eff_mode, "targets": acted, "reversible": eff_mode == "park", "undone": False,
    }, state)
    verb = "Parked" if eff_mode == "park" else "Killed"
    names = ", ".join(x["name"] for x in acted) or "none"
    hint = f" (undo: bench.py review undo {action_id})" if eff_mode == "park" else " (not reversible)"
    return {
        "ok": True, "action_id": action_id, "kind": "zombies", "mode": eff_mode,
        key: acted, "skipped": skipped, "summary": f"{verb} {len(acted)} zombie(s): {names}{hint}",
    }


def _undo_zombies(act: dict[str, Any]) -> dict[str, Any]:
    if not act.get("reversible"):
        return {"ok": False, "action_id": act["action_id"], "error": "killed workspaces cannot be undone"}
    import dash  # noqa: PLC0415

    unparked: list[str] = []
    errors: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    for t in act.get("targets") or []:
        try:
            res = dash.park(t["name"], False, worktree_id=t.get("worktree_id"))
        except Exception as exc:  # noqa: BLE001
            errors.append({"name": t["name"], "error": str(exc)[:160]})
            remaining.append(t)
            continue
        err = str(res.get("error") or "")
        if res.get("ok") or "has no (parked) in its goal" in err:
            unparked.append(t["name"])
        else:
            errors.append({"name": t["name"], "error": err or "unpark failed"})
            remaining.append(t)
    return {
        "ok": not errors, "action_id": act["action_id"], "kind": "zombies",
        "unparked": unparked, "errors": errors, "remaining": remaining, "undone": not errors,
    }


def apply_proposal(
    proposal_or_id: str | dict[str, Any],
    *,
    mode: str | None = None,
    state: Path | None = None,
) -> dict[str, Any]:
    """Apply a proposal by id (from latest.json / proposals.json) or dict directly."""
    proposal = proposal_or_id if isinstance(proposal_or_id, dict) else _find_proposal(proposal_or_id, state=state)
    if not proposal:
        return {"ok": False, "error": f"proposal not found: {proposal_or_id}"}
    kind = proposal.get("kind")
    if kind == "routing":
        return _apply_routing(proposal, state=state)
    if kind == "finish_first":
        return _apply_finish_first(proposal, state=state)
    if kind == "zombies":
        return _apply_zombies(proposal, mode=mode, state=state)
    return {"ok": False, "error": f"unknown proposal kind: {kind!r}"}


def undo_action(action_id: str | None = None, *, latest: bool = False, state: Path | None = None) -> dict[str, Any]:
    """Undo a previously applied proposal by action_id (or the newest undoable action when latest=True)."""
    rdir = _ensure_private_dir(reports_dir(state))
    with state_io.file_lock(rdir / "actions.lock", mode=0o600):
        items = _load_actions(state)
        target = None
        if action_id:
            target = next((c for c in reversed(items) if c.get("action_id") == action_id), None)
        elif latest:
            target = next((c for c in reversed(items) if not c.get("undone") and c.get("reversible", True)), None)
        if not target:
            return {"ok": False, "error": f"action not found: {action_id or 'latest'}"}
        if target.get("undone"):
            return {"ok": False, "error": f"action already undone: {target['action_id']}"}
        kind = target.get("kind")
        if kind == "routing":
            res = _undo_routing(target, state=state)
        elif kind == "finish_first":
            res = _undo_finish_first(target, state=state)
        elif kind == "zombies":
            res = _undo_zombies(target)
        else:
            return {"ok": False, "error": f"unknown action kind: {kind!r}"}
        if res.get("ok"):
            target["undone"] = True
            target["undone_at"] = int(time.time())
            _save_actions(items, state)
        elif kind == "zombies" and isinstance(res.get("remaining"), list) and len(res["remaining"]) < len(target.get("targets") or []):
            target["targets"] = res["remaining"]
            _save_actions(items, state)
        return res


# ---- top-level run + CLI ----------------------------------------------------------------------------------------------

def _parse_since(spec: str, now: float) -> float:
    """Parse a window spec like 30m, 2h, 7d, 2w identically whether `now` is live or fixed."""
    if not spec:
        return 0.0
    m = re.fullmatch(r"(\d+)([smhdw])", str(spec).strip())
    if not m:
        raise SystemExit(f"--since: use like 30m, 2h, 7d, 2w (got {spec!r})")
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2)]
    return max(0.0, now - int(m.group(1)) * mult)


def run(
    *,
    since: str = "7d",
    now: float | None = None,
    desk: bool = True,
    out_path: str | Path | None = None,
    state: Path | None = None,
) -> dict[str, Any]:
    """Compute the weekly review, write the private HTML report, and optionally post one Desk item."""
    t = time.time() if now is None else float(now)
    after = _parse_since(since, t)
    with diag.span("review") as sp:
        review = compute(after, now=t, state=state)
        html_path = write_report(review, out_path=out_path, state=state)
        desk_res = post_desk_item(review, html_path) if desk else None
        sp["n"] = len(review["proposals"])
    return {**review, "html_path": str(html_path), "desk": desk_res}


def _print_summary(res: dict[str, Any]) -> None:
    tp = res["throughput"]
    mpd = "—" if tp["merges_per_day"] is None else f"{tp['merges_per_day']:.2f}"
    dpm = "—" if tp["dispatches_per_merge"] is None else f"{tp['dispatches_per_merge']:.1f}"
    print(f"Weekly fleet review ({res['date']})")
    print(f"  merges/day: {mpd} ({tp['merges']} in {tp['days']}d) | dispatches/merge: {dpm} ({tp['dispatches']} total)")
    print(f"  zombies ({res['rules']['zombie_days']}d+): {len(res['zombies'])} | loopers: {len(res['loopers'])} | land queue: {len(res['land_queue'])}")
    print(f"  report: {res['html_path']}")
    if res["proposals"]:
        print(f"  proposals ({len(res['proposals'])}/{MAX_PROPOSALS}):")
        for i, p in enumerate(res["proposals"], 1):
            print(f"    {i}. [{p['id']}] {p['title']} — {p['rationale']}")
    else:
        print("  proposals: none")


def main(argv: list[str] | None = None, *, prog: str = "bench.py review") -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["apply"]:
        ap = argparse.ArgumentParser(prog=f"{prog} apply")
        ap.add_argument("proposal_id")
        ap.add_argument("--mode", choices=("park", "kill"), default=None)
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(args[1:])
        res = apply_proposal(a.proposal_id, mode=a.mode)
        print(json.dumps(res, indent=1) if a.json else (res.get("summary") or res.get("error") or json.dumps(res)))
        return 0 if res.get("ok") else 1
    if args[:1] == ["undo"]:
        ap = argparse.ArgumentParser(prog=f"{prog} undo")
        ap.add_argument("action_id", nargs="?")
        ap.add_argument("--latest", action="store_true")
        ap.add_argument("--json", action="store_true")
        a = ap.parse_args(args[1:])
        res = undo_action(a.action_id, latest=a.latest or not a.action_id)
        print(json.dumps(res, indent=1) if a.json else (f"Undone {res.get('action_id')}" if res.get("ok") else str(res.get("error"))))
        return 0 if res.get("ok") else 1
    if args[:1] == ["proposals"]:
        ap = argparse.ArgumentParser(prog=f"{prog} proposals")
        ap.add_argument("--json", action="store_true")
        ap.parse_args(args[1:])
        latest = state_io.read_json(reports_dir() / "latest.json", {})
        out = {"proposals": latest.get("proposals", []) if isinstance(latest, dict) else [], "actions": _load_actions()}
        print(json.dumps(out, indent=1))
        return 0
    ap = argparse.ArgumentParser(prog=prog, description="Build the weekly fleet review HTML page and one Desk item.")
    ap.add_argument("--since", default="7d", help="review window (default: 7d)")
    ap.add_argument("--out", help="override HTML report path (default: ~/.greenlight/reports/weekly-YYYY-MM-DD.html)")
    ap.add_argument("--no-desk", action="store_true", help="write the HTML report without posting a Desk item")
    ap.add_argument("--json", action="store_true", help="print full JSON payload")
    a = ap.parse_args(args)
    res = run(since=a.since, desk=not a.no_desk, out_path=a.out)
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        _print_summary(res)
    return 0


if __name__ == "__main__":
    diag.install("fleet_review")
    sys.exit(main())
