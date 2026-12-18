#!/usr/bin/env python3
"""Declarative validity predicates (`valid_while`) and fast invalidation for self-clearing pings.

A ping may carry a `valid_while` dict in its decision record describing the conditions under which it
still needs attention (workspace head SHA, MR state, unresolved threads, trust prompt, automation name,
or untrusted playbook digest). Scans, microticks, and local hooks evaluate these predicates uniformly
and fail open on stale forge data, inconclusive MR lookups, or race windows.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402


def _state_dir() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _is_num(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, int | float) and not isinstance(v, bool)


_HEAD_SENSITIVE_KINDS = frozenset({"rereview", "drift", "review-request", "ci", "conflicts", "merge"})
_ASKING_KINDS = frozenset({"agent-asking", "agent-permission", "trust-prompt"})


def diag_kind(kind: Any) -> str:
    """Normalize a ping kind against `diag.KNOWN_KINDS` so custom step names never leak to the trail."""
    k = str(kind or "other")
    return k if k in diag.KNOWN_KINDS else "custom"


def _is_head_exempt(key: str) -> bool:
    return key.endswith(":verifier") or ":publish@" in key


def _skip_rec(rec: dict[str, Any] | None, scan_started: float | None) -> bool:
    if not isinstance(rec, dict):
        return False
    if rec.get("reopened_ts"):
        return True
    ping_ts = rec.get("ts")
    return scan_started is not None and _is_num(ping_ts) and float(ping_ts) >= scan_started


def build_for_row(
    row: dict[str, Any] | None,
    *,
    kind: str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """Capture a scoped `valid_while` snapshot for a workspace row."""
    if not isinstance(row, dict):
        return {}
    pred: dict[str, Any] = {}
    if row.get("id"):
        pred["ws_id"] = str(row["id"])
    if row.get("name"):
        pred["ws_name"] = str(row["name"])
    nxt = row.get("next") or {}
    if nxt.get("owner"):
        pred["owner"] = str(nxt["owner"])
    if nxt.get("step"):
        pred["step"] = str(nxt["step"])
    mr = row.get("mr") or {}
    if mr.get("iid") is not None:
        pred["mr_iid"] = mr["iid"]
    if mr.get("state"):
        pred["mr_state"] = str(mr["state"]).lower()
    key_s, kind_s = str(key or ""), str(kind or "").lower()
    scoped = bool(key_s or kind_s)
    want_head = not _is_head_exempt(key_s) and (
        not scoped or kind_s in _HEAD_SENSITIVE_KINDS or key_s.startswith(("@drift:", "@rereview:"))
    )
    if want_head:
        if mr.get("sha"):
            pred["head_sha"] = str(mr["sha"])
        if row.get("path") and (lhead := local_head_sha(str(row["path"]))):
            pred["local_head_sha"] = lhead
    if (not scoped or kind_s == "threads" or nxt.get("step") == "threads") and mr.get("threads_fingerprint"):
        pred["threads_fingerprint"] = str(mr["threads_fingerprint"])
        pred["threads_count"] = int(mr.get("threads") or 0)
    asking = (row.get("agent") or {}).get("asking") or {}
    if (not scoped or kind_s in _ASKING_KINDS or key_s.startswith(("@trust:", "@stuck:"))) and isinstance(asking, dict) and asking.get("kind"):
        pred["asking_kind"] = str(asking["kind"])
    return pred


def _row_uncertain(row: dict[str, Any] | None) -> bool:
    if not isinstance(row, dict):
        return False
    nxt = row.get("next") or {}
    return bool(row.get("_stale_forge") or row.get("_mr_inconclusive") or nxt.get("step") == "error")


def _automation_succeeded_after(name: str, since: float) -> bool:
    runs = _state_dir() / "auto" / "runs.jsonl"
    if not runs.exists():
        return False
    try:
        with open(runs, encoding="utf-8", errors="replace") as fh:
            for line in reversed(fh.readlines()[-200:]):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("name") != name:
                    continue
                ts = rec.get("ts")
                if _is_num(ts) and float(ts) > since:
                    status = rec.get("status")
                    if status == "skipped":
                        continue
                    return status == "ok"
                break
    except (OSError, ValueError):
        return False
    return False


def _playbook_resolved(repo: str, sha: str) -> str:
    try:
        import trust  # noqa: PLC0415
        snap, is_trusted = trust.trusted(repo)
        if is_trusted:
            return "playbook approved"
        if snap and snap.get("sha") and sha and snap["sha"] != sha:
            return "playbook changed"
    except Exception:  # noqa: BLE001 - fail open on trust lookup errors
        return ""
    return ""


def _evaluate_row_predicate(pred: dict[str, Any], row: dict[str, Any] | None, *, remote: bool) -> str:
    if row is None:
        wid = str(pred.get("ws_id") or "")
        path = wid.split("::")[-1] if wid else ""
        if wid and not remote and os.path.isabs(path) and not os.path.isdir(path):
            return "workspace removed"
        return ""
    if _row_uncertain(row):
        return ""
    nxt = row.get("next") or {}
    if nxt.get("owner") == "done" and pred.get("owner") != "done":
        return "workspace finished"
    mr = row.get("mr") or {}
    mr_state = str(mr.get("state") or "").lower()
    if pred.get("mr_state") in ("opened", "open") and mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}"
    if pred.get("head_sha") and mr.get("sha") and str(mr["sha"]) != str(pred["head_sha"]):
        return f"head moved to {str(mr['sha'])[:12]}"
    if (pred.get("threads_fingerprint") and pred.get("threads_count", 0) > 0
            and mr.get("threads_fingerprint") != pred["threads_fingerprint"]
            and not mr.get("todo_threads") and int(mr.get("threads") or 0) == 0):
        return "review threads resolved"
    if pred.get("asking_kind"):
        asking = (row.get("agent") or {}).get("asking") or {}
        if asking.get("kind") != pred["asking_kind"]:
            return f"{pred['asking_kind']} prompt cleared"
    return ""


def evaluate(
    pred: dict[str, Any] | None,
    rec: dict[str, Any],
    *,
    by_key: dict[str, dict[str, Any]],
    scan_started: float | None = None,
    scanned_ids: set[str] | None = None,
) -> tuple[str, str]:
    """Return `(why, reason_token)` if `pred` is definitively invalidated, else `("", "")`.

    Fails open when `scan_started` predates the ping or when row facts are uncertain.
    """
    if not isinstance(pred, dict) or not pred or _skip_rec(rec, scan_started):
        return "", ""
    ping_ts = rec.get("ts")
    if pred.get("automation"):
        since = float(pred.get("failed_ts") or ping_ts or 0)
        if _automation_succeeded_after(str(pred["automation"]), since):
            return f"automation {pred['automation']} succeeded", "auto_ok"
        return "", ""
    if pred.get("playbook_repo"):
        why = _playbook_resolved(str(pred["playbook_repo"]), str(pred.get("playbook_sha") or ""))
        if why:
            return why, "trust_gone"
        return "", ""
    if pred.get("ws_id") or pred.get("ws_name"):
        row = by_key.get(str(pred.get("ws_id") or "")) or by_key.get(str(pred.get("ws_name") or ""))
        if scanned_ids is not None:
            row_id = str((row or {}).get("id") or pred.get("ws_id") or "")
            if not row_id or row_id not in scanned_ids:
                return "", ""
        why = _evaluate_row_predicate(pred, row, remote=bool(os.environ.get("ORCA_ENVIRONMENT")))
        if why:
            token = "merged" if "MR/PR" in why else "head_moved" if "head moved" in why else "done"
            return why, token
    return "", ""


def evaluate_prefix_row(
    key: str,
    rec: dict[str, Any] | None,
    row: dict[str, Any] | None,
    *,
    scan_started: float | None = None,
) -> tuple[str, str]:
    """Fallback staleness check for `@drift:`, `@rereview:`, and `@watchdog:` pings."""
    if not row or _row_uncertain(row) or _skip_rec(rec, scan_started):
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
    """Close an open keyless decision record and emit its `resolve_record` outbox + `ping_clear` diag event."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    closed = False
    with decisions.book() as recs:
        for r in recs:
            if r.get("id") == rec_id and decisions.is_open(r):
                r["closed"] = f"resolved: {why}"
                r["closed_ts"] = int(time.time())
                closed = True
                break
    if closed:
        greenlight.outbox({"resolve_record": rec_id, "reason": why})
        diag.event("ping_clear", ping_kind=diag_kind(ping_kind), via=via, reason=reason_token or "stale",
                   ws_h=diag.h(ws_id) if ws_id else None)
    return closed


def reconcile_keyless(
    rows: list[dict[str, Any]],
    *,
    scan_started: float | None = None,
    scanned_ids: set[str] | None = None,
    open_recs: list[dict[str, Any]] | None = None,
    by_key: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Evaluate `valid_while` predicates on open keyless decision records and close obsolete ones."""
    import decisions  # noqa: PLC0415
    row_map = by_key if by_key is not None else (
        {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    )
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    closed = 0
    for rec in recs:
        if rec.get("key") or not rec.get("id"):
            continue
        pred = rec.get("valid_while")
        if not isinstance(pred, dict) or not pred:
            continue
        wid = str(pred.get("ws_id") or rec.get("worktree_id") or "")
        if scanned_ids is not None and wid and wid not in scanned_ids:
            continue
        why, token = evaluate(pred, rec, by_key=row_map, scan_started=scan_started, scanned_ids=scanned_ids)
        if why and resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"), wid or None, via="predicate"):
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
    if rec.get("reopened_ts"):
        return "", ""
    key = str(rec.get("key") or "")
    if _is_head_exempt(key):
        return "", ""
    raw_pred = rec.get("valid_while")
    pred: dict[str, Any] = raw_pred if isinstance(raw_pred, dict) else {}
    old_local = str(pred.get("local_head_sha") or "")
    if head and old_local and head != old_local:
        return f"local head moved to {head[:12]}", "head_moved"
    if working and (key.startswith(("@stuck:", "@watchdog:")) or pred.get("asking_kind")):
        return "an agent is working on it again", "agent_working"
    return "", ""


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
    recs = open_recs if open_recs is not None else [r for r in decisions.load() if decisions.is_open(r)]
    if not recs or not ws_path:
        return 0
    try:
        norm = str(Path(ws_path).resolve())
    except (OSError, RuntimeError):
        return 0
    matched: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for rec in recs:
        wid = str(rec.get("worktree_id") or "")
        raw_pred = rec.get("valid_while")
        pred: dict[str, Any] = raw_pred if isinstance(raw_pred, dict) else {}
        rec_path = wid.split("::")[-1] if wid else str(pred.get("ws_id") or "").split("::")[-1]
        if not rec_path:
            continue
        try:
            if str(Path(rec_path).resolve()) != norm:
                continue
        except (OSError, RuntimeError):
            continue
        matched.append((rec, pred, wid or norm))
    if not matched:
        return 0
    need_head = any(bool(pred.get("local_head_sha")) for _, pred, _ in matched)
    head = local_head_sha(norm) if need_head else ""
    pings = open_pings if open_pings is not None else greenlight.pinged()
    closed = 0
    for rec, _, target_ws in matched:
        why, token = _fast_reason_for_rec(rec, head=head, working=working)
        if not why:
            continue
        key = rec.get("key")
        if key and key in pings:
            pings.pop(key, None)
            greenlight.resolve(key, why)
            diag.event("ping_clear", ping_kind=diag_kind(rec.get("kind")), via="fast", reason=token, ws_h=diag.h(target_ws))
            closed += 1
        elif not key and rec.get("id"):
            if resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"), target_ws, via="fast"):
                closed += 1
    return closed
