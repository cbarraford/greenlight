"""Tick-level phases, locking, auth outage notifications, and cleanup recency checks.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Runtime
adapters are injected by the caller (`scripts/orchestrate.py` facade or tests).
"""
from __future__ import annotations

import contextlib
import fcntl
import socket
import time
from pathlib import Path
from typing import Any

from .context import AUTH_FIX


def cleanup_ran_lately(state_dir: Path, *, secs: int = 300, now: float | None = None) -> bool:
    """True when `cleanup.lock` was touched within the last `secs` seconds."""
    ts = time.time() if now is None else now
    try:
        return ts - (state_dir / "cleanup.lock").stat().st_mtime < secs
    except OSError:
        return False


def take_tick_lock(
    lk: Any,
    workspace: Any,
    *,
    scheduled_waiting_fn: Any,
    want_path: Path,
    lock_wait: float,
    skill_version_fn: Any,
    started_as: str,
    diag_event_fn: Any,
    sleep_fn: Any = time.sleep,
    time_fn: Any = time.time,
) -> bool:
    """Acquire `orchestrate.lock` for a full tick or non-blocking micro-tick."""
    if workspace and scheduled_waiting_fn():
        return False
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        if workspace:
            return False
    deadline = time_fn() + lock_wait
    try:
        while time_fn() < deadline:
            want_path.touch()
            sleep_fn(0.5)
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if skill_version_fn() == started_as:
                    return True
                fcntl.flock(lk, fcntl.LOCK_UN)
                diag_event_fn("guard", guard="concurrency", did="tick_skip", status="deployed")
                return False
        diag_event_fn("guard", guard="concurrency", did="tick_skip")
        return False
    finally:
        with contextlib.suppress(OSError):
            want_path.unlink()


def phase_auth(
    now: float | None = None,
    *,
    auth_outage_fn: Any,
    auth_key: str,
    pinged_fn: Any,
    resolve_fn: Any,
    ping_fn: Any,
    hostname_fn: Any = socket.gethostname,
) -> str | None:
    """Emit or resolve the `@auth-outage:<since>` ping for System One login failures."""
    run = auth_outage_fn(now)
    cur = f"{auth_key}:{int(run['since'])}" if run else None
    open_keys = [k for k in pinged_fn() if k.startswith(auth_key + ":")]
    gone = [k for k in open_keys if k != cur]
    for k in gone:
        resolve_fn(k, "System One answers again, or has had no login failure for 2 h")
    if not run or cur in open_keys:
        return "resolved" if gone else None
    mins = int((run["last"] - run["since"]) // 60)
    fix = AUTH_FIX.get(run.get("provider"), "fix its login there")
    sent = ping_fn(
        f"System One's model ({run.get('provider')}) on {hostname_fn()} has failed its login for {mins} min: "
        f"greenlight's judgment calls fall back to local rules (they ask you instead of deciding). To fix it, {fix}; "
        "`decide.py test` there shows which provider fails. This clears itself once a call answers again "
        "(`decide.py test` counts), or after 2 h with no failure.\n"
        "Options: Done | Leave it",
        key=cur,
        kind="auth-outage",
    )
    return "pinged" if sent and not (isinstance(sent, dict) and sent.get("deduped")) else None


def summarize_tick_error(
    *,
    adopt_failed: bool,
    card_failures: list[Any],
    failures: list[str],
    cleanup_code: int,
    me_ok: bool,
) -> str | None:
    """Build the top-level tick error summary string, or None when all phases succeeded."""
    if not (adopt_failed or card_failures or failures or cleanup_code or not me_ok):
        return None
    parts = (
        (["adopt failed"] if adopt_failed else [])
        + ([f"card refresh failed for {len(card_failures)} workspace(s)"] if card_failures else [])
        + failures[:3]
        + (["cleanup failed"] if cleanup_code else [])
        + (["me notification failed"] if not me_ok else [])
    )
    return "; ".join(parts)


def count_owners(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Count rows per `next.owner` bucket for tick summary output."""
    owners: dict[str, int] = {}
    for r in rows:
        owner = r["next"]["owner"]
        owners[owner] = owners.get(owner, 0) + 1
    return owners


__all__ = [
    "cleanup_ran_lately",
    "count_owners",
    "phase_auth",
    "summarize_tick_error",
    "take_tick_lock",
]
