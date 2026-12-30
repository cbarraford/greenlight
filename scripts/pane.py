#!/usr/bin/env python3
"""Agent-facing Basement pane CLI (`greenlight.py pane ...` or `pane.py ...`).

Lets humans, scripts, and coding agents inside Basement inspect panes, split
side-panes, run commands with `--wait`, send input, capture scrollback, wait on
pane states (OSC 7501 or heuristic), emit OSC 7501 status sequences, and install
the bundled agent self-orchestration skill.

Stdlib only. All subcommands support `--json` for structured machine-readable output.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_basement
import app_ui
import diag
import osc

EVENTS_TTL_SECS = 300
MAX_EVENTS = 50
MAX_EVENTS_BYTES = 1 << 20
SKILL_SOURCE = Path(__file__).resolve().parent.parent / "prompts" / "pane-skill.md"


KEY_RE = re.compile(r"(?:[CMS]-)*(?:[!-~]|Up|Down|Left|Right|Enter|Escape|Tab|BTab|BSpace|Space|Home|End|PageUp|PageDown|DC|IC|F[1-9]|F1[0-2])")


def _home(home: Path | str | None = None) -> Path:
    return Path(home) if home is not None else Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def _events_file(home: Path | str | None = None) -> Path:
    return _home(home) / "pane-events.jsonl"


def _events_lock(home: Path | str | None = None) -> Path:
    return _home(home) / ".pane-events.lock"


@contextlib.contextmanager
def _lock_events(home: Path | str | None = None):
    h = _home(home)
    h.mkdir(mode=0o700, parents=True, exist_ok=True)
    lp = _events_lock(home)
    fd = os.open(str(lp), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def enqueue_event(event: dict[str, Any], home: Path | str | None = None) -> None:
    """Append a UI layout event (e.g. live split) under flock for the Basement app to consume."""
    path = _events_file(home)
    with _lock_events(home):
        if path.is_symlink():
            raise OSError(f"refusing symlink events file: {path}")
        rec = {**event, "id": secrets.token_hex(6), "ts": int(time.time() * 1000)}
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def drain_events(home: Path | str | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
    """Atomically read and clear pending Basement UI pane events under flock (O_NOFOLLOW, bounded)."""
    path = _events_file(home)
    if not path.exists():
        return []
    with _lock_events(home):
        if not path.is_file() or path.is_symlink():
            return []
        try:
            fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return []
        try:
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read(MAX_EVENTS_BYTES).decode("utf-8", errors="replace")
        except OSError:
            return []
        finally:
            with contextlib.suppress(OSError):
                path.unlink()
    cutoff = ((time.time() if now is None else now) - EVENTS_TTL_SECS) * 1000
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if isinstance(obj, dict) and int(obj.get("ts") or 0) >= cutoff:
                events.append(obj)
    return events[-MAX_EVENTS:]


def _resolve_target(target: str) -> tuple[str, dict[str, str] | None]:
    """Resolve a session name (`mc-...`), `%pane_id`, or `GREENLIGHT_SESSION` env var."""
    want = (target or os.environ.get("GREENLIGHT_SESSION") or "").strip()
    if not want:
        raise RuntimeError("no target pane specified and GREENLIGHT_SESSION is not set")
    all_panes = ade_basement.panes(cmd=True)
    for p in all_panes:
        if p["handle"] == want or p["session"] == want:
            return p["handle"], p
    raise RuntimeError(f"no Basement pane matching {want!r}")


def _real_path(p: str) -> str:
    try:
        return str(Path(p).expanduser().resolve())
    except OSError:
        return p


def list_panes(workspace: str = "", home: Path | str | None = None) -> list[dict[str, Any]]:
    """Return structured metadata for all live panes on Basement's tmux server."""
    cur_sess = os.environ.get("GREENLIGHT_SESSION", "")
    osc_states = osc.load_all_states(_home(home))
    ws_norm = _real_path(workspace) if workspace else ""
    filtered: list[tuple[dict[str, str], str, str | None, dict[str, Any] | None, str | None, bool]] = []
    need_screen: list[str] = []
    for p in ade_basement.panes(cmd=True):
        cwd = p["cwd"]
        cwd_real = _real_path(cwd) if ws_norm else cwd
        if ws_norm and cwd_real != ws_norm and not cwd_real.startswith(ws_norm + "/"):
            continue
        cmd_name = p.get("cmd", "")
        detected = ade_basement.agent_type(p["title"], cmd_name)
        rec = osc_states.get(p["session"]) or {}
        st_raw = rec.get("status") if isinstance(rec.get("status"), dict) and not osc.is_bare_shell(cmd_name) else None
        if st_raw and detected and st_raw.get("app") and st_raw["app"] != detected:
            st_raw = None
        osc_mapped = osc.status_to_agent_state(st_raw) if st_raw else None
        needs_tail = bool(not osc_mapped and detected and (detected != "claude" or not ("⠀" <= p["title"][:1] <= "⣿")))
        if needs_tail:
            need_screen.append(p["handle"])
        filtered.append((p, cmd_name, detected, st_raw, osc_mapped, needs_tail))
    screens: dict[str, list[str] | None] = {}
    if len(need_screen) > 1:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        with ThreadPoolExecutor(max_workers=min(6, len(need_screen))) as pool:
            screens = dict(zip(need_screen, pool.map(ade_basement.screen, need_screen)))
    elif need_screen:
        screens[need_screen[0]] = ade_basement.screen(need_screen[0])
    out: list[dict[str, Any]] = []
    for p, cmd_name, detected, st_raw, osc_mapped, needs_tail in filtered:
        agent = detected or (st_raw or {}).get("app") or ""
        if osc_mapped:
            state: str | None = osc_mapped
        elif detected:
            tail = screens.get(p["handle"]) if needs_tail else None
            if needs_tail and tail is None:
                continue
            state = ade_basement.state(p["title"], tail, cmd_name)
        else:
            state = "shell" if osc.is_bare_shell(cmd_name) or not cmd_name else "working"
        out.append({
            "session": p["session"],
            "pane_id": p["handle"],
            "cwd": p["cwd"],
            "title": p["title"],
            "cmd": cmd_name,
            "agent": agent,
            "state": state or "shell",
            "osc7501": st_raw,
            "active_at": int(p["at"] or 0) * 1000,
            "current": bool(cur_sess and p["session"] == cur_sess),
        })
    return out


def _attach_recorder_args(session: str, cwd: str) -> list[str]:
    try:
        import pane_log

        pipe_cmd = pane_log.pipe_command(
            str(Path(__file__).resolve().parent.parent),
            str(_home()),
            ade_basement.TMUX_SOCKET,
            session=session,
            cwd=cwd,
            python=sys.executable,
        )
        return [";", "if", "-F", "-t", f"={session}:", "#{pane_pipe}", "", f"pipe-pane -O -t ={session}: " + pane_log.tmux_quote(pipe_cmd)]
    except Exception:
        return []


_POSIX_SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "ksh93", "mksh", "ash", "yash")
_POSIX_SHELL_CASE = "|".join(
    "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in name)
    for name in _POSIX_SHELLS
)


def _wrap_cmd_sh(joined: str, rc_paths: tuple[Path, Path] | None = None) -> str:
    """Build `/bin/sh -c` body dispatching on runtime `$SHELL` (POSIX allowlist, else `/bin/sh -lc`)."""
    # set -m: a plain zsh or bash execs its last command, so nobody gives the terminal back and the shell after it dies
    # DISABLE_AUTO_UPDATE: as ade_basement._spawn
    # Bind _gl_cmd once so tmux's 16 KiB MAX_IMSGSIZE cap isn't halved by duplicating joined across case arms.
    rc_part = ""
    if rc_paths is not None:
        tmp_rc, target = rc_paths
        rc_part = f"rc=$?; printf '%s\\n' \"$rc\" >| {shlex.quote(str(tmp_rc))} && mv {shlex.quote(str(tmp_rc))} {shlex.quote(str(target))}; "
    return (
        f'set -m; sh_bin="${{SHELL:-/bin/sh}}"; _gl_cmd={shlex.quote(joined)}; '
        'case "${SHELL##*/}" in '
        f'{_POSIX_SHELL_CASE}) DISABLE_AUTO_UPDATE=true "$sh_bin" -lic "$_gl_cmd" ;; '
        '*) DISABLE_AUTO_UPDATE=true /bin/sh -lc "$_gl_cmd" ;; '
        f'esac; {rc_part}exec "$sh_bin" -l'
    )


def _spawn_session(
    cwd: str,
    cmd: list[str],
    *,
    wait: bool = False,
    timeout: float = 120.0,
    rc_file: Path | str | None = None,
) -> dict[str, Any]:
    """Start a detached `mc-*` tmux session in `cwd`, optionally running `cmd` and waiting for completion."""
    work_path = Path(cwd).expanduser()
    if not work_path.is_dir():
        raise RuntimeError(f"working directory does not exist: {cwd}")
    work_str = str(work_path)
    session = f"mc-{secrets.token_hex(4)}"
    wait_dir: Path | None = None
    done_file: Path | None = None
    if cmd:
        joined = shlex.join(cmd)
        # Run user command via POSIX /bin/sh outer wrapper so --wait / rc_file rc=$? works regardless of user's $SHELL
        if wait:
            wait_dir = Path(tempfile.mkdtemp(prefix=f"gl-wait-{session}-"))
            os.chmod(wait_dir, 0o700)
            done_file = wait_dir / "rc"
            inner_sh = _wrap_cmd_sh(joined, (wait_dir / "rc.tmp", done_file))
        elif rc_file is not None:
            rc_target = Path(rc_file)
            rc_target.parent.mkdir(parents=True, exist_ok=True)
            inner_sh = _wrap_cmd_sh(joined, (rc_target.with_name(f".{rc_target.name}.{session}.tmp"), rc_target))
        else:
            inner_sh = _wrap_cmd_sh(joined)
    else:
        inner_sh = 'exec "${SHELL:-/bin/sh}" -l'
    shell_cmd = f"cd {shlex.quote(work_str)} || cd; {inner_sh}"  # -c alone: term_bridge._in_dir
    tmux_args = [
        "new-session", "-d", "-s", session, "-c", work_str.replace("#", "##"),  # a format: ade_basement._spawn
        "-e", f"GREENLIGHT_SESSION={session}", "-e", f"GREENLIGHT_TMUX_SOCKET={ade_basement.TMUX_SOCKET}",
        "/bin/sh", "-c", shell_cmd,  # separate words: tmux execs /bin/sh instead of $SHELL -c (term_bridge._pane_argv)
    ]
    tmux_args.extend(_attach_recorder_args(session, work_str))
    try:
        ade_basement.tmux(*tmux_args)
        handle = ade_basement.tmux("display-message", "-p", "-t", f"={session}:", "#{pane_id}").strip()
        result: dict[str, Any] = {"session": session, "pane_id": handle, "cwd": work_str}
        if done_file is not None:
            result.update(_wait_for_rc(done_file, handle, timeout=timeout))
        return result
    finally:
        if wait_dir is not None:
            shutil.rmtree(wait_dir, ignore_errors=True)


def _read_rc_nofollow(path: Path) -> int | None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = fh.read(64).strip()
        return int(raw) if raw.lstrip("-").isdigit() else None
    except OSError:
        return None


def _pane_alive(handle: str) -> bool:
    if not handle:
        return False
    return any(p["handle"] == handle for p in ade_basement.panes())


def _wait_for_rc(done_file: Path, handle: str, *, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.5, timeout)
    exit_code: int | None = None
    exited_early = False
    last_alive_check = 0.0
    while time.monotonic() < deadline:
        rc = _read_rc_nofollow(done_file)
        if rc is not None:
            exit_code = rc
            break
        now = time.monotonic()
        if last_alive_check == 0.0 or now - last_alive_check >= 0.75:
            last_alive_check = now
            if not _pane_alive(handle):
                exited_early = True
                break
        time.sleep(0.15)
    if exit_code is None and not exited_early and not _pane_alive(handle):
        exited_early = True
    output = ""
    if not exited_early:
        with contextlib.suppress(RuntimeError):
            output = capture_pane(handle, lines=200, unwrap=True)["text"]
    return {"exit_code": exit_code, "timed_out": exit_code is None and not exited_early, "exited": exited_early, "output": output}


def split_pane(
    target: str = "",
    *,
    direction: str = "right",
    cwd: str = "",
    cmd: list[str] | None = None,
    wait: bool = False,
    timeout: float = 120.0,
    home: Path | str | None = None,
    rc_file: Path | str | None = None,
) -> dict[str, Any]:
    """Create a sibling session and notify Basement UI to split beside `target`."""
    if direction not in ("right", "down"):
        raise ValueError(f"direction must be 'right' or 'down', got {direction!r}")
    target_session = ""
    target_cwd = cwd
    if target:
        _, info = _resolve_target(target)
        if info:
            target_session = info["session"]
            target_cwd = target_cwd or info["cwd"]
    elif os.environ.get("GREENLIGHT_SESSION"):
        with contextlib.suppress(RuntimeError):
            _, info = _resolve_target("")
            if info:
                target_session = info["session"]
                target_cwd = target_cwd or info["cwd"]
    work_dir = str(Path(target_cwd or os.getcwd()).expanduser())
    res = _spawn_session(work_dir, cmd or [], wait=wait, timeout=timeout, rc_file=rc_file)
    if target_session:
        enqueue_event(
            {"op": "split", "target": target_session, "session": res["session"], "direction": direction, "cwd": work_dir},
            home=home,
        )
    res["target"] = target_session
    res["direction"] = direction
    return res


def send_pane(target: str, text: str, *, enter: bool = False) -> dict[str, Any]:
    """Type text into a target Basement pane; without `enter` it's left at the prompt."""
    if not enter and re.search(r"[\r\n]", text):
        raise ValueError("a line break acts as Enter: pass --enter, or send one line")
    handle, info = _resolve_target(target)
    ade_basement.send(handle, text, enter)
    return {"ok": True, "pane_id": handle, "session": info["session"] if info else ""}


def key_pane(target: str, keys: list[str]) -> dict[str, Any]:
    """Press named keys (tmux's names) in a target Basement pane, in order."""
    bad = [k for k in keys if not KEY_RE.fullmatch(k)]
    if bad or not keys:  # tmux would type an unknown name out as text
        raise ValueError(f"unknown key: {' '.join(bad) or '(none)'}; use Up, Down, Enter, Escape, Tab, BSpace, C-c, …")
    handle, info = _resolve_target(target)
    ade_basement.send_keys(handle, keys)
    return {"ok": True, "pane_id": handle, "session": info["session"] if info else ""}


def capture_pane(target: str, *, lines: int = 200, unwrap: bool = False, ansi: bool = False) -> dict[str, Any]:
    """Capture screen and scrollback from a target Basement pane."""
    handle, info = _resolve_target(target)
    args = ["capture-pane", "-p", "-t", handle, "-S", f"-{max(1, int(lines))}"]
    if unwrap:
        args.append("-J")
    if ansi:
        args.append("-e")
    text = ade_basement.tmux(*args)
    return {"pane_id": handle, "session": info["session"] if info else "", "lines": len(text.splitlines()), "text": text}


def _pane_live_state(handle: str, info: dict[str, str], home: Path) -> tuple[str, dict[str, Any] | None]:
    cmd_name = info.get("cmd", "")
    osc_rec = osc.load_session_state(info["session"], home=home) or {}
    st_raw = osc_rec.get("status") if isinstance(osc_rec.get("status"), dict) and not osc.is_bare_shell(cmd_name) else None
    if st_raw and st_raw.get("state"):
        return str(st_raw["state"]), st_raw
    detected = ade_basement.agent_type(info["title"], cmd_name)
    if detected:
        tail = ade_basement.screen(handle)
        if tail is None:
            return "missing", None
        st = ade_basement.state(info["title"], tail, cmd_name)
        return st or "done", None
    return ("idle" if osc.is_bare_shell(cmd_name) or not cmd_name else "working"), None


def wait_pane(
    target: str,
    *,
    want: str = "done",
    pattern: str = "",
    timeout: float = 120.0,
    interval: float = 0.5,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Wait until a target pane matches state (`done|idle|blocked|waiting|exit|pattern`)."""
    if want == "pattern" and not pattern:
        raise ValueError("--for pattern requires a non-empty --pattern regex")
    try:
        rx = re.compile(pattern) if pattern else None
    except re.error as exc:
        raise ValueError(f"invalid --pattern regex: {exc}") from None
    deadline = time.monotonic() + max(0.5, timeout)
    last_state = ""
    resolved_home = _home(home)
    while time.monotonic() < deadline:
        try:
            handle, info = _resolve_target(target)
        except RuntimeError:
            if want == "exit":
                return {"matched": True, "reason": "exit", "state": "exit"}
            return {"matched": False, "reason": "missing", "state": "missing"}
        assert info is not None
        if want == "pattern" and rx is not None:
            try:
                cap = ade_basement.tmux("capture-pane", "-p", "-J", "-t", handle, "-S", "-120")
            except RuntimeError as e:
                if ade_basement.is_target_gone(e):
                    return {"matched": False, "reason": "missing", "state": "missing"}
                raise
            if rx.search(cap):
                return {"matched": True, "reason": "pattern", "state": "matched", "session": info["session"], "text": cap}
            time.sleep(max(0.05, interval))
            continue
        if want == "exit":
            last_state = "running"
            time.sleep(max(0.05, interval))
            continue
        cur_state, st_raw = _pane_live_state(handle, info, resolved_home)
        if cur_state == "missing":
            return {"matched": False, "reason": "missing", "state": "missing"}
        last_state = cur_state
        if want in ("done", "idle") and cur_state in ("done", "idle"):
            return {"matched": True, "reason": want, "state": cur_state, "session": info["session"]}
        if want in ("blocked", "waiting") and cur_state in ("blocked", "waiting", "error", "failed"):
            return {"matched": True, "reason": want, "state": cur_state, "session": info["session"], "status": st_raw}
        time.sleep(max(0.05, interval))
    return {"matched": False, "reason": "timeout", "state": last_state}


def install_skill(target: str = "all", *, home_dir: Path | None = None) -> dict[str, Any]:
    """Install the bundled Basement pane skill for Claude Code, Codex and Antigravity."""
    if not SKILL_SOURCE.is_file():
        raise RuntimeError(f"bundled skill not found: {SKILL_SOURCE}")
    text = SKILL_SOURCE.read_text(encoding="utf-8")
    root = home_dir or Path.home()
    dests: list[Path] = []
    if target in ("claude", "all"):
        dests.append(root / ".claude" / "skills" / "greenlight-pane" / "SKILL.md")
    if target in ("codex", "all"):
        dests.append(root / ".codex" / "skills" / "greenlight-pane" / "SKILL.md")
    if target in ("agy", "all"):
        dests.append(root / ".gemini" / "config" / "skills" / "greenlight-pane" / "SKILL.md")
    installed: list[str] = []
    for dest in dests:
        if dest.is_symlink() or dest.parent.is_symlink():
            raise OSError(f"refusing symlink skill destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        installed.append(str(dest))
    return {"installed": installed}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pane", description="Control Basement terminal panes from scripts and coding agents.",
                                epilog="Chief only: `app ...` drives the Basement on the user's screen; `on HOST ls|capture|send|key ...` works in another host's terminals.")
    sub = p.add_subparsers(dest="sub", required=True)

    ls_p = sub.add_parser("ls", help="List Basement panes")
    ls_p.add_argument("--workspace", default="")
    ls_p.add_argument("--json", action="store_true")

    new_p = sub.add_parser("new", help="Start a new Basement session")
    new_p.add_argument("--cwd", default="")
    new_p.add_argument("--wait", action="store_true")
    new_p.add_argument("--timeout", type=float, default=120.0)
    new_p.add_argument("--json", action="store_true")
    new_p.add_argument("cmd", nargs=argparse.REMAINDER)

    sp_p = sub.add_parser("split", help="Split beside target pane (defaults to $GREENLIGHT_SESSION)")
    sp_p.add_argument("--target", default="")
    sp_p.add_argument("--direction", choices=("right", "down"), default="right")
    sp_p.add_argument("--cwd", default="")
    sp_p.add_argument("--wait", action="store_true")
    sp_p.add_argument("--timeout", type=float, default=120.0)
    sp_p.add_argument("--json", action="store_true")
    sp_p.add_argument("cmd", nargs=argparse.REMAINDER)

    run_p = sub.add_parser("run", help="Run a command in a split pane (optionally --wait)")
    run_p.add_argument("--target", default="")
    run_p.add_argument("--direction", choices=("right", "down"), default="right")
    run_p.add_argument("--cwd", default="")
    run_p.add_argument("--wait", action="store_true")
    run_p.add_argument("--timeout", type=float, default=120.0)
    run_p.add_argument("--json", action="store_true")
    run_p.add_argument("cmd", nargs=argparse.REMAINDER)

    send_p = sub.add_parser("send", help="Send text to a pane")
    send_p.add_argument("target")
    send_p.add_argument("--text", required=True)
    send_p.add_argument("--enter", action="store_true")
    send_p.add_argument("--json", action="store_true")

    key_p = sub.add_parser("key", help="Press keys in a pane, by tmux name (Up, Down, Enter, Escape, C-c)")
    key_p.add_argument("target")
    key_p.add_argument("keys", nargs="+")
    key_p.add_argument("--json", action="store_true")

    cap_p = sub.add_parser("capture", help="Capture pane screen and scrollback")
    cap_p.add_argument("target", nargs="?", default="")
    cap_p.add_argument("--lines", type=int, default=200)
    cap_p.add_argument("--unwrap", action="store_true")
    cap_p.add_argument("--ansi", action="store_true")
    cap_p.add_argument("--json", action="store_true")

    wt_p = sub.add_parser("wait", help="Wait for a pane to reach a state or match a pattern")
    wt_p.add_argument("target", nargs="?", default="")
    wt_p.add_argument("--for", dest="want", choices=("done", "idle", "blocked", "waiting", "exit", "pattern"), default="done")
    wt_p.add_argument("--pattern", default="")
    wt_p.add_argument("--timeout", type=float, default=120.0)
    wt_p.add_argument("--interval", type=float, default=0.5)
    wt_p.add_argument("--json", action="store_true")

    st_p = sub.add_parser("status", help="Emit an OSC 7501 Program Status sequence")
    st_p.add_argument("--state", required=True, choices=sorted(osc.STATUS_STATES))
    st_p.add_argument("--kind", default="")
    st_p.add_argument("--app", default="")
    st_p.add_argument("--msg", default="")

    sk_p = sub.add_parser("skill", help="Print or install the Basement agent pane skill")
    sk_p.add_argument("--install", choices=("claude", "codex", "agy", "all"), default="")
    sk_p.add_argument("--json", action="store_true")
    return p


def _strip_ddash(cmd: list[str]) -> list[str]:
    return cmd[1:] if cmd and cmd[0] == "--" else cmd


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=1))
        return
    if isinstance(data, list):
        for row in data:
            cur = "*" if row.get("current") else " "
            print(f"{cur} {row['session']:14} {row['pane_id']:5} {row['state']:8} {row['cwd']}  {row['title']}")
    elif isinstance(data, dict) and "text" in data and len(data) <= 4:
        sys.stdout.write(data["text"])
    else:
        print(json.dumps(data, indent=1))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("app", "on", "_ui"):  # Chief, to the Mac app and the hosts it reaches
        return app_ui.main(argv)
    return _pane_main(argv)


def _pane_main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    if args.sub == "status":
        sys.stdout.write(osc.format_status(args.state, kind=args.kind, app=args.app, msg=args.msg))
        sys.stdout.flush()
        return 0
    if args.sub == "skill":
        if args.install:
            res = install_skill(args.install)
            _emit(res, args.json)
        else:
            sys.stdout.write(SKILL_SOURCE.read_text(encoding="utf-8"))
        return 0
    if args.sub == "ls":
        _emit(list_panes(args.workspace), args.json)
        return 0
    if args.sub == "new":
        cwd = str(Path(args.cwd or os.getcwd()).expanduser())
        res = _spawn_session(cwd, _strip_ddash(args.cmd), wait=args.wait, timeout=args.timeout)
        _emit(res, args.json)
        return 0 if not res.get("timed_out") and not res.get("exited") and res.get("exit_code") in (None, 0) else 1
    if args.sub in ("split", "run"):
        cmd = _strip_ddash(args.cmd)
        if args.sub == "run" and not cmd:
            raise RuntimeError("pane run requires a command after --")
        res = split_pane(args.target, direction=args.direction, cwd=args.cwd, cmd=cmd, wait=args.wait, timeout=args.timeout)
        _emit(res, args.json)
        return 0 if not res.get("timed_out") and not res.get("exited") and res.get("exit_code") in (None, 0) else 1
    if args.sub == "send":
        _emit(send_pane(args.target, args.text, enter=args.enter), args.json)
        return 0
    if args.sub == "key":
        _emit(key_pane(args.target, args.keys), args.json)
        return 0
    if args.sub == "capture":
        _emit(capture_pane(args.target, lines=args.lines, unwrap=args.unwrap, ansi=args.ansi), args.json)
        return 0
    if args.sub == "wait":
        res = wait_pane(args.target, want=args.want, pattern=args.pattern, timeout=args.timeout, interval=args.interval)
        _emit(res, args.json)
        return 0 if res.get("matched") else 1
    return 0


if __name__ == "__main__":
    diag.install("pane")
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"pane: {exc}", file=sys.stderr)
        sys.exit(1)
