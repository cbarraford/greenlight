#!/usr/bin/env python3
"""Declarative validity predicates (`valid_while`) and fast invalidation for self-clearing pings.

A ping may carry a `valid_while` dict in its decision record describing the conditions under which it
still needs attention (workspace head SHA, MR state, unresolved threads, trust prompt, automation name,
or untrusted playbook digest). Scans, microticks, and local hooks evaluate these predicates uniformly
and fail open on stale forge data, inconclusive MR lookups, or race windows.
"""
from __future__ import annotations

import collections
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402

THREAD_KINDS = frozenset({"threads", "mr-threads", "review-threads"})
ASKING_KINDS = frozenset({"trust", "trust-prompt", "agent-waiting", "asking"})
_FAST_HEAD_EXEMPT_PREFIXES = ("@trust:", "@undo:", "@drift:")
_FAST_HEAD_EXEMPT_SUFFIXES = (":verifier", ":dirty-ahead")


def is_num(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, int | float) and not isinstance(v, bool)


def ping_kind_token(kind: Any) -> str:
    """Return a privacy-safe `ping_kind` token for `diag.event()` (clamping custom kinds to 'custom')."""
    s = str(kind or "").strip().lower()
    if not s:
        return "other"
    return s if s in diag.KNOWN_KINDS else "custom"


def effective_ping_ts(rec: dict[str, Any] | None) -> float:
    if not isinstance(rec, dict):
        return 0.0
    ts = float(rec["ts"]) if is_num(rec.get("ts")) else 0.0
    last_ts = float(rec["last_ts"]) if is_num(rec.get("last_ts")) else 0.0
    return max(ts, last_ts)


def build_for_row(
    row: dict[str, Any] | None,
    *,
    kind: str | None = None,
    include_asking: bool | None = None,
) -> dict[str, Any]:
    """Capture a compact, kind-scoped `valid_while` snapshot for a workspace row."""
    if not isinstance(row, dict):
        return {}
    pred: dict[str, Any] = {}
    if row.get("id"):
        pred["ws_id"] = str(row["id"])
    if row.get("name"):
        pred["ws_name"] = str(row["name"])
    raw_nxt = row.get("next")
    nxt: dict[str, Any] = raw_nxt if isinstance(raw_nxt, dict) else {}
    if nxt.get("owner"):
        pred["owner"] = str(nxt["owner"])
    if nxt.get("step"):
        pred["step"] = str(nxt["step"])
    raw_mr = row.get("mr")
    mr: dict[str, Any] = raw_mr if isinstance(raw_mr, dict) else {}
    if mr.get("iid") is not None:
        pred["mr_iid"] = mr["iid"]
    if mr.get("state"):
        pred["mr_state"] = str(mr["state"]).lower()
    if isinstance(mr.get("sha"), str) and mr["sha"]:
        pred["head_sha"] = mr["sha"]
    if isinstance(row.get("path"), str) and row["path"]:
        if local_sha := local_head_sha(row["path"]):
            pred["local_head_sha"] = local_sha
    kind_s = str(kind or "").strip().lower()
    step_s = str(nxt.get("step") or "").strip().lower()
    want_threads = (kind_s or step_s) in THREAD_KINDS
    if want_threads and mr.get("threads_fingerprint"):
        pred["threads_fingerprint"] = str(mr["threads_fingerprint"])
        threads_val = mr.get("threads")
        pred["threads_count"] = int(threads_val) if is_num(threads_val) and (isinstance(threads_val, int) or math.isfinite(threads_val)) else 0
    want_asking = include_asking if include_asking is not None else (kind_s in ASKING_KINDS)
    raw_ag = row.get("agent")
    ag: dict[str, Any] = raw_ag if isinstance(raw_ag, dict) else {}
    raw_asking = ag.get("asking")
    asking: dict[str, Any] = raw_asking if isinstance(raw_asking, dict) else {}
    if want_asking and isinstance(asking.get("kind"), str) and asking["kind"]:
        pred["asking_kind"] = asking["kind"]
    return pred


def row_uncertain(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    nxt = row.get("next") or {}
    return bool(row.get("_stale_forge") or row.get("_mr_inconclusive") or nxt.get("step") == "error")


def _automation_succeeded_after(name: str, since: float) -> bool:
    runs = diag.home() / "auto" / "runs.jsonl"
    if not runs.exists():
        return False
    try:
        with open(runs, encoding="utf-8", errors="replace") as fh:
            tail = collections.deque(fh, maxlen=200)
    except OSError:
        return False
    for line in reversed(tail):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("name") != name:
            continue
        ts = rec.get("ts")
        if not is_num(ts) or float(ts) <= since:
            break
        status = rec.get("status")
        if status == "skipped":
            continue
        return status == "ok"
    return False


def _automation_inactive(name: str) -> tuple[str, str]:
    path = diag.home() / "automations.json"
    if not path.exists():
        return "", ""
    try:
        autos = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(autos, dict):
        return "", ""
    if name not in autos:
        return f"automation {name} removed", "auto_removed"
    entry = autos[name]
    if isinstance(entry, dict) and not diag.automation_on(entry):
        return f"automation {name} disabled", "auto_disabled"
    return "", ""


def _playbook_resolved(repo: str, sha: str) -> str:
    try:
        import trust  # noqa: PLC0415
        snap, is_trusted = trust.trusted(repo)
        if is_trusted:
            return "playbook approved"
        if snap and snap.get("sha") and sha and snap["sha"] != sha:
            return "playbook changed"
    except Exception as e:  # noqa: BLE001 - fail open on trust lookup errors
        diag.event("ping_validity", op="playbook", err=type(e).__name__)
        return ""
    return ""


def _playbook_rejection_moved(repo: str, rejected: dict[str, str]) -> str:
    """Why a ping about files that can't load is over: they load, the repo is gone, or the next scan asks about what's left."""
    try:
        import trust  # noqa: PLC0415
        now = trust.snapshot(repo)["rejected"]
        if now != rejected:
            return "playbook files changed" if now else "playbook files load"
    except Exception as e:  # noqa: BLE001 - fail open, as _playbook_resolved
        diag.event("ping_validity", op="playbook", err=type(e).__name__)
    return ""


def _evaluate_row_predicate(pred: dict[str, Any], row: dict[str, Any] | None, *, remote: bool) -> tuple[str, str]:
    if row is None:
        wid = str(pred.get("ws_id") or "")
        path = wid.split("::")[-1] if wid else ""
        if wid and not remote and os.path.isabs(path) and not os.path.isdir(path):
            return "workspace removed", "done"
        return "", ""
    if row_uncertain(row):
        return "", ""
    nxt = row.get("next") or {}
    if nxt.get("owner") == "done" and pred.get("owner") != "done":
        return "workspace finished", "done"
    mr = row.get("mr") or {}
    mr_state = str(mr.get("state") or "").lower()
    if pred.get("mr_state") in ("opened", "open") and mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}", "merged"
    if pred.get("head_sha") and mr.get("sha") and str(mr["sha"]) != str(pred["head_sha"]):
        return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    if (pred.get("threads_fingerprint") and pred.get("threads_count", 0) > 0
            and mr.get("threads_fingerprint") != pred["threads_fingerprint"]
            and not mr.get("todo_threads") and int(mr.get("threads") or 0) == 0):
        return "review threads resolved", "threads_resolved"
    if pred.get("asking_kind"):
        asking = (row.get("agent") or {}).get("asking") or {}
        if asking.get("kind") != pred["asking_kind"]:
            return f"{pred['asking_kind']} prompt cleared", "trust_gone"
    return "", ""


def scan_predates_ping(rec: dict[str, Any] | None, scan_started: float | None) -> bool:
    """Return True when `scan_started` predates (or shares the second of) `rec`'s effective timestamp."""
    if scan_started is None or not isinstance(rec, dict):
        return False
    ping_ts = effective_ping_ts(rec)
    return ping_ts > 0 and ping_ts >= int(scan_started)


def evaluate(
    pred: dict[str, Any] | None,
    rec: dict[str, Any],
    *,
    by_key: dict[str, dict[str, Any]],
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
) -> tuple[str, str]:
    """Return `(why, reason_token)` if `pred` is definitively invalidated, else `("", "")`.

    Fails open when `scan_started` predates the ping (or its reopen), when the workspace was not part of
    a partial scan (`scanned_ids`), when the user explicitly reopened the ping, or on uncertain row facts.
    """
    if not isinstance(pred, dict) or not pred or rec.get("user_reopened"):
        return "", ""
    if scan_predates_ping(rec, scan_started):
        return "", ""
    ping_ts = effective_ping_ts(rec)
    if pred.get("automation"):
        auto_name = str(pred["automation"])
        since = float(pred["failed_ts"]) if is_num(pred.get("failed_ts")) else ping_ts
        if _automation_succeeded_after(auto_name, since):
            return f"automation {auto_name} succeeded", "auto_ok"
        return _automation_inactive(auto_name)
    if pred.get("playbook_repo"):
        repo, bad = str(pred["playbook_repo"]), pred.get("playbook_rejected")
        why = _playbook_rejection_moved(repo, bad) if bad else _playbook_resolved(repo, str(pred.get("playbook_sha") or ""))
        if why:
            return why, "trust_gone"
        return "", ""
    ws_id = str(pred.get("ws_id") or "")
    ws_name = str(pred.get("ws_name") or "")
    if ws_id or ws_name:
        row = by_key.get(ws_id) if ws_id else by_key.get(ws_name)
        row_id = ws_id or str((row or {}).get("id") or "")
        if scanned_ids is not None and (not row_id or row_id not in scanned_ids):
            return "", ""
        return _evaluate_row_predicate(pred, row, remote=bool(os.environ.get("ORCA_ENVIRONMENT")))
    return "", ""


def evaluate_prefix_row(
    key: str,
    rec: dict[str, Any] | None,
    row: dict[str, Any] | None,
    *,
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
) -> tuple[str, str]:
    """Fallback staleness check for `@drift:`, `@rereview:`, `@watchdog:` and `@ci-update:<card>:<head>` pings."""
    if not row or row_uncertain(row):
        return "", ""
    if isinstance(rec, dict) and rec.get("user_reopened"):
        return "", ""
    if scanned_ids is not None and str(row.get("id") or "") not in scanned_ids:
        return "", ""
    if scan_predates_ping(rec, scan_started):
        return "", ""
    nxt = row.get("next") or {}
    mr = row.get("mr") or {}
    if nxt.get("owner") == "done":
        return "workspace finished", "done"
    mr_state = str(mr.get("state") or "").lower()
    if mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}", "merged"
    if key.startswith(("@drift:", "@rereview:")) and isinstance(rec, dict) and rec.get("sha") and mr.get("sha"):
        if str(mr["sha"]) != str(rec["sha"]):
            return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    if key.startswith("@ci-update:") and mr.get("sha") and str(mr["sha"]) != key.rpartition(":")[2]:
        return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    return "", ""


def resolve_keyless_record(
    rec_id: str,
    why: str,
    reason_token: str,
    ping_kind: str,
    ws_id: str | None,
    *,
    via: str = "predicate",
) -> bool:
    """Close an open keyless `via == 'ping'` decision record and emit outbox/diag events."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    closed = False
    with decisions.book() as recs:
        for r in recs:
            if (r.get("id") == rec_id and r.get("via") == "ping" and decisions.is_open(r)
                    and not r.get("user_reopened") and not r.get("key")):
                r["closed"] = f"resolved: {why}"
                r["closed_ts"] = int(time.time())
                greenlight.outbox({"resolve_record": rec_id, "reason": why})
                closed = True
                break
    if closed:
        diag.event("ping_clear", ping_kind=ping_kind_token(ping_kind), via=via, reason=reason_token or "stale",
                   ws_h=diag.h(ws_id) if ws_id else None)
    return closed


def reconcile_keyless(
    rows: list[dict[str, Any]],
    *,
    scan_started: float | None = None,
    scanned_ids: Collection[str] | None = None,
    by_key: dict[str, dict[str, Any]] | None = None,
    open_recs: list[dict[str, Any]] | None = None,
) -> int:
    """Evaluate `valid_while` predicates on open keyless ping records and close obsolete ones."""
    import decisions  # noqa: PLC0415
    lookup = by_key if by_key is not None else (
        {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    )
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    closed = 0
    for rec in recs:
        if rec.get("via") != "ping" or not decisions.is_open(rec) or rec.get("key") or not rec.get("id"):
            continue
        pred = rec.get("valid_while")
        if not isinstance(pred, dict) or not pred:
            continue
        why, token = evaluate(pred, rec, by_key=lookup, scan_started=scan_started, scanned_ids=scanned_ids)
        if why and resolve_keyless_record(
            str(rec["id"]), why, token, str(rec.get("kind") or "other"),
            str(pred.get("ws_id") or rec.get("worktree_id") or "") or None, via="predicate",
        ):
            closed += 1
    return closed


def local_head_sha(path: str) -> str:
    """Fast local `git rev-parse HEAD` for a workspace path, or empty string on error."""
    if not path or not os.path.isdir(path):
        return ""
    try:
        res = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=3, check=False)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _fast_reason_for_rec(rec: dict[str, Any], *, head: str, working: bool) -> tuple[str, str]:
    if rec.get("user_reopened"):
        return "", ""
    key = str(rec.get("key") or "")
    raw_pred = rec.get("valid_while")
    pred: dict[str, Any] = raw_pred if isinstance(raw_pred, dict) else {}
    old_local = str(pred.get("local_head_sha") or "")
    head_exempt = (
        key.startswith(_FAST_HEAD_EXEMPT_PREFIXES)
        or key.endswith(_FAST_HEAD_EXEMPT_SUFFIXES)
        or ":publish@" in key
    )
    if not head_exempt and head and old_local and head != old_local:
        return f"local head moved to {head[:12]}", "head_moved"
    if working and key.startswith("@watchdog:"):
        return "an agent is working on it again", "agent_working"
    return "", ""


def _matching_workspace_recs(recs: list[dict[str, Any]], norm: str) -> list[tuple[dict[str, Any], str]]:
    import decisions  # noqa: PLC0415
    matched: list[tuple[dict[str, Any], str]] = []
    for rec in recs:
        if rec.get("via") != "ping" or not decisions.is_open(rec):
            continue
        wid = str(rec.get("worktree_id") or "")
        raw_pred = rec.get("valid_while")
        pred = raw_pred if isinstance(raw_pred, dict) else {}
        rec_path = wid.split("::")[-1] if wid else str(pred.get("ws_id") or "").split("::")[-1]
        if not rec_path:
            continue
        try:
            resolved = str(Path(rec_path).resolve())
        except (OSError, RuntimeError):
            continue
        if resolved == norm:
            matched.append((rec, wid or norm))
    return matched


def reconcile_workspace_fast(
    ws_path: str,
    *,
    working: bool = False,
    open_recs: list[dict[str, Any]] | None = None,
    open_pings: dict[str, Any] | None = None,
) -> int:
    """Fast local invalidation for a single workspace without waiting for a full scan."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    if not ws_path:
        return 0
    try:
        norm = str(Path(ws_path).resolve())
    except (OSError, RuntimeError):
        return 0
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    matched = _matching_workspace_recs(recs, norm)
    if not matched:
        return 0
    need_head = any(isinstance(p := r.get("valid_while"), dict) and p.get("local_head_sha") for r, _ in matched)
    head = local_head_sha(norm) if need_head else ""
    pings = open_pings if open_pings is not None else greenlight.pinged()
    resolved_keys: set[str] = set()
    closed = 0
    for rec, ws_ref in matched:
        why, token = _fast_reason_for_rec(rec, head=head, working=working)
        if not why:
            continue
        key = rec.get("key")
        if key and key in pings and key not in resolved_keys:
            greenlight.resolve(key, why)
            resolved_keys.add(str(key))
            diag.event("ping_clear", ping_kind=ping_kind_token(rec.get("kind")), via="fast", reason=token, ws_h=diag.h(ws_ref))
            closed += 1
        elif not key and rec.get("id"):
            if resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"), ws_ref, via="fast"):
                closed += 1
    return closed
