"""Permission-denial persistence, approval consumption, and output capping for chat.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Runtime
dependencies (e.g. `chief_perms` checks, atomic writers, diagnostics) are
injected by callers.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import time
import uuid
from typing import Any

APPROVAL_TTL = 3600
RUN_TIMEOUT = 120
RUN_OUT_MAX = 20000


def valid_record(rec: Any, *, exec_max: int, ctrl_bidi_re: Any, valid_rule_fn: Any) -> bool:
    """Validate a stored approval record (`exec` or `rule`)."""
    if not isinstance(rec, dict):
        return False
    if rec.get("kind") == "exec":
        cmd, always = rec.get("command"), rec.get("always", [])
        return (
            isinstance(cmd, str)
            and bool(cmd.strip())
            and len(cmd) <= exec_max
            and not ctrl_bidi_re.search(cmd.replace("\n", "").replace("\t", ""))
            and isinstance(always, list)
            and all(isinstance(r, str) and r.startswith("Bash(") and valid_rule_fn(r) for r in always)
        )
    return bool(rec.get("kind", "rule") == "rule" and valid_rule_fn(rec.get("rule")))


def format_merged_what(prefix: str, details: list[str], limit: int = 600) -> str:
    """Render one or more unique call details under a shared prefix, capping at `limit`."""
    if not prefix:
        return details[0]
    head = f"{prefix} ("
    shown: list[str] = []
    for i, d in enumerate(details):
        rest = len(details) - i
        cand = head + "; ".join([*shown, d]) + ")"
        if len(cand) <= limit:
            shown.append(d)
            continue
        suffix = f"; … (+{rest} more))" if shown else f"… (+{rest} more))"
        if not shown:
            room = max(0, limit - len(head) - len(f"… (+{rest} more))"))
            return head + d[:room] + f"… (+{rest} more))"
        return head + "; ".join(shown) + suffix
    return head + "; ".join(shown) + ")"


def approval_entry(
    tool: str,
    item: dict[str, Any],
    now: float,
    by_key: dict[str, tuple[dict[str, Any], str, list[str], set[str]]],
    store: dict[str, dict[str, Any]],
    items: list[dict[str, Any]],
) -> None:
    """Add one denial item to `store` and `items`, merging repeats."""
    kind = item["kind"]
    key = f"{kind}:{tool}:{item['what']}" if kind == "blocked" else f"{kind}:{item.get('command') or item.get('rule')}"
    if key in by_key:
        if kind == "rule":
            it, pfx, details, seen = by_key[key]
            if item["what"] not in seen:
                seen.add(item["what"])
                details.append(item["what"])
                it["what"] = format_merged_what(pfx, details)
        return
    aid = uuid.uuid4().hex[:12]
    out: dict[str, Any] = {"id": aid, "tool": tool or "tool", "kind": kind, "what": item["what"]}
    if kind == "exec":
        store[aid] = {"kind": "exec", "command": item["command"], "always": item["always"], "at": now}
        out["always"] = item["always"]
    elif kind == "rule":
        store[aid] = {"kind": "rule", "rule": item["rule"], "at": now}
        out["what"] = format_merged_what(item["prefix"], [item["what"]])
    by_key[key] = (out, item.get("prefix", ""), [item["what"]], {item["what"]})
    items.append(out)


def approval_scope(window_scope: dict[str, Any] | None) -> str:
    """Hash window membership independent of serialization and ordering."""
    if window_scope is None:
        return ""
    payload = json.dumps([sorted(window_scope["paths"]), sorted(window_scope["repos"])]).encode()
    return hashlib.sha256(payload).hexdigest()


def load_approvals(path: str) -> dict[str, Any] | None:
    """Read the approvals JSON file with `O_NOFOLLOW`, returning None on error."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            store = json.load(fh)
    except (OSError, ValueError):
        return None
    return store if isinstance(store, dict) else None


def save_denials_unlocked(
    denials: Any,
    *,
    engine: str = "claude",
    subscription: str = "default",
    approvals_file: str,
    write_approvals_fn: Any,
    profile_dirs_fn: Any,
    denial_item_fn: Any,
    scope_fn: Any,
    diag_event_fn: Any,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Persist permission denials and return approval items for the stream."""
    store: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    by_key: dict[str, tuple[dict[str, Any], str, list[str], set[str]]] = {}
    ts = time.time() if now is None else now
    good = [d for d in denials if isinstance(d, dict)] if isinstance(denials, list) else []
    dirs = profile_dirs_fn() if good else []
    for d in good:
        tool = str(d.get("tool_name") or "")
        item = denial_item_fn(tool, d.get("tool_input"), dirs)
        if engine != "claude":
            if item["kind"] == "exec":
                item["always"] = []
                tool = f"{engine} command (once only, no persistent grant)"
            else:
                item["kind"] = "blocked"
                tool = f"{engine} {tool} (grant unsupported)"
        approval_entry(tool, item, ts, by_key, store, items)
    scope = scope_fn() if store else ""
    for rec in store.values():
        rec.update(engine=engine, scope=scope, subscription=subscription)
    try:
        write_approvals_fn(store)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(approvals_file)
        return []
    if items:
        kinds = [i["kind"] for i in items]
        diag_event_fn(
            "chat_approval",
            n=len(items),
            exec=kinds.count("exec"),
            rule=kinds.count("rule"),
            blocked=kinds.count("blocked"),
            always=sum(1 for i in items if i.get("always")),
        )
    return items


def take_approvals_unlocked(
    ids: list[str],
    *,
    rules_ok: bool = True,
    engine: str = "claude",
    load_fn: Any,
    write_fn: Any,
    valid_record_fn: Any,
    scope_fn: Any,
    ttl: int = APPROVAL_TTL,
    now: float | None = None,
    commit: bool = True,
) -> list[dict[str, Any]]:
    """Validate and (when commit=True) atomically consume all requested approval ids."""
    req = list(dict.fromkeys(aid.strip() for aid in ids if isinstance(aid, str) and aid.strip()))
    store = load_fn() if req else None
    if store is None:
        return []
    ts = time.time() if now is None else now
    scope = scope_fn()
    recs: list[dict[str, Any]] = []
    for aid in req:
        rec = _validate_approval_entry(
            store.get(aid),
            rules_ok=rules_ok,
            engine=engine,
            scope=scope,
            ts=ts,
            ttl=ttl,
            valid_record_fn=valid_record_fn,
        )
        if rec is None:
            return []
        recs.append(rec)
    if not commit:
        return recs
    for aid in req:
        store.pop(aid, None)
    try:
        write_fn(store)
    except OSError:
        return []
    return recs


def _validate_approval_entry(
    rec: Any,
    *,
    rules_ok: bool,
    engine: str,
    scope: str,
    ts: float,
    ttl: int,
    valid_record_fn: Any,
) -> dict[str, Any] | None:
    if not valid_record_fn(rec) or (rec.get("kind", "rule") == "rule" and not rules_ok):
        return None
    try:
        at = float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(at) or ts - at >= ttl or at > ts + 300:
        return None
    if rec.get("engine", "claude") != engine or rec.get("scope", "") != scope:
        return None
    if engine != "claude" and rec.get("always"):
        return None
    return dict(rec, kind=rec.get("kind", "rule"))


def cap_output(out: str, limit: int = RUN_OUT_MAX) -> str:
    """Truncate command output to `limit` chars, preserving head (40%) and tail (60%)."""
    if len(out) <= limit:
        return out
    head, tail = limit * 2 // 5, limit * 3 // 5
    return out[:head] + f"\n… ({len(out) - head - tail} chars cut) …\n" + out[-tail:]


def any_rule_approval(ids: list[str], store: dict[str, Any] | None) -> bool:
    """True when any id in `ids` refers to a `rule` approval record in `store`."""
    data = store or {}
    return any(isinstance(data.get(i), dict) and data[i].get("kind", "rule") == "rule" for i in ids)


__all__ = [
    "APPROVAL_TTL",
    "RUN_OUT_MAX",
    "RUN_TIMEOUT",
    "any_rule_approval",
    "approval_entry",
    "approval_scope",
    "cap_output",
    "format_merged_what",
    "load_approvals",
    "save_denials_unlocked",
    "take_approvals_unlocked",
    "valid_record",
]
