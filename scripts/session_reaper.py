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

Cleanup runs apply it by default (since 2026-12-07: ~110 forgotten sessions ran the tmux server out of open files).
Tune or turn it off in config.json:
    "orchestrator": {"reap_sessions": false}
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
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _gl import tmux_screen as _tmux_screen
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
IDLE_HELPER_COMMS = frozenset({"codex-code-mode", "codex-code-mode-host", "node_repl"})
MCP_LAUNCHERS = frozenset({"node", "bun", "deno", "python", "python3", "npx", "bunx", "uvx", "uv", "env"})
MCP_LAUNCHER_VAL_FLAGS = frozenset({"-r", "--require", "--import", "--loader", "-p", "--package", "--from", "-C", "--directory"})
MCP_LAUNCHER_SUBS = frozenset({"run", "x", "exec"})
MCP_NAME_RE = re.compile(r"^(?:.*[-_])?mcp[-_]server(?:[-_].*)?\Z")
INTERACTIVE_LONG_FLAGS = frozenset({"--login", "--interactive", "--norc", "--noprofile", "--noediting"})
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
TIMING_FOOTER_RE = re.compile(
    r"^(?:[✻✽✶✳✢·∗*●⏺]\s+\S+(?:\s+\S+){0,4}\s+for\s+\d+[smh]\b|.*·\s*done\s+\d{1,2}:\d{2}\b)",
    re.I,
)
OPENCODE_MODE_RE = re.compile(r"^┃\s*(?:Build|Plan)\s*(?:·|\s{2,})\S+", re.I)
SEP = _tmux_screen.SEP
_UNSET_LISTENERS: Any = object()


class _ProcIndex:
    """Precomputed children, TTY, and session-ID indices for a `procs` snapshot."""

    __slots__ = ("children", "by_tty", "by_sid")

    def __init__(self, procs: dict[int, dict[str, Any]]) -> None:
        children: dict[int, list[int]] = {}
        by_tty: dict[str, list[int]] = {}
        by_sid: dict[int, list[int]] = {}
        for pid, info in procs.items():
            children.setdefault(int(info.get("ppid") or 0), []).append(pid)
            if not _is_zombie(info):
                tty = info.get("tty")
                if tty:
                    by_tty.setdefault(str(tty), []).append(pid)
                sid = int(info.get("sid") or 0)
                if sid > 0:
                    by_sid.setdefault(sid, []).append(pid)
        self.children = children
        self.by_tty = by_tty
        self.by_sid = by_sid


class _LazyListeners:
    """Thread-safe one-shot wrapper around `listening_pids()` so idle scans skip `lsof`."""

    __slots__ = ("_lock", "_loaded", "_value")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded = False
        self._value: set[int] | None = None

    def get(self) -> set[int] | None:
        if self._loaded:
            return self._value
        with self._lock:
            if not self._loaded:
                self._value = listening_pids()
                self._loaded = True
            return self._value


_to_int = _tmux_screen.to_int


def _pos_mins(val: Any, default: float | None) -> float | None:
    if val is None or val is False:
        return None
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
        return float(val)
    return None


def opts(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse orchestrator.reap_sessions config: on unless set to false (or `enabled: false`); defaults fill thresholds."""
    cfg = greenlight.CONFIG if config is None else config
    orch = cfg.get("orchestrator") if isinstance(cfg, dict) else None
    raw = orch.get("reap_sessions") if isinstance(orch, dict) else None
    out: dict[str, Any] = {"enabled": raw is None or raw is True, **DEFAULT_THRESHOLDS}  # anything else unknown: off
    if not isinstance(raw, dict):
        return out
    out["enabled"] = bool(raw.get("enabled", True))
    for k, default in DEFAULT_THRESHOLDS.items():
        if k in raw:
            out[k] = _pos_mins(raw[k], default)
    return out


is_trashed_cwd = _tmux_screen.is_trashed_cwd
deleted_cwd = _tmux_screen.deleted_cwd
_clean_cwd_for_owner = _tmux_screen.clean_cwd_for_owner
is_orphan_cwd = _tmux_screen.is_orphan_cwd


def list_panes() -> list[dict[str, Any]]:
    """Every non-warm Basement tmux pane with session attachment, window/pane counts, PID, and creation time."""
    fmt = SEP.join((
        "#{pane_id}", "#{session_name}", "#{pane_current_path}",
        "#{window_activity}", "#{pane_current_command}", "#{pane_pid}",
        "#{session_attached}", "#{session_windows}", "#{window_panes}",
        "#{pane_dead}", "#{session_created}", "#{pane_pipe}", "#{pane_title}",
    ))
    out: list[dict[str, Any]] = []
    for line in ade_basement.tmux("list-panes", "-a", "-F", fmt).splitlines():
        parts = line.split(SEP, 12)
        if len(parts) != 13 or parts[1].startswith("gl-warm-"):
            continue
        out.append({
            "handle": parts[0], "session": parts[1], "cwd": parts[2], "title": parts[12],
            "at": _to_int(parts[3]), "cmd": parts[4], "pid": _to_int(parts[5]),
            "attached": _to_int(parts[6]), "windows": _to_int(parts[7]), "panes": _to_int(parts[8]),
            "dead": _to_int(parts[9]), "created": _to_int(parts[10]),
            "recorded": parts[11] == "1",
        })
    return out


def _read_procs_linux() -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat_text = (entry / "stat").read_text()
            rp = stat_text.rindex(")")
            comm = stat_text[stat_text.index("(") + 1 : rp]
            fields = stat_text[rp + 2 :].split()
            state, ppid = fields[0], int(fields[1])
            sid = int(fields[3]) if len(fields) > 3 else 0
            tty_nr = int(fields[4]) if len(fields) > 4 else 0
        except (OSError, ValueError, IndexError):
            continue
        cmdline_ok = True
        try:
            raw = (entry / "cmdline").read_bytes().split(b"\0")
            argv = [a.decode(errors="replace") for a in raw if a]
        except OSError:
            argv = [comm]
            cmdline_ok = False
        out[int(entry.name)] = {
            "ppid": ppid, "sid": sid, "tty": f"tty:{tty_nr}" if tty_nr else None,
            "state": state, "comm": comm, "argv": argv, "cmdline_ok": cmdline_ok,
        }
    return out


def _read_procs_ps() -> dict[int, dict[str, Any]]:
    args_cmd = ["ps", "-axww", "-o", "pid=,args="]
    stat_cmd = ["ps", "-axww", "-o", "pid=,ppid=,stat=,tty=,comm="]
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_args = ex.submit(subprocess.run, args_cmd, capture_output=True, text=True, errors="replace", timeout=10)
        f_stat = ex.submit(subprocess.run, stat_cmd, capture_output=True, text=True, errors="replace", timeout=10)
        args_p, p = f_args.result(), f_stat.result()
    if args_p.returncode:
        raise OSError(f"ps args exited {args_p.returncode}")
    if p.returncode:
        raise OSError(f"ps stat exited {p.returncode}")
    args_map: dict[int, str] = {}
    for line in args_p.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            args_map[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    out: dict[int, dict[str, Any]] = {}
    for line in p.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
            pid = int(parts[0])
            full_comm = parts[4].strip()
            comm = os.path.basename(full_comm)
            raw_args = args_map.get(pid, "")
            if full_comm and (raw_args == full_comm or raw_args.startswith(full_comm + " ")):
                rest = raw_args[len(full_comm) :]
                argv = [full_comm, *rest.split()]
            elif raw_args:
                argv = raw_args.split()
            else:
                argv = [comm]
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


def _listening_inodes_proc(proc_root: Path = Path("/proc")) -> set[str] | None:
    inodes: set[str] = set()
    read_any = False
    for name in ("tcp", "tcp6"):
        table = proc_root / "net" / name
        try:
            lines = table.read_text().splitlines()[1:]
            read_any = True
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) >= 10 and cols[3] == "0A" and cols[9].isdigit() and cols[9] != "0":
                inodes.add(cols[9])
    return inodes if read_any else None


def _listening_pids_proc(proc_root: Path = Path("/proc")) -> set[int] | None:
    """Linux stdlib fallback: resolve TCP_LISTEN socket inodes from /proc/net/tcp{,6} to owning PIDs."""
    inodes = _listening_inodes_proc(proc_root)
    if inodes is None:
        return None
    if not inodes:
        return set()
    targets = {f"socket:[{ino}]" for ino in inodes}
    pids: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd_link in fds:
            try:
                if os.readlink(fd_link) in targets:
                    pids.add(int(entry.name))
                    break
            except OSError:
                continue
    return pids


def listening_pids() -> set[int] | None:
    """PIDs holding a listening TCP socket (`lsof -b -w`, Linux `ss` + `/proc/net/tcp{,6}` fallback), or None."""
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
    try:
        p = subprocess.run([lsof, "-b", "-w", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fp"], capture_output=True, text=True, timeout=10)
        stderr = (getattr(p, "stderr", "") or "").strip()
        if p.returncode == 0:
            return {int(line[1:]) for line in p.stdout.splitlines() if line.startswith("p") and line[1:].isdigit()}
        if p.returncode == 1 and not stderr and not p.stdout.strip():
            return set()
    except (OSError, subprocess.SubprocessError):
        pass
    if platform.system() != "Darwin":
        if (via_ss := _listening_pids_ss()) is not None:
            return via_ss
        return _listening_pids_proc()
    return None


def _is_zombie(info: dict[str, Any]) -> bool:
    return str(info.get("state") or "").startswith("Z")


def _agent_kind_of_proc(info: dict[str, Any]) -> str | None:
    argv = info.get("argv") or []
    comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
    if argv and info.get("cmdline_ok") is not False:
        if detected := external.agent_of(argv):
            return detected
        b0 = os.path.basename(str(argv[0])).lstrip("-").lower().removesuffix(".js").removesuffix(".mjs")
        if external.ALIASES.get(b0, b0) in external.AGENTS:
            return None  # explicitly excluded by external.agent_of (e.g. `claude mcp serve`)
    if VERSION_CMD_RE.fullmatch(comm):
        words = [str(a).lower() for a in argv[1:5] if not str(a).startswith("-")]
        if (words[:1] and words[0] in external.SERVERS) or words[:2] == ["mcp", "serve"]:
            return None
        return "claude"
    if not argv or info.get("cmdline_ok") is False:
        canon = external.ALIASES.get(comm, comm)
        if canon in external.AGENTS:
            return canon
    return None


def _is_agent_proc(info: dict[str, Any], kind: str | None) -> bool:
    detected = _agent_kind_of_proc(info)
    return bool(detected and (kind is None or detected == kind))


def _is_interactive_shell(info: dict[str, Any]) -> bool:
    """True only for an interactive/login bare shell (never `-c`, `-s`, or a script path)."""
    comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
    if not osc.is_bare_shell(comm) or info.get("cmdline_ok") is False:
        return False
    argv = [str(a) for a in (info.get("argv") or [])]
    if not argv:
        return False
    for arg in argv[1:]:
        if arg == "--":
            return False
        if arg.startswith("--"):
            if arg not in INTERACTIVE_LONG_FLAGS:
                return False
        elif arg.startswith("-") and len(arg) > 1:
            if any(ch not in "il" for ch in arg[1:]):
                return False
        else:
            return False
    return True


def _is_mcp_token(tok: str) -> bool:
    low = tok.lower()
    if low.startswith("@modelcontextprotocol/") or "/node_modules/@modelcontextprotocol/" in low:
        return True
    base = os.path.basename(low)
    for ext in (".js", ".mjs", ".cjs", ".py"):
        base = base.removesuffix(ext)
    if base.startswith(("test_", "test-")) or base.endswith(("_test", "-test", ".test", ".spec")):
        return False
    return bool(MCP_NAME_RE.fullmatch(base))


def _mcp_launcher_entrypoint(argv: list[str], start: int = 1) -> bool:
    skip = False
    for i, arg in enumerate(argv[start : start + 7], start=start):
        if skip:
            skip = False
            continue
        if arg in ("-m", "--module") and i + 1 < len(argv):
            return _is_mcp_token(argv[i + 1])
        if arg in MCP_LAUNCHER_VAL_FLAGS:
            skip = True
            continue
        if arg.startswith("-") or ("=" in arg and not arg.startswith("/")):
            continue
        low = os.path.basename(arg).lower()
        if low in MCP_LAUNCHER_SUBS or low in MCP_LAUNCHERS or low.startswith("python3."):
            continue
        if _is_mcp_token(arg):
            return True
        words = [w.lower() for w in argv[i + 1 : i + 5] if not w.startswith("-")]
        return words[:2] == ["mcp", "serve"] or words[:1] in (["mcp-server"], ["mcp_server"])
    return False


def _is_mcp_server(info: dict[str, Any]) -> bool:
    if info.get("cmdline_ok") is False:
        return False
    argv = [str(a) for a in info.get("argv") or []]
    if not argv:
        return False
    if _is_mcp_token(argv[0]):
        return True
    exe = os.path.basename(argv[0]).lstrip("-").lower()
    if external.ALIASES.get(exe, exe) in external.AGENTS or VERSION_CMD_RE.fullmatch(exe):
        words = [w.lower() for w in argv[1:6] if not w.startswith("-")]
        return words[:2] == ["mcp", "serve"] or words[:1] in (["mcp-server"], ["mcp_server"])
    if exe in MCP_LAUNCHERS or exe.startswith("python3."):
        return _mcp_launcher_entrypoint(argv)
    return False


def _is_idle_helper(
    pid: int,
    procs: dict[int, dict[str, Any]],
    children: dict[int, list[int]],
    wrapper_argvs: set[tuple[str, ...]] | None = None,
) -> bool:
    live_kids = [c for c in children.get(pid, ()) if c in procs and not _is_zombie(procs[c])]
    if live_kids:
        return False
    info = procs[pid]
    if info.get("cmdline_ok") is False:
        return False
    if _is_interactive_shell(info):
        return True
    comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
    if wrapper_argvs and osc.is_bare_shell(comm) and tuple(str(a) for a in (info.get("argv") or [])) in wrapper_argvs:
        return True
    return comm in IDLE_HELPER_COMMS or _is_mcp_server(info)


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


def _is_bare_shell_only(
    pane_pid: int,
    procs: dict[int, dict[str, Any]],
    *,
    proc_idx: _ProcIndex | None = None,
) -> bool:
    """True when `pane_pid` is an idle interactive shell with zero live non-zombie children."""
    if not pane_pid or pane_pid not in procs or _is_zombie(procs[pane_pid]):
        return False
    if not _is_interactive_shell(procs[pane_pid]):
        return False
    if proc_idx is not None:
        return not any(
            pid != pane_pid and pid in procs and not _is_zombie(procs[pid])
            for pid in proc_idx.children.get(pane_pid, ())
        )
    return not any(
        int(info.get("ppid") or 0) == pane_pid and not _is_zombie(info)
        for pid, info in procs.items()
        if pid != pane_pid
    )


def _infer_agent_kind(
    pane_pid: int,
    procs: dict[int, dict[str, Any]] | None,
    *,
    proc_idx: _ProcIndex | None = None,
) -> str | None:
    """Walk single-child wrapper shells from `pane_pid` and return the live agent kind if present, else None."""
    if not pane_pid or not procs or pane_pid not in procs or _is_zombie(procs[pane_pid]):
        return None
    children = proc_idx.children if proc_idx is not None else _children_map(procs)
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
    listeners: set[int],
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
            if not _is_interactive_shell(procs[cur]):
                return None, visited, f"background process running ({cur_comm or cur})"
            if visited & listeners:
                return None, visited, "listening network port"
            return None, visited, ""
        if len(live_kids) > 1:
            return None, visited, "multiple processes running in pane"
        nxt = live_kids[0]
        visited.add(nxt)
        cur = nxt
    return cur, visited, ""


def _session_peers(
    pane_pid: int,
    desc: set[int],
    procs: dict[int, dict[str, Any]],
    *,
    proc_idx: _ProcIndex | None = None,
) -> list[int]:
    """Live non-zombie processes reparented outside `desc` that still share `pane_pid`'s tmux session or controlling TTY."""
    root = procs[pane_pid]
    pane_sid = int(root.get("sid") or 0)
    pane_tty = root.get("tty")
    if not pane_sid and not pane_tty:
        return []
    if proc_idx is not None:
        cands: list[int] = []
        if pane_sid > 0 and pane_sid == pane_pid:
            cands.extend(proc_idx.by_sid.get(pane_sid, ()))
        if pane_tty:
            cands.extend(proc_idx.by_tty.get(str(pane_tty), ()))
        return list(dict.fromkeys(pid for pid in cands if pid not in desc))
    out: list[int] = []
    for pid, info in procs.items():
        if pid in desc or _is_zombie(info):
            continue
        if (pane_sid > 0 and pane_sid == pane_pid and int(info.get("sid") or 0) == pane_sid) or (
            pane_tty and info.get("tty") == pane_tty
        ):
            out.append(pid)
    return out


def _wrapper_shell_argvs(visited: set[int], procs: dict[int, dict[str, Any]]) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    for pid in visited:
        info = procs.get(pid) or {}
        comm = os.path.basename(str(info.get("comm") or "")).lstrip("-").lower()
        if osc.is_bare_shell(comm) and info.get("cmdline_ok") is not False and info.get("argv"):
            out.add(tuple(str(a) for a in info["argv"]))
    return out


def _check_peers(
    peers: list[int],
    procs: dict[int, dict[str, Any]],
    children: dict[int, list[int]],
    listeners: set[int],
    wrapper_argvs: set[tuple[str, ...]],
) -> str:
    """Return block reason if any reparented TTY/session peer is non-helper or listening on TCP, else ''."""
    if not peers:
        return ""
    if set(peers) & listeners:
        return "listening network port"
    for peer in peers:
        if not _is_idle_helper(peer, procs, children, wrapper_argvs=wrapper_argvs):
            comm = os.path.basename(str(procs[peer].get("comm") or "")).lstrip("-").lower()
            return f"background process running ({comm or peer})"
    return ""


def _is_npm_native(wrapper: dict[str, Any], kid: dict[str, Any]) -> bool:
    """npm's `codex` is a node wrapper whose one child is the native binary of the same name, vendored in its own
    package: that binary is the agent (#612). Not a helper in that package (codex-code-mode, rg) or a nested agent."""
    w0, k0 = (str((p.get("argv") or [""])[0]) for p in (wrapper, kid))
    kind = _agent_kind_of_proc(wrapper)
    return bool(kind and os.path.basename(w0).lower() in external.LAUNCHERS and os.path.basename(k0).lower() == kind
                and any(pkg in k0 for pkg in external.PACKAGES.get(kind, ())))


def has_background_tasks(
    pane_pid: int,
    kind: str | None,
    *,
    procs: dict[int, dict[str, Any]] | None = None,
    listeners: Any = _UNSET_LISTENERS,
    proc_idx: _ProcIndex | None = None,
) -> tuple[bool, str]:
    """True when `pane_pid` has any running non-helper background child, TTY/session peer, or listening TCP socket. Fails closed."""
    if not pane_pid:
        return True, "missing pane pid"
    if procs is None:
        try:
            procs = read_procs()
        except (OSError, subprocess.SubprocessError):
            return True, "process table unavailable"
    if pane_pid not in procs:
        return True, "pane pid not in process table"
    if listeners is _UNSET_LISTENERS:
        resolved_listeners = listening_pids()
    elif isinstance(listeners, _LazyListeners):
        resolved_listeners = listeners.get()
    else:
        resolved_listeners = listeners
    if resolved_listeners is None:
        return True, "listening ports unavailable"

    children = proc_idx.children if proc_idx is not None else _children_map(procs)
    cur, visited, block_why = _walk_to_agent_proc(pane_pid, kind, procs, children, resolved_listeners)
    wrapper_argvs = _wrapper_shell_argvs(visited, procs)
    if cur is None:
        if block_why:
            return True, block_why
        peers = _session_peers(pane_pid, visited, procs, proc_idx=proc_idx)
        peer_why = _check_peers(peers, procs, children, resolved_listeners, wrapper_argvs)
        return (bool(peer_why), peer_why)

    kids = [c for c in children.get(cur, ()) if c in procs and not _is_zombie(procs[c]) and c not in visited]
    if len(kids) == 1 and _is_npm_native(procs[cur], procs[kids[0]]):
        cur = kids[0]
        visited.add(cur)
        kids = [c for c in children.get(cur, ()) if c in procs and not _is_zombie(procs[c]) and c not in visited]

    desc = _all_live_descendants(pane_pid, procs, children)
    peers = _session_peers(pane_pid, desc, procs, proc_idx=proc_idx)
    if peer_why := _check_peers(peers, procs, children, resolved_listeners, wrapper_argvs):
        return True, peer_why

    if (desc - visited) & resolved_listeners:
        return True, "listening network port"

    for kid in kids:
        if not _is_idle_helper(kid, procs, children):
            comm = os.path.basename(str(procs[kid].get("comm") or "")).lstrip("-").lower()
            return True, f"background process running ({comm or kid})"
    return False, ""


def _screen_has_background_task(plain_lines: list[str]) -> bool:
    tail = [x.strip() for x in plain_lines if x.strip()][-15:]
    return any(BG_TASK_RE.search(x) or ade_common.BUSY_RE.search(x) for x in tail)


def _is_footer_line(line: str, kind: str | None = None) -> bool:
    t = line.strip()
    if not t or BORDER_RE.fullmatch(t) or STATUS_BAR_RE.search(t):
        return True
    if kind in (None, "codex") and " · " in t and ade_common.CODEX_STATUS_RE.search(t):
        return True  # Codex's "<model> · Context 3% used · <branch>" row (#612); not prose or a draft that quotes it
    return bool(kind == "opencode" and OPENCODE_MODE_RE.match(t))


def _is_empty_prompt_line(line: str, kind: str | None) -> bool:
    t = line.strip()
    if kind == "opencode":
        if t == "┃":
            return True
        if t.startswith("┃") and not t.endswith("┃"):
            body = t[1:].strip()
            return not body or bool(ade_common.PLACEHOLDER_RE.match(body)) or body.lower() == "ask anything..."
        return False
    if t in ("┃", "│", "|"):
        return False
    return bool(ade_common._empty_prompt(line))


def _is_opencode_bar_line(t: str) -> bool:
    return t == "┃" or (t.startswith("┃") and not t.endswith("┃"))


def _has_opencode_draft(no_ghost_lines: list[str]) -> bool:
    """True when opencode's bottom `┃` composer block holds unsent user text."""
    nonblank = [x.strip() for x in no_ghost_lines if x.strip()]
    if not nonblank:
        return False
    i = len(nonblank) - 1
    floor = max(0, len(nonblank) - 8)
    while i >= floor and _is_footer_line(nonblank[i], "opencode") and nonblank[i] != "┃":
        i -= 1
    while i >= floor and _is_opencode_bar_line(nonblank[i]):
        body = nonblank[i][1:].strip()
        if (
            body
            and not ade_common.PLACEHOLDER_RE.match(body)
            and body.lower() != "ask anything..."
            and not OPENCODE_MODE_RE.match(nonblank[i])
            and not STATUS_BAR_RE.search(body)
        ):
            return True
        i -= 1
    return False


def _prompt_index(nonblank: list[str], kind: str | None) -> int:
    """Index of the empty composer prompt near the bottom of `nonblank` (allowing harness status bars below), else -1."""
    if not nonblank:
        return -1
    floor = max(0, len(nonblank) - 6)
    for i in range(len(nonblank) - 1, floor - 1, -1):
        if _is_empty_prompt_line(nonblank[i], kind) and all(_is_footer_line(x, kind) for x in nonblank[i + 1 :]):
            if kind == "opencode":
                while i > 0 and _is_opencode_bar_line(nonblank[i - 1].strip()):
                    i -= 1
            return i
    return -1


def _looks_like_question(nonblank: list[str], prompt_idx: int) -> bool:
    """True when the agent's final paragraph above its idle prompt asks the user a question or for confirmation."""
    above = [
        t for x in nonblank[:prompt_idx]
        if (t := x.strip())
        and not BORDER_RE.fullmatch(t)
        and not STATUS_BAR_RE.search(t)
        and not TIMING_FOOTER_RE.match(t)
    ]
    if not above:
        return False
    paragraph = above[-8:]
    if any(line.endswith("?") for line in paragraph):
        return True
    return bool(CONFIRM_RE.search(" ".join(paragraph)))


def screen_safe_to_close(
    handle: str,
    title: str,
    kind: str | None,
    *,
    allow_shell: bool = False,
    stale_bypass: bool = False,
) -> tuple[bool, str]:
    """Capture `handle` freshly and verify the pane is genuinely idle (never working, waiting, or holding a draft)."""
    try:
        raw_lines = ade_basement.tmux("capture-pane", "-p", "-e", "-t", handle, "-S", "-80").splitlines()
    except Exception:  # noqa: BLE001 - fail closed when screen cannot be captured
        return False, "screen unreadable"
    screen_lines = [ade_common.screen_line(x) for x in raw_lines]
    plain_lines = [ade_common.plain(x) for x in raw_lines]
    no_ghost_lines = [ade_common.plain(x, ghost=False) for x in raw_lines]
    if ade_common.draft(no_ghost_lines, capture=raw_lines) or (kind == "opencode" and _has_opencode_draft(no_ghost_lines)):
        return False, "unsent draft"
    if _screen_has_background_task(plain_lines):
        return False, "background task or spinner on screen"
    if not kind:
        return (True, "") if allow_shell else (False, "not an agent pane")
    if stale_bypass:
        if ade_common.screen_state(screen_lines, _ask_checked=True).get("state") == "working":
            return False, "screen state is working"
        return True, ""
    if ade_common.prompt_ask(plain_lines):
        return False, "waiting on prompt"
    nonblank = [x for x in screen_lines if x.strip()]
    if ade_basement.state(title, nonblank, kind, _ask_checked=True) != "done":
        return False, "agent state not done"
    seen = ade_common.screen_state(screen_lines, _ask_checked=True)
    if seen.get("state") == "waiting_for_user":
        return False, "waiting on question"
    if seen.get("state") != "finished":
        return False, f"screen state is {seen.get('state')}"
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


def _read_log_summary(session: str, log_dir: Path | None) -> tuple[dict[str, Any] | None, str]:
    try:
        return pane_log.log_activity_summary(session, log_dir=log_dir), ""
    except OSError:
        return None, "pane log unreadable"
    except ValueError:
        return {"vis_ts": None, "non_ka_ts": None, "earliest_ts": None, "has_log": False}, ""


def _live_summary(pane: dict[str, Any], log_dir: Path | None) -> tuple[dict[str, Any] | None, str]:
    """The pane's log summary. A log whose recorder died (a full disk) stops while its agent works on: tmux's own
    activity time then counts too. That one moves on a redraw as well, so such a pane may only stay longer."""
    summary, err = _read_log_summary(pane["session"], log_dir)
    if summary is not None and summary["has_log"] and not pane.get("recorded", True) and pane.get("at"):
        summary = {**summary, "vis_ts": max(_log_ref_ms(summary) or 0, pane["at"] * 1000)}
    return summary, err


def _idle_age_minutes(
    pane: dict[str, Any],
    kind: str | None,
    owner: str | None,
    category: str,
    now_ms: float,
    log_dir: Path | None = None,
    *,
    summary: dict[str, Any] | None = None,
) -> tuple[float | None, str]:
    """(idle minutes, '') or (None, fail-closed reason). Immune to idle escape-sequence keepalives."""
    if summary is None:
        # an orphan's folder is gone, and with it whatever its agent could still do there: the log alone decides
        summary, err = _read_log_summary(pane["session"], log_dir) if category == "orphan" else _live_summary(pane, log_dir)
        if summary is None:
            return None, err
    log_ref = _log_ref_ms(summary)
    at_ms = pane["at"] * 1000 if pane.get("at") else None

    if category == "orphan":
        ref_ms = log_ref if summary["has_log"] else at_ms
        if ref_ms is None:
            return None, "unknown orphan activity time"
        return max(0.0, (now_ms - ref_ms) / 60_000), ""

    if category == "superseded":
        if summary["vis_ts"] is not None:
            return max(0.0, (now_ms - summary["vis_ts"]) / 60_000), ""
        if log_ref is not None:
            return max(0.0, (now_ms - log_ref) / 60_000), ""
        turn_ms = _last_turn_ms(owner) if owner and kind in TRANSCRIPTS else None
        ref_ms = turn_ms if turn_ms is not None else at_ms
        if ref_ms is None:
            return None, "unknown superseded idle time"
        return max(0.0, (now_ms - ref_ms) / 60_000), ""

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


def _load_json_strict(path: Path) -> tuple[Any, bool]:
    """Read regular JSON file refusing symlinks. Returns (None, True) if missing, (None, False) if unreadable/corrupt."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, True
    except OSError:
        return None, False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, False
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return json.loads(fh.read()), True
    except (OSError, ValueError):
        return None, False
    finally:
        if fd >= 0:
            os.close(fd)


def _load_last_rows() -> dict[str, dict[str, Any]] | None:
    """Return {normpath/realpath: row} from last.json, {} if missing, or None on unreadable/corrupt file (fail closed)."""
    data, ok = _load_json_strict(greenlight.STATE / "last.json")
    if not ok:
        return None
    if data is None:
        return {}
    if not isinstance(data, dict):
        return None
    rows = data.get("rows")
    if rows is None:
        return {}
    if not isinstance(rows, list):
        return None
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("path"):
            np = os.path.normpath(r["path"])
            out[np] = r
            rp = os.path.realpath(np)
            if rp != np:
                out.setdefault(rp, r)
    return out


def _load_open_pings() -> dict[str, Any] | None:
    """Return pinged.json dict, {} if missing, or None on unreadable/corrupt/symlinked file (fail closed)."""
    data, ok = _load_json_strict(greenlight.STATE / "pinged.json")
    if not ok:
        return None
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


def _has_open_workspace_ping(
    owner: str,
    row: dict[str, Any] | None,
    open_pings: dict[str, Any],
) -> bool:
    if not open_pings:
        return False
    norm = os.path.normpath(owner)
    real = os.path.realpath(norm)
    direct = {owner, norm, real}
    rid = (row.get("id") or "") if row else ""
    name = (row.get("name") or "") if row else ""
    card = (row.get("card") or "") if row else ""
    if rid:
        direct.add(rid)
    if name:
        direct.add(name)
    if any(k in open_pings for k in direct):
        return True
    for tag in (card, rid):
        if not tag:
            continue
        if f"@watchdog:{tag}" in open_pings:
            return True
        prefixes = (f"@stuck:{tag}:", f"@rereview:{tag}:", f"@drift:{tag}:", f"@watchdog:{tag}:")
        if any(k.startswith(prefixes) for k in open_pings):
            return True
    return False


def _workspace_blocks(
    owner: str | None,
    pane: dict[str, Any],
    last_rows: dict[str, dict[str, Any]] | None,
    open_pings: dict[str, Any] | None,
    superseded: bool,
) -> str | None:
    if not owner:
        return None
    if last_rows is None:
        return "workspace state unreadable"
    if open_pings is None:
        return "inbox pings unreadable"
    norm = os.path.normpath(owner)
    row = last_rows.get(norm) or last_rows.get(os.path.realpath(norm))
    ag = (row.get("agent") or {}) if row else {}
    refs_pane = bool(row) and (ag.get("terminal") == pane["handle"] or ag.get("pane_key") == f"basement:{pane['handle']}")
    if row and (row.get("next") or {}).get("owner") == "me" and (refs_pane or not superseded):
        return "workspace waiting on user"
    if _has_open_workspace_ping(owner, row, open_pings) and (refs_pane or not superseded):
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
    vis_by_session: dict[str, int | None] | None = None,
) -> str | None:
    """Pick the single canonical (non-superseded) agent session for `owner`, incorporating visible output recency."""
    if not agent_panes_in_ws:
        return None
    if len(agent_panes_in_ws) == 1:
        return str(agent_panes_in_ws[0]["session"])

    def _activity_rank(p: dict[str, Any]) -> tuple[int, int, int]:
        vis = int((vis_by_session or {}).get(p["session"]) or 0)
        created_ms = int(p.get("created") or 0) * 1000
        return (max(vis, created_ms), *_pane_rank(p))

    best = max(agent_panes_in_ws, key=_activity_rank)
    best_vis = int((vis_by_session or {}).get(best["session"]) or 0)
    rec = last_recs.get(os.path.normpath(owner)) or last_recs.get(os.path.realpath(owner))
    rec_sess = rec.get("session") if isinstance(rec, dict) else None
    rec_used = int(rec.get("used") or 0) if isinstance(rec, dict) else 0
    if rec_sess and any(p["session"] == rec_sess for p in agent_panes_in_ws):
        rec_vis = int((vis_by_session or {}).get(rec_sess) or 0)
        if rec_used >= _activity_rank(best)[0] and (not best_vis or rec_vis >= best_vis):
            return str(rec_sess)
    return str(best["session"])


def _is_superseded(
    pane: dict[str, Any],
    owner: str,
    agent_panes_in_ws: list[dict[str, Any]],
    last_recs: dict[str, Any],
    vis_by_session: dict[str, int | None] | None = None,
) -> bool:
    primary = _primary_session(owner, agent_panes_in_ws, last_recs, vis_by_session=vis_by_session)
    return bool(primary and pane["session"] != primary)


def _workspace_paths(all_panes: list[dict[str, Any]]) -> list[str]:
    cwds = list(dict.fromkeys(
        p["cwd"] for p in all_panes if p.get("cwd") and not deleted_cwd(p["cwd"]) and os.path.isdir(p["cwd"])
    ))
    if len(cwds) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(cwds))) as ex:
            cwd_rids = [info["repoId"] for info in ex.map(ade_common.git_info, cwds)]
    else:
        cwd_rids = [ade_common.git_info(c)["repoId"] for c in cwds]
    repos = list(dict.fromkeys(r for r in [*ade_basement.saved(), *cwd_rids] if r))
    if len(repos) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(repos))) as ex:
            wt_outs = list(ex.map(lambda repo: ade_common.git(repo, "worktree", "list", "--porcelain"), repos))
    else:
        wt_outs = [ade_common.git(repo, "worktree", "list", "--porcelain") for repo in repos]
    paths = [
        line[9:]
        for out in wt_outs
        for line in out.splitlines()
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
    *,
    orphan: bool = False,
    proc_idx: _ProcIndex | None = None,
) -> str | None:
    """Resolve a pane's live agent harness via tmux metadata, live process tree, or OSC 7501 app."""
    if pane.get("dead"):
        return None
    if orphan and procs is not None:
        if inferred := _infer_agent_kind(pane.get("pid", 0), procs, proc_idx=proc_idx):
            return inferred
        if _is_bare_shell_only(pane.get("pid", 0), procs, proc_idx=proc_idx):
            return None  # agent exited to `exec $SHELL -l`, leaving only a stale title on an orphaned pane
    kind = ade_basement._pane_kind(pane, owner, recs, int(now_ms))
    if kind:
        return kind
    if inferred := _infer_agent_kind(pane.get("pid", 0), procs, proc_idx=proc_idx):
        return inferred
    _, osc_app, _ = ade_basement._osc_status_for(pane["session"], osc_states, cmd=pane.get("cmd", ""))
    return str(osc_app) if osc_app else None


def _is_live_agent_pane(
    pane: dict[str, Any],
    kind: str | None,
    procs: dict[int, dict[str, Any]] | None,
    *,
    proc_idx: _ProcIndex | None = None,
) -> bool:
    """True when `pane` is not dead and (when `procs` is available) actually has a live agent process under its PID."""
    if not kind or pane.get("dead"):
        return False
    if procs is None:
        return True
    return _infer_agent_kind(pane.get("pid", 0), procs, proc_idx=proc_idx) is not None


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
    if is_orphan_cwd(cwd, owner):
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
    last_rows: dict[str, dict[str, Any]] | None,
    open_pings: dict[str, Any] | None,
    now_ms: float,
    log_dir: Path | None = None,
    log_summary: dict[str, Any] | None = None,
    proc_idx: _ProcIndex | None = None,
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

    orphan = category == "orphan"
    can_bypass = category in ("orphan", "superseded")
    osc_st, _, _ = ade_basement._osc_status_for(
        pane["session"], osc_states, cmd="" if kind else pane.get("cmd", ""), detected_agent=kind
    )
    if osc_st == "working" or (not can_bypass and osc_st == "waiting"):
        return {**base, "reason": f"OSC status is {osc_st}"}

    idle_mins, age_err = _idle_age_minutes(pane, kind, owner, category, now_ms, log_dir=log_dir, summary=log_summary)
    if idle_mins is None:
        return {**base, "reason": age_err}
    base["idle_mins"] = round(idle_mins, 1)
    stale_mins = float(cfg.get("idle_minutes") or DEFAULT_THRESHOLDS["idle_minutes"])
    stale_bypass = can_bypass and idle_mins >= stale_mins
    if can_bypass and not stale_bypass and osc_st == "waiting":
        return {**base, "reason": f"OSC status is {osc_st}"}

    if idle_mins < threshold:
        return {**base, "reason": f"idle {idle_mins:.0f}m < {threshold:.0f}m ({category})"}

    if not orphan and (why := _workspace_blocks(owner, pane, last_rows, open_pings, superseded)):
        return {**base, "reason": why}

    has_bg, bg_why = has_background_tasks(pane["pid"], kind, procs=procs, listeners=listeners, proc_idx=proc_idx)
    if has_bg:
        return {**base, "reason": bg_why}

    ok_screen, screen_why = screen_safe_to_close(
        pane["handle"], pane["title"], kind, allow_shell=orphan and not kind, stale_bypass=stale_bypass
    )
    if not ok_screen:
        return {**base, "reason": screen_why}

    return {**base, "verdict": "candidate", "reason": f"{category} session idle {idle_mins:.0f}m"}


def _collect_vis_by_session(
    ws_agents: dict[str, list[dict[str, Any]]],
    log_dir: Path | None,
) -> tuple[dict[str, int | None], dict[str, dict[str, Any]]]:
    vis_by_session: dict[str, int | None] = {}
    summaries: dict[str, dict[str, Any]] = {}
    for group in ws_agents.values():
        if len(group) < 2:
            continue
        for p in group:
            sess = p["session"]
            if sess in summaries:
                continue
            summary, _ = _live_summary(p, log_dir)
            if summary is not None:
                summaries[sess] = summary
                vis_by_session[sess] = summary["vis_ts"]
    return vis_by_session, summaries


def _read_procs_safe() -> dict[int, dict[str, Any]] | None:
    try:
        return read_procs()
    except (OSError, subprocess.SubprocessError):
        return None


def scan(
    cfg: dict[str, Any] | None = None,
    *,
    now_ms: float | None = None,
    log_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect all Basement tmux panes and return candidate/keep rows without modifying anything."""
    with diag.span("reap_scan", op="scan") as sp:
        conf = opts() if cfg is None else cfg
        now = time.time() * 1000 if now_ms is None else float(now_ms)
        all_panes = list_panes()
        sp["panes"] = len(all_panes)
        if not all_panes:
            sp["cands"] = 0
            return []
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_ws = ex.submit(_workspace_paths, all_panes)
            f_procs = ex.submit(_read_procs_safe)
            recs = ade_basement._load_recs()
            osc_states = osc.load_all_states(Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME))
            last_rows = _load_last_rows()
            open_pings = _load_open_pings()
            pm = ade_basement._path_map(f_ws.result())
            procs = f_procs.result()
        proc_idx = _ProcIndex(procs) if procs is not None else None
        listeners = _LazyListeners()  # skips `lsof` completely unless a pane passes age/category/block checks

        owners: dict[str, str | None] = {}
        kinds: dict[str, str | None] = {}
        ws_agents: dict[str, list[dict[str, Any]]] = {}
        for p in all_panes:
            cwd = p.get("cwd") or ""
            raw_own = None if is_trashed_cwd(cwd) else ade_basement._owner_of(_clean_cwd_for_owner(cwd), pm)
            orphan = is_orphan_cwd(cwd, raw_own)
            own = None if orphan else raw_own
            kind = _detect_pane_kind(p, own, recs, osc_states, procs, now, orphan=orphan, proc_idx=proc_idx)
            owners[p["handle"]] = own
            kinds[p["handle"]] = kind
            if own and LAUNCHED_SESSION_RE.fullmatch(p["session"]) and _is_live_agent_pane(p, kind, procs, proc_idx=proc_idx):
                ws_agents.setdefault(own, []).append(p)

        vis_by_session, cached_summaries = _collect_vis_by_session(ws_agents, log_dir)
        primary_by_ws = {
            own: _primary_session(own, group, recs, vis_by_session=vis_by_session)
            for own, group in ws_agents.items()
        }

        def _eval_one(p: dict[str, Any]) -> dict[str, Any]:
            own = owners[p["handle"]]
            kind = kinds[p["handle"]]
            primary = primary_by_ws.get(own) if own else None
            superseded = bool(own and kind and primary and p["session"] != primary)
            return evaluate_pane(
                p, owner=own, kind=kind, superseded=superseded, cfg=conf,
                osc_states=osc_states, procs=procs, listeners=listeners,
                last_rows=last_rows, open_pings=open_pings, now_ms=now,
                log_dir=log_dir, log_summary=cached_summaries.get(p["session"]),
                proc_idx=proc_idx,
            )

        if len(all_panes) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(all_panes))) as ex:
                rows = list(ex.map(_eval_one, all_panes))
        else:
            rows = [_eval_one(p) for p in all_panes]
        sp["cands"] = sum(r["verdict"] == "candidate" for r in rows)
        return rows


def _recheck_superseded(
    row: dict[str, Any],
    live_panes: list[dict[str, Any]],
    procs: dict[int, dict[str, Any]] | None,
    osc_states: dict[str, dict[str, Any]],
    log_dir: Path | None,
    *,
    proc_idx: _ProcIndex | None = None,
) -> str | None:
    """Confirm at least one non-orphan live agent sibling owns `row['owner']` and `row` is still superseded."""
    owner = row.get("owner")
    if not owner:
        return "superseding sibling session exited since scan"
    pm = ade_basement._path_map(list(dict.fromkeys([owner, *_workspace_paths(live_panes)])))
    recs = ade_basement._load_recs()
    now_ms = time.time() * 1000
    owner_norm, owner_real = os.path.normpath(owner), os.path.realpath(owner)
    group: list[dict[str, Any]] = []
    for p in live_panes:
        if p.get("dead") or not LAUNCHED_SESSION_RE.fullmatch(p["session"]):
            continue
        cwd = p.get("cwd") or ""
        raw_own = None if is_trashed_cwd(cwd) else ade_basement._owner_of(_clean_cwd_for_owner(cwd), pm)
        if is_orphan_cwd(cwd, raw_own) or not raw_own:
            continue
        if os.path.normpath(raw_own) != owner_norm and os.path.realpath(raw_own) != owner_real:
            continue
        p_kind = _detect_pane_kind(p, raw_own, recs, osc_states, procs, now_ms, proc_idx=proc_idx)
        if _is_live_agent_pane(p, p_kind, procs, proc_idx=proc_idx):
            group.append(p)
    siblings = [p for p in group if p["session"] != row["session"]]
    if not siblings:
        return "superseding sibling session exited since scan"
    vis_by_session, _ = _collect_vis_by_session({owner: group}, log_dir)
    if not _is_superseded({"session": row["session"]}, owner, group, recs, vis_by_session=vis_by_session):
        return "session became primary since scan"
    return None


def _activity_advanced(
    row: dict[str, Any],
    live: dict[str, Any],
    log_dir: Path | None,
    scan_now_ms: float | None,
) -> str | None:
    summary, err = _live_summary(live, log_dir)
    if summary is None:
        return f"{err} (recheck)"
    if scan_now_ms is None:
        return None
    if summary["vis_ts"] is not None:
        if summary["vis_ts"] > scan_now_ms:
            return "new visible output appeared since scan"
    elif summary["non_ka_ts"] is not None and summary["non_ka_ts"] > scan_now_ms:
        return "new visible output appeared since scan"
    if not summary["has_log"] and live.get("at") and live["at"] * 1000 > scan_now_ms:
        return "terminal activity appeared since scan"
    if row.get("category") != "superseded" and row.get("owner") and row.get("harness") in TRANSCRIPTS:
        turn_ms = _last_turn_ms(row["owner"])
        if turn_ms is not None and turn_ms > scan_now_ms:
            return "new transcript activity appeared since scan"
    return None


def _verify_live_tmux_pane(row: dict[str, Any]) -> str | None:
    """Fast final `tmux display-message` check right before kill-session to close slow-check TOCTOU windows."""
    fmt = SEP.join((
        "#{pane_id}", "#{pane_pid}", "#{session_attached}",
        "#{session_windows}", "#{window_panes}", "#{pane_dead}",
    ))
    try:
        out = ade_basement.tmux("display-message", "-p", "-t", f"={row['session']}:", fmt).strip()
    except Exception:  # noqa: BLE001 - fail closed when live pane state cannot be confirmed
        return "session unavailable before close"
    if not out:
        return "session already exited"
    parts = out.splitlines()[0].split(SEP, 5)
    if len(parts) != 6:
        return "session state unreadable before close"
    handle, pid, attached, windows, panes, dead = (
        parts[0], _to_int(parts[1]), _to_int(parts[2]), _to_int(parts[3]), _to_int(parts[4]), _to_int(parts[5])
    )
    if handle != row["handle"] or pid != row.get("pid", pid) or dead:
        return "pane changed since scan"
    if attached:
        return "session became attached since scan"
    if windows != 1 or panes != 1:
        return "session gained windows/panes since scan"
    return None


def _check_pane_basics(live: dict[str, Any] | None, row: dict[str, Any]) -> str | None:
    if live is None:
        return "session already exited"
    if live["handle"] != row["handle"] or live["pid"] != row.get("pid", live["pid"]) or live.get("dead"):
        return "pane changed since scan"
    if live.get("attached"):
        return "session became attached since scan"
    if live.get("windows") != 1 or live.get("panes") != 1:
        return "session gained windows/panes since scan"
    return None


def _toctou_recheck(
    row: dict[str, Any],
    *,
    log_dir: Path | None = None,
    scan_now_ms: float | None = None,
    cfg: dict[str, Any] | None = None,
) -> str | None:
    """Run slow safety rechecks, then a final fast `tmux display-message` check immediately before kill-session."""
    live_panes = list_panes()
    live = next((p for p in live_panes if p["session"] == row["session"]), None)
    if basic_why := _check_pane_basics(live, row):
        return basic_why
    assert live is not None

    state_home = Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME)
    osc_states = osc.load_all_states(state_home)
    procs = _read_procs_safe()
    proc_idx = _ProcIndex(procs) if procs is not None else None

    if row.get("category") == "superseded":
        if sup_why := _recheck_superseded(row, live_panes, procs, osc_states, log_dir, proc_idx=proc_idx):
            return sup_why
    if row.get("category") != "orphan":
        if blk := _workspace_blocks(row.get("owner"), live, _load_last_rows(), _load_open_pings(), row.get("category") == "superseded"):
            return f"{blk} (recheck)"
    if adv := _activity_advanced(row, live, log_dir, scan_now_ms):
        return adv

    orphan = row.get("category") == "orphan"
    conf = opts() if cfg is None else cfg
    stale_mins = float(conf.get("idle_minutes") or DEFAULT_THRESHOLDS["idle_minutes"])
    stale_bypass = row.get("category") in ("orphan", "superseded") and (row.get("idle_mins") or 0) >= stale_mins
    osc_st, _, _ = ade_basement._osc_status_for(
        live["session"], osc_states, cmd="" if row["harness"] else live.get("cmd", ""), detected_agent=row["harness"]
    )
    if osc_st == "working" or (not stale_bypass and osc_st == "waiting"):
        return f"OSC status became {osc_st} since scan"
    has_bg, bg_why = has_background_tasks(live["pid"], row["harness"], procs=procs, listeners=listening_pids(), proc_idx=proc_idx)
    if has_bg:
        return f"{bg_why} (recheck)"
    ok_screen, screen_why = screen_safe_to_close(
        live["handle"], live["title"], row["harness"], allow_shell=orphan and not row["harness"], stale_bypass=stale_bypass
    )
    if not ok_screen:
        return f"{screen_why} (recheck)"
    return _verify_live_tmux_pane(row)


def _open_state_file_nofollow(path: Path, flags: int) -> int:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError(f"refusing symlink state path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


def _log_reap(row: dict[str, Any]) -> None:
    log_path = greenlight.STATE / "log.jsonl"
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
    fd = _open_state_file_nofollow(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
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
    with diag.span("reap_apply", op="apply") as sp:
        lock_fd = _open_state_file_nofollow(greenlight.STATE / "session_reaper.lock", os.O_WRONLY | os.O_CREAT)
        with os.fdopen(lock_fd, "w") as lock_fh:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sp["cands"] = sp["closed"] = sp["failed"] = 0
                return []
            scan_now = time.time() * 1000 if now_ms is None else float(now_ms)
            rows = scan(cfg, now_ms=scan_now, log_dir=log_dir)
            state_home = Path(os.environ.get("GREENLIGHT_HOME") or ade_basement.HOME)
            cands = closed = failed = 0
            for r in rows:
                if r["verdict"] != "candidate":
                    continue
                cands += 1
                try:
                    if why := _toctou_recheck(r, log_dir=log_dir, scan_now_ms=scan_now, cfg=cfg):
                        raise RuntimeError(why)
                    ade_basement.tmux("kill-session", "-t", f"={r['session']}")
                    with contextlib.suppress(Exception):
                        osc.remove_session_state(r["session"], state_home)
                    r["closed"] = True
                    closed += 1
                except Exception as e:  # noqa: BLE001
                    r["closed"], r["error"] = False, str(e)[-300:]
                    failed += 1
                with contextlib.suppress(OSError):
                    _log_reap(r)
            sp["cands"], sp["closed"], sp["failed"] = cands, closed, failed
            return rows


def count_if_enabled(config: dict[str, Any] | None = None) -> int:
    """Count closeable sessions when orchestrator.reap_sessions isn't off, else 0."""
    conf = opts(config)
    if not conf.get("enabled"):
        return 0
    return sum(r.get("verdict") == "candidate" for r in scan(conf))


def apply_if_enabled(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Run apply() unless config.json turns orchestrator.reap_sessions off."""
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
