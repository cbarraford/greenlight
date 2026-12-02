#!/usr/bin/env python3
"""Safely close superseded, long-idle, or orphaned Greenlight agent tmux sessions.

    session_reaper.py scan [--json]    # dry-run: show candidate and kept sessions, change nothing
    session_reaper.py apply [--json]   # close candidate sessions after fresh TOCTOU safety re-checks

Only touches Greenlight-launched detached single-pane sessions (`mc-<8hex>`, attached == 0,
windows == 1, panes == 1). Never closes user-opened Basement tabs (`mc-<base36>`), attached
sessions, multi-pane sessions, or any session that is:
  - working (OSC 7501 working, spinner/busy screen, non-finished state, or recent activity/transcript),
  - running background tasks (live non-helper child process, reparented TTY/session peer, listening
    TCP socket, or background-task footer on screen), or
  - waiting on a question (permission/approval prompt, unsent draft, trailing question or confirmation
    request, or an open workspace inbox question / owner=me row).

Opt-in for automatic cleanup runs via config.json:
    "orchestrator": {"reap_sessions": true}
    # or {"enabled": true, "superseded_minutes": 15, "idle_minutes": 240, "orphan_minutes": 15}

Stdlib only. Never deletes transcripts or pane logs so resume and history stay intact.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade  # noqa: E402
import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import diag  # noqa: E402
import external  # noqa: E402
import greenlight  # noqa: E402
import osc  # noqa: E402
import pane_log  # noqa: E402

LAUNCHED_SESSION_RE = re.compile(r"^mc-[0-9a-f]{8}\Z")
VERSION_CMD_RE = re.compile(r"^\d+\.\d+\.\d+\Z")
SS_PID_RE = re.compile(r"pid=(\d+)")
DEFAULT_THRESHOLDS = {"superseded_minutes": 15.0, "idle_minutes": 240.0, "orphan_minutes": 15.0}
TRANSCRIPTS = ("claude", "codex", "agy")
IDLE_HELPER_COMMS = frozenset({"codex-code-mode"})
MCP_LAUNCHERS = frozenset({"node", "bun", "deno", "python", "python3", "npx", "uvx"})
TEST_RUNNERS = frozenset({"pytest", "unittest", "go", "cargo", "npm", "pnpm", "yarn", "jest", "vitest", "grep", "rg"})
BG_TASK_RE = re.compile(
    r"\b\d+\s+(?:background\s+tasks?|local\s+agents?|running\s+agents?|active\s+agents?|"
    r"background\s+shells?|shells?\s+running|subagents?)\b|"
    r"\b(?:running\s+in\s+background|background\s+task\s+running|tasks?\s+in\s+progress)\b",
    re.I,
)
CONFIRM_RE = re.compile(
    r"\b(?:let me know|please confirm|confirm how you(?:'d| would)?\s+(?:like|want)|"
    r"would you like|do you want|how (?:would|do) you want to proceed|"
    r"waiting (?:on|for) (?:your|you)|tell me (?:how|whether|which|what)|"
    r"before (?:i |we )?proceed|your call|which option|choose an option|reply with)\b",
    re.I,
)
BORDER_RE = re.compile(r"^[│┃|\s─━═\-–—╭╮╰╯]+$")
STATUS_BAR_RE = re.compile(r"^\[.+\]|^[\s•·|─━]+$|\? for shortcuts|esc to |shift\+tab|ctrl\+|auto-?accept|bypass permissions", re.I)
SEP = ade_basement.SEP
_UNSET_LISTENERS: Any = object()


def _to_int(s: str) -> int:
    return int(s) if s.isdigit() else 0


def _pos_mins(val: Any, default: float | None) -> float | None:
    if val is None or val is False:
        return None
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
        return float(val)
    return None


def opts(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse orchestrator.reap_sessions config. Opt-in for automatic apply; defaults fill thresholds for scan."""
    cfg = greenlight.CONFIG if config is None else config
    raw = (cfg.get("orchestrator") or {}).get("reap_sessions") if isinstance(cfg, dict) else None
    out: dict[str, Any] = {"enabled": False, **DEFAULT_THRESHOLDS}
    if raw is True:
        out["enabled"] = True
        return out
    if isinstance(raw, dict):
        out["enabled"] = bool(raw.get("enabled", True))
        for k, default in DEFAULT_THRESHOLDS.items():
            if k in raw:
                out[k] = _pos_mins(raw[k], default)
    return out


def is_trashed_cwd(cwd: str) -> bool:
    """True when a pane's working directory was moved into Worktrunk's trash."""
    return bool(cwd) and "/.git/wt/trash/" in (cwd.rstrip("/") + "/")


def deleted_cwd(cwd: str) -> bool:
    """True when a pane's working directory was unlinked or moved into Worktrunk's trash."""
    return bool(cwd) and (cwd.endswith(" (deleted)") or is_trashed_cwd(cwd))


def _clean_cwd_for_owner(cwd: str) -> str:
    """Strip a trailing ' (deleted)' suffix so a deleted subdir inside a live worktree still resolves its owner."""
    return cwd[: -len(" (deleted)")] if cwd.endswith(" (deleted)") else cwd


def list_panes() -> list[dict[str, Any]]:
    """Every non-warm Basement tmux pane with session attachment, window/pane counts, PID, and creation time."""
    fmt = SEP.join((
        "#{pane_id}", "#{session_name}", "#{pane_current_path}",
        "#{window_activity}", "#{pane_current_command}", "#{pane_pid}",
        "#{session_attached}", "#{session_windows}", "#{window_panes}",
        "#{pane_dead}", "#{session_created}", "#{pane_title}",
    ))
    out: list[dict[str, Any]] = []
    for line in ade_basement.tmux("list-panes", "-a", "-F", fmt).splitlines():
        parts = line.split(SEP, 11)
        if len(parts) != 12 or parts[1].startswith("gl-warm-"):
            continue
        out.append({
            "handle": parts[0], "session": parts[1], "cwd": parts[2], "title": parts[11],
            "at": _to_int(parts[3]), "cmd": parts[4], "pid": _to_int(parts[5]),
            "attached": _to_int(parts[6]), "windows": _to_int(parts[7]), "panes": _to_int(parts[8]),
            "dead": _to_int(parts[9]), "created": _to_int(parts[10]),
        })
    return out


def _read_procs_linux() -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            rp = stat.rindex(")")
            comm = stat[stat.index("(") + 1 : rp]
            fields = stat[rp + 2 :].split()
            state, ppid = fields[0], int(fields[1])
            sid = int(fields[3]) if len(fields) > 3 else 0
            tty_nr = int(fields[4]) if len(fields) > 4 else 0
            raw = (entry / "cmdline").read_bytes().split(b"\0")
            argv = [a.decode(errors="replace") for a in raw if a]
        except (OSError, ValueError, IndexError):
            continue
        out[int(entry.name)] = {
            "ppid": ppid, "sid": sid, "tty": f"tty:{tty_nr}" if tty_nr else None,
            "state": state, "comm": comm, "argv": argv,
        }
    return out


def _read_procs_ps() -> dict[int, dict[str, Any]]:
    args_p = subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True, errors="replace", timeout=10)
    if args_p.returncode:
        raise OSError(f"ps args exited {args_p.returncode}")
    args_map: dict[int, str] = {}
    for line in args_p.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            args_map[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    p = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,stat=,tty=,comm="], capture_output=True, text=True, errors="replace", timeout=10)
    if p.returncode:
        raise OSError(f"ps stat exited {p.returncode}")
    out: dict[int, dict[str, Any]] = {}
    for line in p.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
            pid = int(parts[0])
            full_comm = parts[4].strip()
            comm = os.path.basename(full_comm)
            raw_args = args_map.get(pid, "")
            rest = raw_args[len(full_comm) :] if full_comm and raw_args.startswith(full_comm) else " ".join(raw_args.split()[1:])
            argv = [full_comm, *rest.split()] if full_comm else raw_args.split()
            tty_raw = parts[3].strip()
            tty = None if tty_raw in ("", "?", "??", "-") else tty_raw
            out[pid] = {"ppid": int(parts[1]), "sid": 0, "tty": tty, "state": parts[2], "comm": comm, "argv": argv}
    return out


def read_procs() -> dict[int, dict[str, Any]]:
    """Return {pid: {ppid, sid, tty, state, comm, argv}} from /proc (Linux) or ps (macOS). Raises on failure."""
    if platform.system() != "Darwin" and Path("/proc").is_dir():
        return _read_procs_linux()
    return _read_procs_ps()


def _listening_pids_ss() -> set[int] | None:
    try:
        p = subprocess.run(["ss", "-tlnp"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return {int(m.group(1)) for m in SS_PID_RE.finditer(p.stdout)}


def listening_pids() -> set[int] | None:
    """PIDs holding a listening TCP socket (`lsof -b -w`, Linux `ss` fallback), or None if unavailable."""
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
    try:
        p = subprocess.run([lsof, "-b", "-w", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fp"], capture_output=True, text=True, timeout=10)
        if p.returncode in (0, 1):  # lsof exits 1 when no matching sockets exist
            return {int(line[1:]) for line in p.stdout.splitlines() if line.startswith("p") and line[1:].isdigit()}
    except (OSError, subprocess.SubprocessError):
        pass
    return _listening_pids_ss() if platform.system() != "Darwin" else None


def _is_zombie(info: dict[str, Any]) -> bool:
    return str(info.get("state") or "").startswith("Z")


def _agent_kind_of_proc(info: dict[str, Any]) -> str | None:
    argv = info.get("argv") or []
    comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
    if VERSION_CMD_RE.fullmatch(comm):
        return "claude"
    if comm in external.AGENTS:
        return comm
    if comm in external.ALIASES:
        return external.ALIASES[comm]
    return external.agent_of(argv)


def _is_agent_proc(info: dict[str, Any], kind: str | None) -> bool:
    detected = _agent_kind_of_proc(info)
    return bool(detected and (kind is None or detected == kind))


def _is_mcp_token(tok: str) -> bool:
    low = tok.lower()
    if low.startswith("@modelcontextprotocol/"):
        return True
    base = os.path.basename(low).removesuffix(".js").removesuffix(".mjs").removesuffix(".py")
    return "mcp-server" in base or "mcp_server" in base


def _is_mcp_server(info: dict[str, Any]) -> bool:
    argv = [str(a) for a in info.get("argv") or []]
    if not argv:
        return False
    exe = os.path.basename(argv[0]).lower()
    if _is_mcp_token(exe):
        return True
    if exe in MCP_LAUNCHERS:
        for i, arg in enumerate(argv[1:8], start=1):
            if arg in ("-m", "--module") and i + 1 < len(argv):
                mod = argv[i + 1].lower()
                return mod not in TEST_RUNNERS and _is_mcp_token(mod)
            if arg.startswith("-"):
                continue
            return _is_mcp_token(arg)
        return False
    if exe in TEST_RUNNERS:
        return False
    words = [w.lower() for w in argv[1:6] if not w.startswith("-")]
    return words[:2] == ["mcp", "serve"]


def _is_idle_helper(pid: int, procs: dict[int, dict[str, Any]], children: dict[int, list[int]]) -> bool:
    live_kids = [c for c in children.get(pid, ()) if c in procs and not _is_zombie(procs[c])]
    if live_kids:
        return False
    info = procs[pid]
    comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
    return osc.is_bare_shell(comm) or comm in IDLE_HELPER_COMMS or _is_mcp_server(info)


def _all_live_descendants(root_pid: int, procs: dict[int, dict[str, Any]], children: dict[int, list[int]]) -> set[int]:
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in procs or _is_zombie(procs[cur]):
            continue
        seen.add(cur)
        stack.extend(children.get(cur, ()))
    return seen


def _children_map(procs: dict[int, dict[str, Any]]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid, info in procs.items():
        children.setdefault(int(info.get("ppid") or 0), []).append(pid)
    return children


def _infer_agent_kind(pane_pid: int, procs: dict[int, dict[str, Any]] | None) -> str | None:
    """Walk single-child wrapper shells from `pane_pid` and return the live agent kind if present, else None."""
    if not pane_pid or not procs or pane_pid not in procs or _is_zombie(procs[pane_pid]):
        return None
    children = _children_map(procs)
    cur = pane_pid
    visited = {cur}
    while True:
        if detected := _agent_kind_of_proc(procs[cur]):
            return detected
        comm = os.path.basename(str(procs[cur].get("comm") or "")).lstrip("-").lower()
        if not osc.is_bare_shell(comm):
            return None
        live_kids = [c for c in children.get(cur, ()) if c in procs and not _is_zombie(procs[c]) and c not in visited]
        if len(live_kids) != 1:
            return None
        nxt = live_kids[0]
        visited.add(nxt)
        cur = nxt


def _walk_to_agent_proc(
    pane_pid: int,
    kind: str | None,
    procs: dict[int, dict[str, Any]],
    children: dict[int, list[int]],
    listeners: Any,
) -> tuple[int | None, set[int], str]:
    """Walk single-child wrapper shells to the agent PID; return (agent_pid_or_None, visited, block_reason)."""
    cur = pane_pid
    visited = {cur}
    while not _is_agent_proc(procs[cur], kind):
        cur_comm = os.path.basename(str(procs[cur].get("comm") or "")).lstrip("-").lower()
        if not osc.is_bare_shell(cur_comm):
            return None, visited, f"background process running ({cur_comm or cur})"
        live_kids = [c for c in children.get(cur, ()) if c in procs and not _is_zombie(procs[c]) and c not in visited]
        if not live_kids:
            if kind is not None:
                return None, visited, "agent process not found under pane"
            if listeners is not _UNSET_LISTENERS and listeners and (visited & listeners):
                return None, visited, "listening network port"
            return None, visited, ""
        if len(live_kids) > 1:
            return None, visited, "multiple processes running in pane"
        nxt = live_kids[0]
        visited.add(nxt)
        cur = nxt
    return cur, visited, ""


def _session_peers(pane_pid: int, desc: set[int], procs: dict[int, dict[str, Any]]) -> list[int]:
    """Live non-zombie processes reparented outside `desc` that still share `pane_pid`'s tmux session or controlling TTY."""
    root = procs[pane_pid]
    pane_sid = int(root.get("sid") or 0)
    pane_tty = root.get("tty")
    if not pane_sid and not pane_tty:
        return []
    out: list[int] = []
    for pid, info in procs.items():
        if pid in desc or _is_zombie(info):
            continue
        if (pane_sid > 0 and pane_sid == pane_pid and int(info.get("sid") or 0) == pane_sid) or (
            pane_tty and info.get("tty") == pane_tty
        ):
            out.append(pid)
    return out


def _check_peers(
    peers: list[int],
    procs: dict[int, dict[str, Any]],
    children: dict[int, list[int]],
    listeners: Any,
) -> str:
    """Return block reason if any reparented TTY/session peer is non-helper or listening on TCP, else ''."""
    if not peers:
        return ""
    if listeners is None:
        return "listening ports unavailable"
    if listeners is not _UNSET_LISTENERS and listeners and (set(peers) & listeners):
        return "listening network port"
    for peer in peers:
        if not _is_idle_helper(peer, procs, children):
            comm = os.path.basename(str(procs[peer].get("comm") or "")).lstrip("-").lower()
            return f"background process running ({comm or peer})"
    return ""


def has_background_tasks(
    pane_pid: int,
    kind: str | None,
    *,
    procs: dict[int, dict[str, Any]] | None = None,
    listeners: Any = _UNSET_LISTENERS,
) -> tuple[bool, str]:
    """True when `pane_pid` has any running non-helper background child, TTY/session peer, or listening TCP socket. Fails closed."""
    if not pane_pid:
        return True, "missing pane pid"
    if procs is None:
        try:
            procs = read_procs()
        except OSError:
            return True, "process table unavailable"
    if pane_pid not in procs:
        return True, "pane pid not in process table"
    children = _children_map(procs)
    cur, visited, block_why = _walk_to_agent_proc(pane_pid, kind, procs, children, listeners)
    if cur is None:
        if block_why:
            return True, block_why
        peer_why = _check_peers(_session_peers(pane_pid, visited, procs), procs, children, listeners)
        return (bool(peer_why), peer_why)

    desc = _all_live_descendants(pane_pid, procs, children)
    if peer_why := _check_peers(_session_peers(pane_pid, desc, procs), procs, children, listeners):
        return True, peer_why

    extra = desc - visited
    if listeners is None and extra:
        return True, "listening ports unavailable"
    if listeners is not _UNSET_LISTENERS and listeners and (extra & listeners):
        return True, "listening network port"

    for kid in [c for c in children.get(cur, ()) if c in procs and not _is_zombie(procs[c])]:
        if not _is_idle_helper(kid, procs, children):
            comm = os.path.basename(str(procs[kid].get("comm") or "")).lstrip("-").lower()
            return True, f"background process running ({comm or kid})"
    return False, ""


def _screen_has_background_task(plain_lines: list[str]) -> bool:
    tail = [x.strip() for x in plain_lines if x.strip()][-15:]
    return any(BG_TASK_RE.search(x) or ade_common.BUSY_RE.search(x) for x in tail)


def _is_footer_line(line: str) -> bool:
    t = line.strip()
    return not t or bool(BORDER_RE.fullmatch(t)) or bool(STATUS_BAR_RE.search(t))


def _prompt_index(nonblank: list[str], kind: str | None) -> int:
    """Index of the empty composer prompt near the bottom of `nonblank` (allowing harness status bars below), else -1."""
    if not nonblank:
        return -1
    floor = max(0, len(nonblank) - 6)
    for i in range(len(nonblank) - 1, floor - 1, -1):
        line = nonblank[i]
        is_prompt = (line.strip() == "┃" and kind == "opencode") or ade_common._empty_prompt(line)
        if is_prompt and all(_is_footer_line(x) for x in nonblank[i + 1 :]):
            return i
    return -1


def _looks_like_question(nonblank: list[str], prompt_idx: int) -> bool:
    """True when the agent's final paragraph above its idle prompt asks the user a question or for confirmation."""
    above = [x.strip() for x in nonblank[:prompt_idx] if x.strip() and not BORDER_RE.fullmatch(x.strip())]
    if not above:
        return False
    paragraph = above[-6:]
    if paragraph[-1].endswith("?"):
        return True
    return bool(CONFIRM_RE.search(" ".join(paragraph)))


def screen_safe_to_close(
    handle: str,
    title: str,
    cmd: str,
    kind: str | None,
    *,
    allow_shell: bool = False,
) -> tuple[bool, str]:
    """Capture `handle` freshly and verify the pane is genuinely idle (never working, waiting, or holding a draft)."""
    _ = cmd
    try:
        raw_lines = ade_basement.tmux("capture-pane", "-p", "-e", "-t", handle, "-S", "-80").splitlines()
    except Exception:  # noqa: BLE001 - fail closed when screen cannot be captured
        return False, "screen unreadable"
    screen_lines = [ade_common.screen_line(x) for x in raw_lines]
    plain_lines = [ade_common.plain(x) for x in raw_lines]
    nonblank_plain = [x for x in plain_lines if x.strip()]
    no_ghost_lines = [ade_common.plain(x, ghost=False) for x in raw_lines]
    if ade_common.prompt_ask(plain_lines):
        return False, "waiting on prompt"
    if ade_common.draft(no_ghost_lines):
        return False, "unsent draft"
    if _screen_has_background_task(plain_lines):
        return False, "background task or spinner on screen"
    if not kind:
        return (True, "") if allow_shell else (False, "not an agent pane")
    if ade_basement.state(title, nonblank_plain, kind, _ask_checked=True) != "done":
        return False, "agent state not done"
    seen = ade_common.screen_state(screen_lines, _ask_checked=True)
    if seen.get("state") != "finished":
        return False, f"screen state is {seen.get('state')}"
    nonblank = [x for x in screen_lines if x.strip()]
    p_idx = _prompt_index(nonblank, kind)
    if p_idx < 0:
        return False, "no idle prompt at bottom of screen"
    if _looks_like_question(nonblank, p_idx):
        return False, "waiting on question"
    return True, ""


def _last_turn_ms(path: str) -> float | None:
    import cleanup  # noqa: PLC0415 - avoids circular import when cleanup invokes session_reaper
    return cleanup.last_turn_ms(path)


def _log_ref_ms(summary: dict[str, Any]) -> int | None:
    """Best activity timestamp from pane_log summary without ever trusting keepalive freshness or session birth time."""
    if summary["vis_ts"] is not None:
        return int(summary["vis_ts"])
    if summary["non_ka_ts"] is not None:
        return int(summary["non_ka_ts"])
    if summary["has_log"] and summary["earliest_ts"] is not None:
        return int(summary["earliest_ts"])
    return None


def _idle_age_minutes(
    pane: dict[str, Any],
    kind: str | None,
    owner: str | None,
    category: str,
    now_ms: float,
    log_dir: Path | None = None,
) -> tuple[float | None, str]:
    """(idle minutes, '') or (None, fail-closed reason). Immune to idle escape-sequence keepalives."""
    summary: dict[str, Any] = {"vis_ts": None, "non_ka_ts": None, "earliest_ts": None, "has_log": False}
    with contextlib.suppress(ValueError):
        summary = pane_log.log_activity_summary(pane["session"], log_dir=log_dir)
    log_ref = _log_ref_ms(summary)
    at_ms = pane["at"] * 1000 if pane.get("at") else None

    if category == "orphan":
        ref_ms = log_ref if summary["has_log"] else at_ms
        if ref_ms is None:
            return None, "unknown orphan activity time"
        return max(0.0, (now_ms - ref_ms) / 60_000), ""

    if category == "superseded":
        # Per-session visible output isolates this old session from a busy sibling's workspace transcript writes.
        if summary["vis_ts"] is not None:
            return max(0.0, (now_ms - summary["vis_ts"]) / 60_000), ""
        turn_ms = _last_turn_ms(owner) if owner and kind in TRANSCRIPTS else None
        if log_ref is not None:
            # Keepalive-only / non-visible log: bound by earliest recorded chunk (or non-keepalive chunk) and workspace turn_ms.
            ref_ms = max(log_ref, turn_ms) if turn_ms is not None else log_ref
            return max(0.0, (now_ms - ref_ms) / 60_000), ""
        if turn_ms is not None:
            return max(0.0, (now_ms - turn_ms) / 60_000), ""
        if at_ms is not None:
            return max(0.0, (now_ms - at_ms) / 60_000), ""
        return None, "unknown superseded idle time"

    # category == "idle"
    turn_ms = _last_turn_ms(owner) if owner and kind in TRANSCRIPTS else None
    if kind in TRANSCRIPTS:
        if turn_ms is None and log_ref is None:
            return None, "no transcript or pane log to verify idle age"
        latest = max(t for t in (turn_ms, log_ref) if t is not None)
        return max(0.0, (now_ms - latest) / 60_000), ""
    ref_ms = log_ref if summary["has_log"] else at_ms
    if ref_ms is None:
        return None, "unknown terminal activity time"
    return max(0.0, (now_ms - ref_ms) / 60_000), ""


def _workspace_blocks(
    owner: str | None,
    pane: dict[str, Any],
    last_rows: dict[str, dict[str, Any]],
    open_pings: dict[str, Any],
    superseded: bool,
) -> str | None:
    if not owner:
        return None
    norm = os.path.normpath(owner)
    row = last_rows.get(norm) or last_rows.get(os.path.realpath(norm))
    if not row:
        return None
    ag = row.get("agent") or {}
    refs_pane = ag.get("terminal") == pane["handle"] or ag.get("pane_key") == f"basement:{pane['handle']}"
    if (row.get("next") or {}).get("owner") == "me" and (refs_pane or not superseded):
        return "workspace waiting on user"
    if not open_pings:
        return None
    rid, card = row.get("id") or "", row.get("card") or ""
    prefixes = (f"@stuck:{card}:", f"@rereview:{card}:", f"@drift:{card}:", f"@watchdog:{card}:") if card else ()
    has_ping = (
        (rid and (rid in open_pings or f"@watchdog:{rid}" in open_pings))
        or (card and f"@watchdog:{card}" in open_pings)
        or any(k.startswith(prefixes) for k in open_pings)
    )
    if has_ping and (refs_pane or not superseded):
        return "open inbox question"
    return None


def _pane_rank(pane: dict[str, Any]) -> tuple[int, int]:
    h = pane.get("handle") or ""
    num = int(h[1:]) if h.startswith("%") and h[1:].isdigit() else 0
    return (int(pane.get("created") or 0), num)


def _primary_session(
    owner: str,
    agent_panes_in_ws: list[dict[str, Any]],
    last_recs: dict[str, Any],
) -> str | None:
    """Pick the single canonical (non-superseded) agent session for `owner` so a workspace never marks every session superseded."""
    if not agent_panes_in_ws:
        return None
    if len(agent_panes_in_ws) == 1:
        return str(agent_panes_in_ws[0]["session"])
    newest = max(agent_panes_in_ws, key=_pane_rank)
    rec = last_recs.get(os.path.normpath(owner)) or last_recs.get(os.path.realpath(owner))
    rec_sess = rec.get("session") if isinstance(rec, dict) else None
    rec_used = int(rec.get("used") or 0) if isinstance(rec, dict) else 0
    if rec_sess and any(p["session"] == rec_sess for p in agent_panes_in_ws):
        if rec_used >= int(newest.get("created") or 0) * 1000:
            return str(rec_sess)
    return str(newest["session"])


def _is_superseded(
    pane: dict[str, Any],
    owner: str,
    agent_panes_in_ws: list[dict[str, Any]],
    last_recs: dict[str, Any],
) -> bool:
    primary = _primary_session(owner, agent_panes_in_ws, last_recs)
    return bool(primary and pane["session"] != primary)


def _load_last_rows() -> dict[str, dict[str, Any]]:
    try:
        rows = json.loads((greenlight.STATE / "last.json").read_text()).get("rows") or []
    except (OSError, ValueError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("path"):
            np = os.path.normpath(r["path"])
            out[np] = r
            rp = os.path.realpath(np)
            if rp != np:
                out.setdefault(rp, r)
    return out


def _workspace_paths(all_panes: list[dict[str, Any]]) -> list[str]:
    repos = dict.fromkeys([
        *ade_basement.saved(),
        *(ade_common.git_info(p["cwd"])["repoId"] for p in all_panes if p.get("cwd") and not deleted_cwd(p["cwd"]) and os.path.isdir(p["cwd"])),
    ])
    paths = [
        line[9:]
        for repo in filter(None, repos)
        for line in ade_common.git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ") and not ade_basement.agent_worktree(line[9:])
    ]
    return list(dict.fromkeys(paths))


def _detect_pane_kind(
    pane: dict[str, Any],
    owner: str | None,
    recs: dict[str, Any],
    osc_states: dict[str, dict[str, Any]],
    procs: dict[int, dict[str, Any]] | None,
    now_ms: float,
) -> str | None:
    """Resolve a pane's live agent harness via tmux metadata, live process tree, or OSC 7501 app."""
    if pane.get("dead"):
        return None
    kind = ade_basement._pane_kind(pane, owner, recs, int(now_ms))
    if kind:
        return kind
    if inferred := _infer_agent_kind(pane.get("pid", 0), procs):
        return inferred
    _, osc_app, _ = ade_basement._osc_status_for(pane["session"], osc_states, cmd=pane.get("cmd", ""))
    return str(osc_app) if osc_app else None


def _is_live_agent_pane(
    pane: dict[str, Any],
    kind: str | None,
    procs: dict[int, dict[str, Any]] | None,
) -> bool:
    """True when `pane` is not dead and (when `procs` is available) actually has a live agent process under its PID."""
    if not kind or pane.get("dead"):
        return False
    if procs is None:
        return True
    return _infer_agent_kind(pane.get("pid", 0), procs) is not None


def _pane_category(
    pane: dict[str, Any],
    owner: str | None,
    kind: str | None,
    superseded: bool,
    cfg: dict[str, Any],
) -> tuple[str | None, float | None, str]:
    """Return (category, threshold_minutes, skip_reason) for a pane's basic eligibility."""
    if not LAUNCHED_SESSION_RE.fullmatch(pane["session"]):
        return None, None, "not a Greenlight-launched session"
    if pane.get("attached"):
        return None, None, "session is attached"
    if pane.get("windows") != 1 or pane.get("panes") != 1:
        return None, None, "multi-window or multi-pane session"
    if pane.get("dead"):
        return None, None, "pane is dead"
    cwd = pane.get("cwd") or ""
    orphan = is_trashed_cwd(cwd) or (
        (not owner or not os.path.isdir(owner)) and (deleted_cwd(cwd) or (bool(cwd) and not os.path.isdir(cwd)))
    )
    if orphan:
        category = "orphan"
        threshold = cfg.get("orphan_minutes")
    else:
        if not owner or not kind:
            return None, None, "not an agent pane in a known worktree"
        category = "superseded" if superseded else "idle"
        threshold = cfg.get("superseded_minutes" if superseded else "idle_minutes")
    if not threshold:
        return category, None, f"{category} reaping disabled"
    return category, float(threshold), ""


def evaluate_pane(
    pane: dict[str, Any],
    *,
    owner: str | None,
    kind: str | None,
    superseded: bool,
    cfg: dict[str, Any],
    osc_states: dict[str, dict[str, Any]],
    procs: dict[int, dict[str, Any]] | None,
    listeners: Any,
    last_rows: dict[str, dict[str, Any]],
    open_pings: dict[str, Any],
    now_ms: float,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate one tmux pane for safe reaping. Returns structured row with verdict in ('candidate', 'keep')."""
    base = {
        "session": pane["session"], "handle": pane["handle"], "pid": pane["pid"],
        "cwd": pane["cwd"], "owner": owner, "harness": kind, "category": None,
        "verdict": "keep", "reason": "", "idle_mins": None,
    }
    category, threshold, skip_why = _pane_category(pane, owner, kind, superseded, cfg)
    base["category"] = category
    if skip_why or category is None or threshold is None:
        return {**base, "reason": skip_why}

    osc_st, _, _ = ade_basement._osc_status_for(
        pane["session"], osc_states, cmd="" if kind else pane.get("cmd", ""), detected_agent=kind
    )
    if osc_st in ("working", "waiting"):
        return {**base, "reason": f"OSC status is {osc_st}"}

    idle_mins, age_err = _idle_age_minutes(pane, kind, owner, category, now_ms, log_dir=log_dir)
    if idle_mins is None:
        return {**base, "reason": age_err}
    base["idle_mins"] = round(idle_mins, 1)
    if idle_mins < threshold:
        return {**base, "reason": f"idle {idle_mins:.0f}m < {threshold:.0f}m ({category})"}

    orphan = category == "orphan"
    if not orphan and (why := _workspace_blocks(owner, pane, last_rows, open_pings, superseded)):
        return {**base, "reason": why}

    has_bg, bg_why = has_background_tasks(pane["pid"], kind, procs=procs, listeners=listeners)
    if has_bg:
        return {**base, "reason": bg_why}

    ok_screen, screen_why = screen_safe_to_close(
        pane["handle"], pane["title"], pane.get("cmd", ""), kind, allow_shell=orphan and not kind
    )
    if not ok_screen:
        return {**base, "reason": screen_why}

    return {**base, "verdict": "candidate", "reason": f"{category} session idle {idle_mins:.0f}m"}


def scan(
    cfg: dict[str, Any] | None = None,
    *,
    now_ms: float | None = None,
    log_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect all Basement tmux panes and return candidate/keep rows without modifying anything."""
    conf = opts() if cfg is None else cfg
    now = time.time() * 1000 if now_ms is None else float(now_ms)
    all_panes = list_panes()
    if not all_panes:
        return []
    paths = _workspace_paths(all_panes)
    pm = ade_basement._path_map(paths)
    recs = ade_basement._load_recs()
    osc_states = osc.load_all_states(Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME))
    last_rows = _load_last_rows()
    open_pings = greenlight.pinged()
    try:
        procs: dict[int, dict[str, Any]] | None = read_procs()
    except OSError:
        procs = None
    listeners = listening_pids()

    owners: dict[str, str | None] = {}
    kinds: dict[str, str | None] = {}
    ws_agents: dict[str, list[dict[str, Any]]] = {}
    for p in all_panes:
        cwd = p.get("cwd") or ""
        own = None if is_trashed_cwd(cwd) else ade_basement._owner_of(_clean_cwd_for_owner(cwd), pm)
        kind = _detect_pane_kind(p, own, recs, osc_states, procs, now)
        owners[p["handle"]] = own
        kinds[p["handle"]] = kind
        if own and LAUNCHED_SESSION_RE.fullmatch(p["session"]) and _is_live_agent_pane(p, kind, procs):
            ws_agents.setdefault(own, []).append(p)

    primary_by_ws = {own: _primary_session(own, group, recs) for own, group in ws_agents.items()}
    rows = []
    for p in all_panes:
        own = owners[p["handle"]]
        kind = kinds[p["handle"]]
        primary = primary_by_ws.get(own) if own else None
        superseded = bool(own and kind and primary and p["session"] != primary)
        rows.append(evaluate_pane(
            p, owner=own, kind=kind, superseded=superseded, cfg=conf,
            osc_states=osc_states, procs=procs, listeners=listeners,
            last_rows=last_rows, open_pings=open_pings, now_ms=now, log_dir=log_dir,
        ))
    return rows


def _has_live_agent_sibling(
    row: dict[str, Any],
    live_panes: list[dict[str, Any]],
    procs: dict[int, dict[str, Any]] | None,
    osc_states: dict[str, dict[str, Any]],
) -> bool:
    """Confirm at least one live Greenlight-launched agent sibling still owns `row['owner']`."""
    owner = row.get("owner")
    if not owner:
        return False
    pm = ade_basement._path_map(list(dict.fromkeys([owner, *_workspace_paths(live_panes)])))
    recs = ade_basement._load_recs()
    now_ms = time.time() * 1000
    owner_norm, owner_real = os.path.normpath(owner), os.path.realpath(owner)
    for p in live_panes:
        if p["session"] == row["session"] or p.get("dead") or not LAUNCHED_SESSION_RE.fullmatch(p["session"]):
            continue
        cwd = p.get("cwd") or ""
        if is_trashed_cwd(cwd):
            continue
        p_own = ade_basement._owner_of(_clean_cwd_for_owner(cwd), pm)
        if not p_own or (os.path.normpath(p_own) != owner_norm and os.path.realpath(p_own) != owner_real):
            continue
        p_kind = _detect_pane_kind(p, p_own, recs, osc_states, procs, now_ms)
        if _is_live_agent_pane(p, p_kind, procs):
            return True
    return False


def _activity_advanced(
    row: dict[str, Any],
    live: dict[str, Any],
    log_dir: Path | None,
    scan_now_ms: float | None,
) -> str | None:
    if scan_now_ms is None:
        return None
    summary: dict[str, Any] = {"vis_ts": None, "non_ka_ts": None, "earliest_ts": None, "has_log": False}
    with contextlib.suppress(ValueError):
        summary = pane_log.log_activity_summary(live["session"], log_dir=log_dir)
    if (summary["vis_ts"] is not None and summary["vis_ts"] > scan_now_ms) or (
        summary["non_ka_ts"] is not None and summary["non_ka_ts"] > scan_now_ms
    ):
        return "new visible output appeared since scan"
    if not summary["has_log"] and live.get("at") and live["at"] * 1000 > scan_now_ms:
        return "terminal activity appeared since scan"
    if row.get("category") == "idle" and row.get("owner") and row.get("harness") in TRANSCRIPTS:
        turn_ms = _last_turn_ms(row["owner"])
        if turn_ms is not None and turn_ms > scan_now_ms:
            return "new transcript activity appeared since scan"
    return None


def _toctou_recheck(row: dict[str, Any], *, log_dir: Path | None = None, scan_now_ms: float | None = None) -> str | None:
    """Re-verify attachment, pane layout, sibling, workspace blocks, activity, OSC, process tree, and screen before kill."""
    live_panes = list_panes()
    live = next((p for p in live_panes if p["session"] == row["session"]), None)
    if live is None:
        return "session already exited"
    if live["handle"] != row["handle"] or live["pid"] != row.get("pid", live["pid"]) or live.get("dead"):
        return "pane changed since scan"
    if live.get("attached"):
        return "session became attached since scan"
    if live.get("windows") != 1 or live.get("panes") != 1:
        return "session gained windows/panes since scan"

    state_home = Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME)
    osc_states = osc.load_all_states(state_home)
    try:
        procs: dict[int, dict[str, Any]] | None = read_procs()
    except OSError:
        procs = None

    if row.get("category") == "superseded" and not _has_live_agent_sibling(row, live_panes, procs, osc_states):
        return "superseding sibling session exited since scan"
    if row.get("category") != "orphan":
        if blk := _workspace_blocks(row.get("owner"), live, _load_last_rows(), greenlight.pinged(), row.get("category") == "superseded"):
            return f"{blk} (recheck)"
    if adv := _activity_advanced(row, live, log_dir, scan_now_ms):
        return adv

    osc_st, _, _ = ade_basement._osc_status_for(
        live["session"], osc_states, cmd="" if row["harness"] else live.get("cmd", ""), detected_agent=row["harness"]
    )
    if osc_st in ("working", "waiting"):
        return f"OSC status became {osc_st} since scan"
    has_bg, bg_why = has_background_tasks(live["pid"], row["harness"], procs=procs, listeners=listening_pids())
    if has_bg:
        return f"{bg_why} (recheck)"
    ok_screen, screen_why = screen_safe_to_close(
        live["handle"], live["title"], live.get("cmd", ""), row["harness"],
        allow_shell=row["category"] == "orphan" and not row["harness"],
    )
    if not ok_screen:
        return f"{screen_why} (recheck)"
    return None


def _log_reap(row: dict[str, Any]) -> None:
    log_path = greenlight.STATE / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(log_path.parent, 0o700)
    entry = {
        "ts": int(time.time()),
        "reap_session": row["session"],
        "category": row["category"],
        "harness": row["harness"],
        "path": row["owner"] or row["cwd"],
        "reason": row["reason"],
        "closed": row.get("closed", False),
        **({"error": row["error"]} if row.get("error") else {}),
    }
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps(entry) + "\n")
    diag.event(
        "reap", did=row["category"], harness=row["harness"],
        ws_h=diag.h(row["owner"] or row["cwd"]), sess_h=diag.h(row["session"]),
        ok=row.get("closed", False),
        msg_class=diag.classify(str(row["error"])) if row.get("error") else None,
    )


def apply(
    cfg: dict[str, Any] | None = None,
    *,
    now_ms: float | None = None,
    log_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Close every candidate session after a fresh TOCTOU re-check; transcripts and pane logs are preserved."""
    lock_path = greenlight.STATE / "session_reaper.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        scan_now = time.time() * 1000 if now_ms is None else float(now_ms)
        rows = scan(cfg, now_ms=scan_now, log_dir=log_dir)
        state_home = Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME)
        for r in rows:
            if r["verdict"] != "candidate":
                continue
            try:
                if why := _toctou_recheck(r, log_dir=log_dir, scan_now_ms=scan_now):
                    raise RuntimeError(why)
                ade_basement.tmux("kill-session", "-t", f"={r['session']}")
                with contextlib.suppress(Exception):
                    osc.remove_session_state(r["session"], state_home)
                r["closed"] = True
            except Exception as e:  # noqa: BLE001
                r["closed"], r["error"] = False, str(e)[-300:]
            with contextlib.suppress(OSError):
                _log_reap(r)
        return rows


def count_if_enabled(config: dict[str, Any] | None = None) -> int:
    """Count closeable sessions when on the native backend and orchestrator.reap_sessions is enabled, else 0."""
    if not ade.is_native():
        return 0
    conf = opts(config)
    if not conf.get("enabled"):
        return 0
    return sum(r.get("verdict") == "candidate" for r in scan(conf))


def apply_if_enabled(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Run apply() only on the native backend when orchestrator.reap_sessions is enabled in config.json."""
    if not ade.is_native():
        return []
    conf = opts(config)
    if not conf.get("enabled"):
        return []
    return apply(conf)


def _cli_mins(ap: argparse.ArgumentParser, flag: str, val: float) -> float | None:
    if not math.isfinite(val) or val < 0:
        ap.error(f"{flag} must be a non-negative finite number (0 disables that category)")
    return float(val) if val > 0 else None


def main() -> None:
    ap = argparse.ArgumentParser(description="Scan or safely close superseded/idle/orphaned Greenlight agent sessions.")
    ap.add_argument("cmd", choices=["scan", "apply"])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--superseded-minutes", type=float, default=None, help="Minutes idle before reaping superseded sessions (0 disables)")
    ap.add_argument("--idle-minutes", type=float, default=None, help="Minutes idle before reaping sole open sessions (0 disables)")
    ap.add_argument("--orphan-minutes", type=float, default=None, help="Minutes idle before reaping orphaned sessions (0 disables)")
    a = ap.parse_args()

    conf = opts()
    if a.superseded_minutes is not None:
        conf["superseded_minutes"] = _cli_mins(ap, "--superseded-minutes", a.superseded_minutes)
    if a.idle_minutes is not None:
        conf["idle_minutes"] = _cli_mins(ap, "--idle-minutes", a.idle_minutes)
    if a.orphan_minutes is not None:
        conf["orphan_minutes"] = _cli_mins(ap, "--orphan-minutes", a.orphan_minutes)

    rows = apply(conf) if a.cmd == "apply" else scan(conf)
    if a.json:
        print(json.dumps(rows, indent=1))
        return
    for verdict in ("candidate", "keep"):
        group = [r for r in rows if r["verdict"] == verdict]
        if not group:
            continue
        title = ("CLOSED" if a.cmd == "apply" else "WOULD CLOSE") if verdict == "candidate" else "KEPT"
        print(f"\n## {title} ({len(group)})")
        for r in sorted(group, key=lambda x: x["session"]):
            mark = "" if verdict != "candidate" or a.cmd != "apply" else ("✓ " if r.get("closed") else "✗ ")
            err = f" — {r['error']}" if r.get("error") else ""
            print(f"- {mark}{r['session']} ({r['handle']}, {r['harness'] or 'shell'}) [{r['owner'] or r['cwd']}] — {r['reason']}{err}")


if __name__ == "__main__":
    diag.install("session_reaper")
    main()
