"""Board formatting, scan timestamps, delta reconciliation, and turn context helpers.

Stdlib-only: never imports top-level `scripts/*.py` modules directly.
"""
from __future__ import annotations

import re
import time
from typing import Any

BOARD_ROW_RE = re.compile(r"(- (.+?) \((?:\[[#!]\d+\]\(.+?\)|[#!]\d+|no MR), .+?\)): ")
_PLACE_RE = re.compile(r"(- .+?) \((?:\[[#!]\d+\]\(.+?\)|[#!]\d+|no MR), (.+?)(?:, /.*)?\)")


def format_scan_time(scanned: Any, *, now_localtime: Any = None) -> str:
    """Format the last full scan's unix timestamp in local time, or `''`."""
    if not isinstance(scanned, int | float) or isinstance(scanned, bool) or scanned <= 0:
        return ""
    try:
        when = time.localtime(scanned)
    except (OSError, OverflowError, ValueError):
        return ""
    today = time.localtime() if now_localtime is None else now_localtime
    fmt = "%H:%M" if when[:3] == today[:3] else "%Y-%m-%d %H:%M"
    return time.strftime(fmt, when)


def board_header(
    seen: dict[str, Any],
    digest: str,
    scanned: Any,
    scope: str,
    is_initial: bool,
    observed: Any = None,
) -> str:
    """Header for BOARD (initial full board or delta lines), stamped with scan finish time."""
    scan_when = format_scan_time(scanned)
    when = f", {scan_when}" if scan_when else ""
    sample = f"; local worktrees sampled at {time.strftime('%H:%M:%S', time.localtime(observed))}" if observed is not None else ""
    if is_initial:
        return f"BOARD (greenlight's latest scan{when}{sample}{scope}):"
    same_scan = scanned == seen.get("scanned")
    if seen.get("board") == digest and (same_scan or not scan_when):
        return f"BOARD (more lines from the same scan, for this message{sample}):"
    if not same_scan and scan_when:
        kind = "more lines" if seen.get("board") == digest else "updates"
        return f"BOARD ({kind} from latest scan{when}{sample}):"
    return f"BOARD (updated lines; last full scan{when}{sample}):" if scan_when else f"BOARD (updated lines{sample}):"


def head_notice(allow: dict[str, Any] | None, seen: dict[str, Any]) -> str:
    """Report up to ten changed heads. Keep the rest pending for the next message."""
    previous = seen.get("heads") or {}
    heads = {
        name: identity[3]
        for name, identity in (allow or {}).items()
        if isinstance(identity, tuple) and len(identity) > 3 and identity[3]
    }
    changed = [name for name, sha in heads.items() if previous.get(name) not in (None, sha)]
    seen["heads"] = heads | {name: previous[name] for name in changed[10:]}
    if not changed:
        return ""
    return (
        "BOARD head update: "
        + ", ".join(changed[:10])
        + ". Earlier head-specific approvals and card facts may be stale; verify this commit again.\n\n"
    )


def board_prefix(line: str) -> str:
    """Return the workspace identity prefix before the first ` | ` delimiter."""
    match = BOARD_ROW_RE.match(line)
    return match[1] if match else line


def by_workspace(lines: list[str] | set[str]) -> dict[str, list[str]]:
    """Group board lines by their workspace prefix."""
    grouped: dict[str, list[str]] = {}
    for line in lines:
        grouped.setdefault(board_prefix(line), []).append(line)
    return grouped


def _renumbered(gone: list[str], came: list[str]) -> list[tuple[str, str]]:
    """Pair rows whose PR opened, closed or changed: the same name and repo, and as many rows after as before."""
    def places(lines: list[str]) -> dict[Any, list[str]]:
        grouped: dict[Any, list[str]] = {}
        for line in lines:
            match = _PLACE_RE.fullmatch(board_prefix(line))
            grouped.setdefault(match.groups() if match else line, []).append(line)
        return grouped

    after = places(came)
    return [
        pair
        for place, lines in places(gone).items()
        if len(lines) == len(after.get(place, []))
        for pair in zip(lines, after[place], strict=True)
    ]


def reconcile_board_lines(
    previous: dict[str, str],
    current: set[str],
    focused: str,
    shown: list[str],
    *,
    digest_fn: Any,
) -> str:
    """Explain changed and removed rows the session saw, even outside the new focus."""
    missing = [line for line in previous if line not in current]
    if not missing:
        return ""
    old, new = by_workspace(missing), by_workspace(current)
    seen = by_workspace(set(previous))
    gone = [line for line in missing if board_prefix(line) not in new]
    renumbered = _renumbered(gone, sorted(line for key, lines in new.items() if key not in seen for line in lines))
    changed = ([
        (lines[0], new[key][0])
        for key, lines in old.items()
        if len(lines) == len(new.get(key, [])) == 1
    ] + renumbered)[:20]
    note = ""
    for before, after in changed:
        del previous[before]
        if after not in shown:
            note += f"BOARD update: {after}\n\n"
        previous[after] = digest_fn(after)
    moved = {before for before, _ in renumbered}
    removed = [line for line in gone if line not in moved]
    if len(removed) > 20:
        previous.clear()
        return note + f"BOARD reset (current workspaces in this window):\n{focused or '(no workspaces)'}\n\n"
    if removed:
        note += "BOARD update (no longer on this board): " + ", ".join(removed) + "\n\n"
        for line in removed:
            del previous[line]
    return note


def board_changes(
    full: str,
    focused: str,
    allow: Any,
    scope: str,
    seen: dict[str, Any],
    *,
    digest_fn: Any,
    board_name_fn: Any,
) -> str:
    """Compute the incremental BOARD update note and update `seen` in place."""
    lines = full.splitlines()
    finished = next((int(m[1]) for line in lines if (m := re.fullmatch(r"\((\d+) more finished\)", line))), 0)
    digest = digest_fn(full)
    scanned = getattr(allow, "scanned", None)
    initial = seen["board"] is None
    previous = seen["lines"]
    shown = [line for line in focused.splitlines() if board_name_fn(line)]
    body = focused if initial else "\n".join(line for line in shown if previous.get(line) != digest_fn(line))
    note = head_notice(allow, seen)
    if body:
        observed = getattr(allow, "observed", None)
        note += f"{board_header(seen, digest, scanned, scope, initial, observed)}\n{body}\n\n"
        seen["scanned"] = scanned
    if not initial and seen.get("finished", 0) != finished:
        note += f"BOARD update: {finished} more finished\n\n"
    if previous or not initial:
        current = {line for line in lines if BOARD_ROW_RE.match(line)}
        note += reconcile_board_lines(previous, current, focused, shown, digest_fn=digest_fn)
        if focused and not current and not initial and seen["board"] != digest:
            note += f"BOARD update: {focused}\n\n"
    previous.update((line, digest_fn(line)) for line in shown)
    seen.update(board=digest, finished=finished)
    return note


def turn_diag_kind(
    text: str | None,
    *,
    compact: bool = False,
    approve_ids: Any = (),
    turn_markers: dict[str, str] | None = None,
    carry_on_marker: str = "",
) -> str:
    """Return `chat_turn`'s `turn_kind` token without leaking any free text."""
    if compact:
        return "compact"
    if approve_ids:
        return "approval"
    head = (text or "").lstrip()[:200]
    asks = next((k for marker, k in (turn_markers or {}).items() if marker in head), None)
    return asks or ("carry-on" if carry_on_marker and carry_on_marker in (text or "") else "typed")


def tokens_from_norm(norm: Any) -> dict[str, Any]:
    """Extract diagnostic token counts and cost in cents from a `Norm` instance."""
    if norm is None:
        return {}

    def _num(x: Any) -> int | float:
        return x if isinstance(x, int | float) and not isinstance(x, bool) else 0

    out = _num(norm.tout) or _num(norm.out) + _num(norm.msg_out)
    return {
        "in_tokens": _num(norm.tin) or None,
        "out_tokens": out or None,
        "cost_cents": _num(norm.cost) * 100 or None,
    }


__all__ = [
    "BOARD_ROW_RE",
    "board_changes",
    "board_header",
    "board_prefix",
    "by_workspace",
    "format_scan_time",
    "head_notice",
    "reconcile_board_lines",
    "tokens_from_norm",
    "turn_diag_kind",
]
