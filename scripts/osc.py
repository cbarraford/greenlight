#!/usr/bin/env python3
"""Terminal OSC protocol parsers, formatters, and per-session state sidecar for Basement.

Supports:
  - OSC 7501 (Program Status Protocol): state=working|idle|blocked|done|error[:kind=...][:app=...][:msg=<b64>]
  - OSC 7577 (Program Resume Protocol): pid=<int>:time=<int>:argv=<b64,...>[:mac=<hex>]
  - OSC 133 / 633 (Semantic Prompt Marks): A (prompt start), B (command start), C (output start), D (command done)
  - OSC 8 (Hyperlinks): 8;<params>;<uri>

Stdlib only. State files live under `$GREENLIGHT_HOME/pane-state/<session>.json` (0600, atomic replace).
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
OSC_COMPLETE_RE = re.compile(r"\x1b\](\d+);([^\x07\x1b]*)(?:\x07|\x1b\\)")
OSC_TRAILING_RE = re.compile(r"(?:\x1b\][^\x07\x1b]*\x1b?|\x1b)$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
RESUME_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
SAFE_VIM_SESSION_RE = re.compile(r"^/[\w./@+-]{1,400}\.vim$")

STATUS_STATES = frozenset({"idle", "working", "blocked", "done", "error", "failed"})
STATUS_KINDS = frozenset({"permission", "question", "auth", "input", "review", "confirm", "other"})
RESUME_ALLOWLIST = frozenset({"claude", "codex", "agy", "gemini", "opencode", "pi", "nvim", "vim"})
BARE_SHELLS = frozenset({"sh", "bash", "zsh", "fish", "csh", "tcsh", "ksh", "dash", "nu", "xonsh"})

MAX_MSG_LEN = 240
MAX_RESUME_ARGS = 4
MAX_RESUME_ARG_LEN = 512
MAX_CARRY = 16384
MAX_STATE_BYTES = 65536
STATE_TTL_SECS = 7 * 86400
STATUS_TTL_SECS = 6 * 3600


def is_bare_shell(cmd: str) -> bool:
    """True when `cmd` (tmux `#{pane_current_command}`) is an interactive shell rather than an app/agent."""
    name = os.path.basename((cmd or "").strip()).lstrip("-").lower()
    return name in BARE_SHELLS


def _b64_decode(raw: str, max_bytes: int = 1024) -> str | None:
    s = raw.strip()
    if not s or len(s) > max_bytes * 2:
        return None
    s = s.replace("-", "+").replace("_", "/")
    pad = "=" * (-len(s) % 4)
    try:
        data = base64.b64decode(s + pad, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(data) > max_bytes:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _b64_encode(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _parse_kv(payload: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in payload.split(":"):
        if "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip().lower()
        if k and k not in out:
            out[k] = v.strip()
    return out


def parse_status(payload: str) -> dict[str, Any] | None:
    """Parse an OSC 7501 Program Status payload into a validated dict, or None."""
    kv = _parse_kv(payload)
    state = kv.get("state", "").lower()
    if state not in STATUS_STATES:
        return None
    if state == "failed":
        state = "error"
    out: dict[str, Any] = {"state": state}
    kind = kv.get("kind", "").lower()
    if kind and TOKEN_RE.fullmatch(kind):
        out["kind"] = kind if kind in STATUS_KINDS else "other"
    app = kv.get("app", "").lower()
    if app and TOKEN_RE.fullmatch(app):
        out["app"] = app
    if "msg" in kv:
        decoded = _b64_decode(kv["msg"], max_bytes=1024)
        if decoded is not None:
            clean = " ".join(CTRL_RE.sub(" ", decoded).split())[:MAX_MSG_LEN]
            if clean:
                out["msg"] = clean
    return out


def format_status(state: str, *, kind: str = "", app: str = "", msg: str = "") -> str:
    """Build an OSC 7501 escape sequence string."""
    st = state.strip().lower()
    if st not in STATUS_STATES:
        raise ValueError(f"invalid OSC 7501 state: {state!r}")
    parts = [f"state={st}"]
    if kind:
        k = kind.strip().lower()
        if k not in STATUS_KINDS:
            raise ValueError(f"invalid OSC 7501 kind: {kind!r}")
        parts.append(f"kind={k}")
    if app:
        a = app.strip().lower()
        if not TOKEN_RE.fullmatch(a):
            raise ValueError(f"invalid OSC 7501 app: {app!r}")
        parts.append(f"app={a}")
    if msg:
        clean = " ".join(CTRL_RE.sub(" ", msg).split())[:MAX_MSG_LEN]
        if clean:
            parts.append(f"msg={_b64_encode(clean)}")
    return "\x1b]7501;" + ":".join(parts) + "\x1b\\"


def status_to_agent_state(status: dict[str, Any]) -> str | None:
    """Map an OSC 7501 status dict to Basement/Orca agent state: working, waiting, or done."""
    st = (status or {}).get("state", "")
    if st == "working":
        return "working"
    if st in ("blocked", "error", "failed"):
        return "waiting"
    if st in ("done", "idle"):
        return "done"
    return None


def finish_transition(prev: str | None, new: str | None) -> str | None:
    """`done` or `waiting` when an agent pane stops working (working → done/waiting), else None.
    The edge a micro-tick fires on: a pane already done redrawing `done` never fires again."""
    if prev == "working" and new in ("done", "waiting"):
        return new
    return None


def compute_resume_mac(secret: str, pid: int, ts: int, argv_b64: str) -> str:
    """Compute HMAC-SHA256 over the canonical OSC 7577 resume fields."""
    body = f"pid={pid}:time={ts}:argv={argv_b64}".encode()
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _valid_safe_args(exe: str, rest: list[str]) -> bool:
    """Strictly allow only safe resume-only flags per allowlisted binary (never -c/--cmd/--dangerously-*)."""
    if not rest:
        return True
    if exe == "claude":
        if rest in (["--continue"], ["-c"], ["--resume"]):
            return True
        return len(rest) == 2 and rest[0] in ("--resume", "-r") and bool(RESUME_ID_RE.fullmatch(rest[1]))
    if exe == "codex":
        if rest in (["resume", "--last"], ["resume"]):
            return True
        return len(rest) == 2 and rest[0] == "resume" and bool(RESUME_ID_RE.fullmatch(rest[1]))
    if exe in ("nvim", "vim"):
        if len(rest) == 2 and rest[0] == "-S":
            p = rest[1]
            return bool(SAFE_VIM_SESSION_RE.fullmatch(p)) and ".." not in p.split("/")
        return False
    # agy, gemini, opencode, pi
    if rest in (["--resume"], ["--continue"]):
        return True
    return len(rest) == 2 and rest[0] == "--resume" and bool(RESUME_ID_RE.fullmatch(rest[1]))


def validate_resume_argv(argv: list[str]) -> list[str] | None:
    """Validate an OSC 7577 argv list: bare allowlisted executable name + safe resume-only flags."""
    if not isinstance(argv, list) or not argv or len(argv) > MAX_RESUME_ARGS:
        return None
    cleaned: list[str] = []
    for arg in argv:
        if not isinstance(arg, str) or not arg or len(arg) > MAX_RESUME_ARG_LEN or CTRL_RE.search(arg):
            return None
        cleaned.append(arg)
    # Require bare executable name only (no path separators: prevents /tmp/vim or repo-local binary spoofing)
    if "/" in cleaned[0] or "\\" in cleaned[0]:
        return None
    exe = cleaned[0].lower()
    if exe not in RESUME_ALLOWLIST:
        return None
    if not _valid_safe_args(exe, cleaned[1:]):
        return None
    return [exe, *cleaned[1:]]


def parse_resume(payload: str, *, secret: str | None = None) -> dict[str, Any] | None:
    """Parse and validate an OSC 7577 Program Resume payload, or return None."""
    kv = _parse_kv(payload)
    raw_argv = kv.get("argv", "")
    if not raw_argv:
        return None
    pid_s, time_s = kv.get("pid", ""), kv.get("time", "")
    if not pid_s.isdigit() or not time_s.isdigit():
        return None
    pid, ts = int(pid_s), int(time_s)
    args: list[str] = []
    for item in raw_argv.split(","):
        dec = _b64_decode(item, max_bytes=MAX_RESUME_ARG_LEN)
        if dec is None:
            return None
        args.append(dec)
    valid_argv = validate_resume_argv(args)
    if not valid_argv:
        return None
    mac = kv.get("mac", "").lower()
    verified = False
    if secret:
        expected = compute_resume_mac(secret, pid, ts, raw_argv)
        if not mac or not hmac.compare_digest(mac, expected):
            return None
        verified = True
    return {"pid": pid, "time": ts, "argv": valid_argv, "exe": valid_argv[0], "verified": verified}


def format_resume(argv: list[str], *, pid: int, ts: int | None = None, secret: str = "") -> str:
    """Build an OSC 7577 Program Resume escape sequence."""
    valid_argv = validate_resume_argv(argv)
    if not valid_argv:
        raise ValueError(f"disallowed or invalid resume argv: {argv!r}")
    stamp = int(time.time()) if ts is None else int(ts)
    encoded = ",".join(_b64_encode(a) for a in valid_argv)
    parts = [f"pid={int(pid)}", f"time={stamp}", f"argv={encoded}"]
    if secret:
        parts.append(f"mac={compute_resume_mac(secret, int(pid), stamp, encoded)}")
    return "\x1b]7577;" + ":".join(parts) + "\x1b\\"


def parse_prompt_mark(payload: str) -> dict[str, Any] | None:
    """Parse an OSC 133 / 633 semantic prompt mark (A, B, C, D[;exit_code])."""
    parts = payload.split(";")
    mark = parts[0].strip().upper()
    if mark not in ("A", "B", "C", "D"):
        return None
    out: dict[str, Any] = {"mark": mark}
    if mark == "D" and len(parts) > 1 and re.fullmatch(r"-?\d+", parts[1].strip()):
        out["exit_code"] = int(parts[1].strip())
    return out


def parse_hyperlink(payload: str) -> dict[str, str] | None:
    """Parse an OSC 8 hyperlink payload (`params;uri`). Empty URI closes the link."""
    if ";" not in payload:
        return None
    params, _, uri = payload.partition(";")
    uri = uri.strip()
    if uri and CTRL_RE.search(uri):
        return None
    return {"params": params, "uri": uri}


def extract_osc_events(text: str, carry: str = "", *, resume_secret: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Extract recognized OSC events (7501, 7577, 133/633, 8) from a PTY chunk with carry support."""
    buf = (carry + text) if carry else text
    new_carry = ""
    tail = OSC_TRAILING_RE.search(buf)
    if tail and len(tail.group(0)) <= MAX_CARRY:
        new_carry = tail.group(0)
        buf = buf[: tail.start()]
    events: list[dict[str, Any]] = []
    for m in OSC_COMPLETE_RE.finditer(buf):
        code, payload = m.group(1), m.group(2)
        if code == "7501":
            if parsed := parse_status(payload):
                events.append({"osc": 7501, **parsed})
        elif code == "7577":
            if parsed := parse_resume(payload, secret=resume_secret):
                events.append({"osc": 7577, **parsed})
        elif code in ("133", "633"):
            if parsed := parse_prompt_mark(payload):
                events.append({"osc": int(code), **parsed})
        elif code == "8":
            if parsed := parse_hyperlink(payload):
                events.append({"osc": 8, **parsed})
    return events, new_carry


def state_dir(home: Path | str | None = None) -> Path:
    base = Path(home) if home is not None else Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
    return base / "pane-state"


def _valid_session(name: str) -> str:
    if not name or name.startswith(".") or ".." in name or not SESSION_RE.fullmatch(name):
        raise ValueError(f"invalid session name: {name!r}")
    return name


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            return None
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _ensure_state_dir(home: Path | str | None = None) -> Path:
    d = state_dir(home)
    if d.is_symlink():
        raise OSError(f"refusing symlink state dir: {d}")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def save_session_state(session: str, update: dict[str, Any], home: Path | str | None = None) -> dict[str, Any]:
    """Merge `update` into `$GREENLIGHT_HOME/pane-state/<session>.json` atomically under flock (0600)."""
    sess = _valid_session(session)
    d = _ensure_state_dir(home)
    path = d / f"{sess}.json"
    if path.is_symlink():
        raise OSError(f"refusing symlink state file: {path}")
    lock_path = d / f".{sess}.lock"
    lfd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        cur = _read_json_safe(path) or {}
        now_ms = int(time.time() * 1000)
        merged = {**cur, **update, "session": sess, "updated_at": now_ms}
        if "status" in update:
            if update["status"] is None:
                merged.pop("status", None)
                merged.pop("status_at", None)
            else:
                merged["status_at"] = now_ms
        tmp = d / f".{sess}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
        tfd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(tfd, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        return merged
    finally:
        with contextlib.suppress(OSError):
            os.close(lfd)


def load_session_state(
    session: str,
    home: Path | str | None = None,
    *,
    max_age_secs: float = STATE_TTL_SECS,
    status_max_age_secs: float = STATUS_TTL_SECS,
) -> dict[str, Any] | None:
    """Read a session's OSC state sidecar with TTL enforcement, or None if missing/expired."""
    try:
        sess = _valid_session(session)
    except ValueError:
        return None
    data = _read_json_safe(state_dir(home) / f"{sess}.json")
    if not data:
        return None
    now_ms = time.time() * 1000
    if int(data.get("updated_at") or 0) < now_ms - max_age_secs * 1000:
        return None
    if "status" in data:
        st_at = int(data.get("status_at") or data.get("updated_at") or 0)
        if st_at < now_ms - status_max_age_secs * 1000:
            data = {k: v for k, v in data.items() if k not in ("status", "status_at")}
    return data


def load_all_states(home: Path | str | None = None, *, max_age_secs: float = STATE_TTL_SECS) -> dict[str, dict[str, Any]]:
    """Return `{session: state_dict}` for every fresh sidecar under `$GREENLIGHT_HOME/pane-state/`."""
    d = state_dir(home)
    if not d.is_dir() or d.is_symlink():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in d.iterdir():
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith(".json"):
            continue
        stem = entry.name[:-5]
        data = load_session_state(stem, home=home, max_age_secs=max_age_secs)
        if data:
            out[stem] = data
    return out


def remove_session_state(session: str, home: Path | str | None = None) -> None:
    """Remove a closed session's OSC state sidecar and lock file if present."""
    with contextlib.suppress(ValueError, OSError):
        sess = _valid_session(session)
        d = state_dir(home)
        for p in (d / f"{sess}.json", d / f".{sess}.lock"):
            if p.is_file() and not p.is_symlink():
                p.unlink()


def prune_states(keep: set[str] | None = None, home: Path | str | None = None, *, max_age_secs: float = STATE_TTL_SECS) -> int:
    """Remove stale or dead session state sidecars under `$GREENLIGHT_HOME/pane-state/`."""
    d = state_dir(home)
    if not d.is_dir() or d.is_symlink():
        return 0
    keep = keep or set()
    cutoff = time.time() - max_age_secs
    removed = 0
    for entry in d.iterdir():
        if entry.is_symlink() or not entry.is_file() or not entry.name.endswith(".json"):
            continue
        stem = entry.name[:-5]
        if stem in keep:
            continue
        try:
            mt = entry.stat().st_mtime
        except OSError:
            continue
        if mt < cutoff or keep:
            remove_session_state(stem, home=home)
            removed += 1
    return removed
