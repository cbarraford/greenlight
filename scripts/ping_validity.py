#!/usr/bin/env python3
"""Declarative validity predicates (`valid_while`) and fast invalidation for self-clearing pings.

A ping may carry a `valid_while` dict in its decision record describing the conditions under which it
still needs attention (workspace head SHA, MR state, unresolved threads, trust prompt, automation name,
or untrusted playbook digest). Scans, microticks, and local hooks evaluate these predicates uniformly
and fail open on stale forge data, inconclusive MR lookups, or race windows.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402


def _state_dir() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def build_for_row(row: dict[str, Any] | None, *, include_threads: bool = True) -> dict[str, Any]:
    """Capture a compact `valid_while` snapshot for a workspace row."""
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
    if mr.get("sha"):
        pred["head_sha"] = str(mr["sha"])
    if include_threads and mr.get("threads_fingerprint"):
        pred["threads_fingerprint"] = str(mr["threads_fingerprint"])
        pred["threads_count"] = int(mr.get("threads") or 0)
    asking = (row.get("agent") or {}).get("asking") or {}
    if isinstance(asking, dict) and asking.get("kind"):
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
                    return rec.get("status") not in ("failed", "error")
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
        if wid and not remote and not os.path.isdir(wid.split("::")[-1]):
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
) -> tuple[str, str]:
    """Return `(why, reason_token)` if `pred` is definitively invalidated, else `("", "")`.

    Fails open when `scan_started` predates the ping or when row facts are uncertain.
    """
    if not isinstance(pred, dict) or not pred:
        return "", ""
    ping_ts = rec.get("ts")
    if scan_started is not None and isinstance(ping_ts, int | float) and not isinstance(ping_ts, bool) and float(ping_ts) >= scan_started:
        return "", ""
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
        why = _evaluate_row_predicate(pred, row, remote=bool(os.environ.get("ORCA_ENVIRONMENT")))
        if why:
            token = "merged" if "MR/PR" in why else "head_moved" if "head moved" in why else "done"
            return why, token
    return "", ""


def evaluate_prefix_row(key: str, rec: dict[str, Any] | None, row: dict[str, Any] | None) -> tuple[str, str]:
    """Fallback staleness check for `@drift:`, `@rereview:`, and `@watchdog:` pings."""
    if not row or _row_uncertain(row):
        return "", ""
    nxt = row.get("next") or {}
    mr = row.get("mr") or {}
    if nxt.get("owner") == "done":
        return "workspace finished", "done"
    mr_state = str(mr.get("state") or "").lower()
    if mr_state in ("merged", "closed"):
        return f"MR/PR {mr_state}", "merged"
    if isinstance(rec, dict) and rec.get("valid_while"):
        return evaluate(rec.get("valid_while"), rec, by_key={str(row.get("id") or ""): row, str(row.get("name") or ""): row})
    if key.startswith(("@drift:", "@rereview:")) and isinstance(rec, dict) and rec.get("sha") and mr.get("sha"):
        if str(mr["sha"]) != str(rec["sha"]):
            return f"head moved to {str(mr['sha'])[:12]}", "head_moved"
    return "", ""


def _resolve_keyless_record(rec_id: str, why: str, reason_token: str, ping_kind: str, ws_id: str | None) -> bool:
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
        diag.event("ping_clear", ping_kind=ping_kind or "other", via="predicate", reason=reason_token or "stale",
                   ws_h=diag.h(ws_id) if ws_id else None)
    return closed


def reconcile_keyless(rows: list[dict[str, Any]], *, scan_started: float | None = None) -> int:
    """Evaluate `valid_while` predicates on open keyless decision records and close obsolete ones."""
    import decisions  # noqa: PLC0415
    by_key = {r["name"]: r for r in rows if r.get("name")} | {r["id"]: r for r in rows if r.get("id")}
    closed = 0
    for rec in decisions.load():
        if not decisions.is_open(rec) or rec.get("key") or not rec.get("id"):
            continue
        pred = rec.get("valid_while")
        if not isinstance(pred, dict) or not pred:
            continue
        why, token = evaluate(pred, rec, by_key=by_key, scan_started=scan_started)
        if why and _resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"),
                                           str(pred.get("ws_id") or rec.get("worktree_id") or "") or None):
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


def _fast_reason_for_rec(rec: dict[str, Any], *, head: str, working: bool, reason: str) -> tuple[str, str]:
    raw_pred = rec.get("valid_while")
    pred: dict[str, Any] = raw_pred if isinstance(raw_pred, dict) else {}
    old_sha = str(pred.get("head_sha") or rec.get("sha") or "")
    if head and old_sha and head != old_sha:
        return f"local head moved to {head[:12]}", "head_moved"
    key = str(rec.get("key") or "")
    if working and (key.startswith(("@stuck:", "@watchdog:")) or not key.startswith("@")):
        if not key.endswith(":verifier") and ":publish@" not in key:
            return "an agent is working on it again", "agent_working"
    if reason == "trust_cleared" and key.startswith("@trust:"):
        return "trust prompt no longer active", "trust_gone"
    return "", ""


def reconcile_workspace_fast(ws_path: str, *, working: bool = False, reason: str = "local_activity") -> int:
    """Fast local invalidation for a single workspace without waiting for a full scan."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    norm = str(Path(ws_path).resolve()) if ws_path else ""
    head = local_head_sha(norm)
    open_pings = greenlight.pinged()
    closed = 0
    for rec in decisions.load():
        if not decisions.is_open(rec):
            continue
        wid = str(rec.get("worktree_id") or "")
        pred = rec.get("valid_while") if isinstance(rec.get("valid_while"), dict) else {}
        rec_path = wid.split("::")[-1] if wid else str(pred.get("ws_id") or "").split("::")[-1]
        if not rec_path:
            continue
        with contextlib.suppress(OSError):
            if str(Path(rec_path).resolve()) != norm:
                continue
        why, token = _fast_reason_for_rec(rec, head=head, working=working, reason=reason)
        if not why:
            continue
        key = rec.get("key")
        if key and key in open_pings:
            greenlight.resolve(key, why)
            diag.event("ping_clear", ping_kind=str(rec.get("kind") or "other"), via="fast", reason=token, ws_h=diag.h(wid or norm))
            closed += 1
        elif not key and rec.get("id"):
            if _resolve_keyless_record(str(rec["id"]), why, token, str(rec.get("kind") or "other"), wid or norm):
                closed += 1
    return closed
