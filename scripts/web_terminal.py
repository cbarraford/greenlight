#!/usr/bin/env python3
"""Optional read-only web server for Greenlight's terminal (`app/terminal.html`) over a private network.

    web_terminal.py init-token [--rotate]        Create $GREENLIGHT_HOME/web-terminal.token (0600)
    web_terminal.py check [--json]               Check config, bind guardrails, token, and tmux (never prints token)
    web_terminal.py serve [--bind ADDR] [--port N] [--socket SOCK] [--poll-ms N] [--scrollback N]
                                                 Serve terminal.html read-only over loopback or Tailscale/private IP

Off unless config.json says so:
  "web_terminal": {
    "enabled": true,
    "bind": "127.0.0.1",
    "port": 8788,
    "allow_private_lan": false,
    "require_auth": true,
    "session_ttl_secs": 43200
  }

Guardrails (fail closed):
- Never binds to 0.0.0.0, ::, link-local, or any public/global IP address.
- Allows loopback (127.0.0.1 / ::1) and Tailscale CGNAT/ULA (100.64.0.0/10, fd7a:115c:a1e0::/48) by default;
  RFC 1918 / ULA private LAN addresses require explicit `"allow_private_lan": true`.
- Refuses any non-loopback bind without a configured >=24-char auth token (`GREENLIGHT_WEB_TERMINAL_TOKEN` or
  0600 file `$GREENLIGHT_HOME/web-terminal.token`), regardless of `require_auth`.
- Verifies peer IP, Host header (DNS rebinding guard), and auth (HttpOnly SameSite=Strict HMAC session cookie
  or `Authorization: Bearer <token>`) on every request; rate-limits failed logins per peer IP.
- Strictly read-only: exposes zero input/resize/kill/create/mutate endpoints and runs only read-only tmux
  queries (`list-panes`, `capture-pane`, `display-message`), so phone viewing never resizes desktop tmux panes.

Stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import hmac
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ade_basement  # noqa: E402
import bins  # noqa: E402
import diag  # noqa: E402
from _gl.quick_http import QuickHTTPServer  # noqa: E402

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_TTL = 12 * 3600
DEFAULT_POLL_MS = 400
MAX_POLL_MS = 1500
DEFAULT_SCROLLBACK = 500
MAX_SCROLLBACK = 5000
MAX_HISTORY_BYTES = 2_000_000
MAX_LOGIN_BODY = 4096
MAX_STREAMS = 32
HEARTBEAT_SECS = 15.0
STATE_CACHE_SECS = 2.0
MIN_TOKEN_LEN = 24
TOKEN_ENV = "GREENLIGHT_WEB_TERMINAL_TOKEN"  # noqa: S105 - env var name, not a secret
COOKIE_NAME = "gl_wt"
COOKIE_PURPOSE = b"greenlight-web-terminal-cookie-v1"
RATE_WINDOW_SECS = 60.0
RATE_MAX_FAILS = 10
_TREES_LOCK = threading.Lock()

TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
ULA_V6 = ipaddress.ip_network("fc00::/7")

SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
SOCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
SEP = "\t"

TERMINAL_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src https: data: blob:; "
    "connect-src 'self' data: blob:; "
    "font-src data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)
LOGIN_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def gl_home() -> Path:
    return Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")


def token_path() -> Path:
    return gl_home() / "web-terminal.token"


def load_config() -> dict[str, Any]:
    path = gl_home() / "config.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    wt = raw.get("web_terminal")
    return wt if isinstance(wt, dict) else {}


def _config_problem() -> str:
    """Why config.json can't be read, or "": a typo in it must not look like web_terminal being off."""
    path = gl_home() / "config.json"
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        return f"can't read {path}: {exc}"
    return ""


def _normalize_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def ip_zone(raw: str) -> str:
    """Classify an IP address: loopback, tailscale, private_lan, or forbidden."""
    ip = _normalize_ip(raw)
    if ip is None:
        return "forbidden"
    if ip.is_loopback:
        return "loopback"
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
        return "forbidden"
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in TAILSCALE_V4:
            return "tailscale"
        if any(ip in net for net in RFC1918_NETS):
            return "private_lan"
        return "forbidden"
    if ip in TAILSCALE_V6:
        return "tailscale"
    if ip in ULA_V6:
        return "private_lan"
    return "forbidden"


def resolve_tailscale_ip() -> str:
    """Return this host's Tailscale IPv4 (or IPv6) via `tailscale ip`."""
    ts_bin = bins.find("tailscale") or shutil.which("tailscale")
    if not ts_bin:
        raise ValueError("tailscale CLI not found: bind explicitly to 127.0.0.1 or your Tailscale IP")
    for flag in ("-4", "-6"):
        try:
            r = subprocess.run([ts_bin, "ip", flag], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"tailscale ip failed: {type(exc).__name__}") from None
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                cand = line.strip()
                if ip_zone(cand) == "tailscale":
                    return cand
    raise ValueError("no active Tailscale IP found: check `tailscale status` or bind to 127.0.0.1")


def validate_bind(addr: str, *, allow_private_lan: bool = False) -> tuple[str, str]:
    """Validate and normalize a bind address -> (ip_str, zone). Refuses wildcard/public/unsafe addresses."""
    raw = (addr or "").strip()
    if not raw:
        raise ValueError("refusing empty bind address: use 127.0.0.1, ::1, or a Tailscale IP")
    if raw.lower() == "localhost":
        return "127.0.0.1", "loopback"
    if raw.lower() == "tailscale":
        return resolve_tailscale_ip(), "tailscale"
    zone = ip_zone(raw)
    if zone == "loopback":
        return str(_normalize_ip(raw)), zone
    if zone == "tailscale":
        return str(_normalize_ip(raw)), zone
    if zone == "private_lan":
        if allow_private_lan:
            return str(_normalize_ip(raw)), zone
        raise ValueError(
            f"refusing private LAN bind {raw!r} without web_terminal.allow_private_lan=true "
            "(prefer 127.0.0.1 + `tailscale serve` or your Tailscale IP)"
        )
    raise ValueError(
        f"refusing unsafe bind address {raw!r}: only loopback (127.0.0.1 / ::1), Tailscale "
        "(100.64.0.0/10), or explicitly allowed private LAN interfaces are permitted"
    )


def is_allowed_peer(peer: str, *, allow_private_lan: bool = False) -> bool:
    zone = ip_zone(peer)
    if zone in ("loopback", "tailscale"):
        return True
    return zone == "private_lan" and allow_private_lan


def valid_session(name: str) -> str | None:
    if not isinstance(name, str) or name.startswith("gl-warm-") or not SESSION_RE.fullmatch(name):
        return None
    return name


def valid_socket(name: str) -> str:
    if not isinstance(name, str) or not SOCKET_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid tmux socket: {name!r}")
    return name


def load_token() -> tuple[bytes | None, str]:
    """Return (token_bytes, reason). Rejects symlinks, weak permissions, non-UTF-8, and short tokens."""
    env_tok = os.environ.get(TOKEN_ENV, "").strip()
    if env_tok:
        if len(env_tok) < MIN_TOKEN_LEN:
            return None, "token_too_short"
        return env_tok.encode(), "env"
    p = token_path()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(p), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if p.is_symlink() or exc.errno == errno.ELOOP:
            return None, "token_symlink"
        return None, "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not_file"
        if stat.S_IMODE(st.st_mode) & 0o077:
            return None, "insecure_perms"
        if st.st_size > 4096 or len(data := os.read(fd, 4097)) > 4096:
            return None, "unreadable"
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)
    try:
        raw = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, "unreadable"
    if len(raw) < MIN_TOKEN_LEN:
        return None, "token_too_short"
    return raw.encode(), "file"


def init_token(*, rotate: bool = False) -> tuple[Path, bool]:
    """Create a 0600 random auth token file if missing (or when rotate=True). Returns (path, created)."""
    p = token_path()
    if p.is_symlink():
        raise ValueError(f"refusing symlink token path: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        st = p.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular token path: {p}")
        if not rotate:
            os.chmod(p, 0o600)
            return p, False
    tok = secrets.token_urlsafe(32)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            os.write(fd, (tok + "\n").encode())
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return p, True


def _cookie_key(token: bytes) -> bytes:
    return hmac.new(token, COOKIE_PURPOSE, hashlib.sha256).digest()


def mint_cookie(token: bytes, ttl: int = DEFAULT_TTL, *, now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + max(60, ttl))
    nonce = secrets.token_hex(16)
    payload = f"{exp}.{nonce}".encode("ascii")
    sig = hmac.new(_cookie_key(token), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{nonce}.{sig}"


def verify_cookie(cookie_val: str, token: bytes, *, now: float | None = None) -> bool:
    if not cookie_val or not token:
        return False
    parts = cookie_val.split(".")
    if len(parts) != 3:
        return False
    exp_s, nonce, sig = parts
    if not (exp_s.isascii() and exp_s.isdigit()) or len(nonce) != 32 or len(sig) != 64:
        return False
    if int(exp_s) <= int(time.time() if now is None else now):
        return False
    payload = f"{exp_s}.{nonce}".encode("ascii")
    want = hmac.new(_cookie_key(token), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want)


def _iter_cookie_values(headers: Any, name: str) -> list[str]:
    raw_list: list[str]
    if hasattr(headers, "get_all"):
        raw_list = [str(v) for v in (headers.get_all("Cookie") or ()) if v]
    else:
        single = headers.get("Cookie") or ""
        raw_list = [str(single)] if single else []
    vals: list[str] = []
    for header in raw_list:
        for chunk in header.split(";"):
            k, sep, v = chunk.partition("=")
            if sep and k.strip() == name:
                vals.append(v.strip().strip('"'))
    return vals


def verify_auth(headers: Any, token: bytes | None, *, require_auth: bool, now: float | None = None) -> bool:
    if not require_auth:
        return True
    if not token:
        return False
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        cand = auth[7:].strip().encode()
        if cand and hmac.compare_digest(cand, token):
            return True
    return any(verify_cookie(val, token, now=now) for val in _iter_cookie_values(headers, COOKIE_NAME))


def _extract_host(host_header: str) -> str:
    h = (host_header or "").strip()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end].lower() if end > 0 else ""
    return h.split(":", 1)[0].lower()


def is_allowed_host(
    host_header: str,
    *,
    bind_addr: str,
    allow_private_lan: bool = False,
    allowed_hosts: tuple[str, ...] = (),
) -> bool:
    """Reject DNS-rebinding Host headers; permit localhost, bound IP, Tailscale hosts/IPs, and configured hosts."""
    host = _extract_host(host_header)
    if not host:
        return False
    if host in ("localhost", bind_addr.lower()):
        return True
    local_hn = socket.gethostname().lower()
    if local_hn and (host == local_hn or host == local_hn.split(".", 1)[0]):
        return True
    if host.endswith(".ts.net") and len(host) > len(".ts.net") and re.fullmatch(r"[a-z0-9.-]+", host):
        return True
    if host in {h.lower() for h in allowed_hosts}:
        return True
    zone = ip_zone(host)
    if zone in ("loopback", "tailscale"):
        return True
    return zone == "private_lan" and allow_private_lan


class LoginRateLimiter:
    """In-memory per-peer sliding-window failure limiter for /auth/login."""

    def __init__(self, max_fails: int = RATE_MAX_FAILS, window: float = RATE_WINDOW_SECS) -> None:
        self.max_fails = max_fails
        self.window = window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, peer: str, now: float) -> list[float]:
        cutoff = now - self.window
        arr = [t for t in self._fails.get(peer, ()) if t > cutoff]
        if arr:
            self._fails[peer] = arr
        else:
            self._fails.pop(peer, None)
        return arr

    def blocked(self, peer: str, *, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            return len(self._prune(peer, t)) >= self.max_fails

    def record_failure(self, peer: str, *, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        with self._lock:
            arr = self._prune(peer, t)
            arr.append(t)
            self._fails[peer] = arr
            if len(self._fails) > 1024:
                self._fails = {k: v for k, v in self._fails.items() if v and v[-1] > t - self.window}

    def clear(self, peer: str) -> None:
        with self._lock:
            self._fails.pop(peer, None)


# ---- Read-only tmux queries


def _run_tmux_ro(socket_name: str, args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    """Run strictly read-only tmux query commands."""
    if not args or args[0] not in ("list-panes", "capture-pane", "display-message"):
        raise ValueError(f"non-read-only tmux command refused: {args[:1]!r}")
    exe = bins.find("tmux") or "tmux"
    env = dict(os.environ)
    env.pop("GREENLIGHT_RUN", None)
    try:
        p = subprocess.run([exe, "-u", "-L", socket_name, *args], capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout, p.stderr
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        return 127, "", type(exc).__name__


def list_live_sessions(socket_name: str) -> list[dict[str, Any]]:
    """List active tmux sessions on Greenlight's socket (first pane per session, excluding gl-warm-*)."""
    # Put #{pane_title} last so split(SEP, 8) preserves titles even if they contain a literal tab.
    fmt = SEP.join((
        "#{session_name}",
        "#{pane_id}",
        "#{pane_current_path}",
        "#{pane_current_command}",
        "#{window_activity}",
        "#{session_created}",
        "#{pane_width}",
        "#{pane_height}",
        "#{pane_title}",
    ))
    rc, out, _ = _run_tmux_ro(socket_name, ["list-panes", "-a", "-F", fmt])
    if rc != 0 or not out:
        return []
    host_name = socket.gethostname()
    seen: set[str] = set()
    sessions: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split(SEP, 8)
        if len(parts) != 9:
            continue
        sess, pane_id, cwd, cmd, at_s, created_s, cols_s, rows_s, title = parts
        if not valid_session(sess) or sess in seen:
            continue
        seen.add(sess)
        clean_title = "" if title.strip() == host_name else title
        sessions.append({
            "session": sess,
            "paneId": pane_id,
            "cwd": cwd,
            "title": clean_title or cmd or sess,
            "cmd": cmd,
            "at": int(at_s) if at_s.isdigit() else 0,
            "created": int(created_s) if created_s.isdigit() else 0,
            "cols": int(cols_s) if cols_s.isdigit() else 80,
            "rows": int(rows_s) if rows_s.isdigit() else 24,
        })
    sessions.sort(key=lambda s: (-int(s.get("at") or 0), str(s["session"])))
    return sessions


def format_capture_ansi(raw: str) -> str:
    """Trim trailing blank screen rows and normalize newlines to CRLF for ghostty-web."""
    lines = [ln.rstrip("\r") for ln in raw.split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""
    return "\r\n".join(lines) + "\x1b[0m"


def capture_session(socket_name: str, session: str, scrollback: int = DEFAULT_SCROLLBACK) -> dict[str, Any] | None:
    """Capture a single live tmux session's ANSI output + metadata (strictly read-only)."""
    sess = valid_session(session)
    if not sess:
        return None
    limit = max(50, min(int(scrollback), MAX_SCROLLBACK))
    target = f"={sess}:"
    rc, out, _ = _run_tmux_ro(socket_name, ["capture-pane", "-p", "-e", "-J", "-S", f"-{limit}", "-t", target])
    if rc != 0:
        return None
    meta_fmt = SEP.join(("#{pane_width}", "#{pane_height}", "#{pane_current_command}", "#{pane_current_path}", "#{pane_title}"))
    mrc, mout, _ = _run_tmux_ro(socket_name, ["display-message", "-p", "-t", target, meta_fmt])
    cols, rows, title, cmd, cwd = 80, 24, "", "", ""
    if mrc == 0 and mout:
        mp = mout.rstrip("\n").split(SEP, 4)
        if len(mp) == 5:
            cols = int(mp[0]) if mp[0].isdigit() else 80
            rows = int(mp[1]) if mp[1].isdigit() else 24
            cmd, cwd, title = mp[2], mp[3], mp[4]
    ansi = format_capture_ansi(out)
    digest = hashlib.blake2b(
        f"{cols}x{rows}|{title}|{cmd}\n{ansi}".encode("utf-8", errors="replace"),
        digest_size=12,
    ).hexdigest()
    return {
        "session": sess,
        "ansi": ansi,
        "cols": cols,
        "rows": rows,
        "title": title,
        "cmd": cmd,
        "cwd": cwd,
        "hash": digest,
        "ts": int(time.time()),
    }


def capture_history(socket_name: str, session: str) -> str | None:
    """Capture unwrapped plain-text scrollback for read-only Find History (capped at 2 MB)."""
    sess = valid_session(session)
    if not sess:
        return None
    rc, out, _ = _run_tmux_ro(socket_name, ["capture-pane", "-p", "-J", "-S", "-10000", "-t", f"={sess}:"])
    if rc != 0:
        return None
    raw = out.encode("utf-8", errors="replace")
    if len(raw) > MAX_HISTORY_BYTES:
        raw = raw[-MAX_HISTORY_BYTES:]
    return raw.decode("utf-8", errors="replace")


def match_workspace(cwd: str, session: str, trees: list[dict[str, Any]]) -> str:
    """Associate a live tmux session with its workspace path ("" for host/local shells)."""
    for w in trees:
        path = w.get("path")
        if not isinstance(path, str) or not path:
            continue
        resume = w.get("resume")
        if isinstance(resume, dict) and resume.get("session") == session:
            return path
        ag_sessions = w.get("agentSessions")
        if isinstance(ag_sessions, list) and session in ag_sessions:
            return path
    best = ""
    norm_cwd = os.path.normpath(cwd) if cwd else ""
    if not norm_cwd:
        return ""
    for w in trees:
        path = w.get("path")
        if not isinstance(path, str) or not path:
            continue
        norm_p = os.path.normpath(path)
        if (norm_cwd == norm_p or norm_cwd.startswith(norm_p + os.sep)) and len(norm_p) > len(best):
            best = path
    return best


def build_state_payload(socket_name: str, *, include_trees: bool = True) -> dict[str, Any]:
    """Build the read-only `/api/state` JSON payload combining workspaces and active tmux sessions."""
    workspaces: dict[str, Any] = {"trees": [], "listOk": False, "panes": {}, "ts": int(time.time())}
    if include_trees:
        try:
            import dash  # noqa: PLC0415

            with _TREES_LOCK:
                prev_sock = ade_basement.TMUX_SOCKET
                ade_basement.TMUX_SOCKET = socket_name
                try:
                    tp = dash.trees_payload(drain_pane_events=False)
                finally:
                    ade_basement.TMUX_SOCKET = prev_sock
            if isinstance(tp, dict):
                workspaces = {k: v for k, v in tp.items() if k != "pane_events"}
        except Exception as exc:  # noqa: BLE001
            diag.event("web_terminal", op="state", outcome="trees_fallback", **diag.failure(exc))
    else:
        workspaces["listOk"] = True
    raw_trees = workspaces.get("trees")
    trees: list[dict[str, Any]] = [w for w in raw_trees if isinstance(w, dict)] if isinstance(raw_trees, list) else []
    raw_panes = workspaces.get("panes")
    pane_states: dict[str, Any] = raw_panes if isinstance(raw_panes, dict) else {}
    live = list_live_sessions(socket_name)
    enriched: list[dict[str, Any]] = []
    for s in live:
        sess = str(s["session"])
        ws = match_workspace(str(s.get("cwd") or ""), sess, trees)
        raw_pinfo = pane_states.get(sess)
        pinfo = raw_pinfo if isinstance(raw_pinfo, dict) else {}
        enriched.append({
            **s,
            "ws": ws,
            "state": str(pinfo.get("state") or "live"),
        })
    return {
        "readOnly": True,
        "host": socket.gethostname(),
        "ts": int(time.time()),
        "workspaces": workspaces,
        "sessions": enriched,
    }


def render_login_page(*, error: str = "") -> bytes:
    err_html = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Greenlight · Read-only terminal</title>
<style>
:root{{color-scheme:dark;--bg:#1E1E1E;--sf:#282828;--fg:#EEEEEE;--dim:#BEBEBE;--line:#555555;--acc:#05893E;--acc-h:#289A4E;--err:#FFA098;--err-bg:#4A2321}}
@media (prefers-color-scheme:light){{:root{{color-scheme:light;--bg:#F9F9F9;--sf:#FFFFFF;--fg:#1E1E1E;--dim:#636363;--line:#CECECE;--acc:#00823A;--acc-h:#007433;--err:#B02A2D;--err-bg:#FFEEEC}}}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100dvh;display:grid;place-items:center;padding:24px;background:var(--bg);color:var(--fg);font:400 14px/20px -apple-system,BlinkMacSystemFont,system-ui,sans-serif}}
main{{width:100%;max-width:360px;padding:24px;border-radius:12px;background:var(--sf);box-shadow:0 0 0 1px var(--line)}}
h1{{margin:0 0 6px;font:600 17px/22px inherit}}
p.sub{{margin:0 0 18px;color:var(--dim);font-size:13px}}
label{{display:block;margin-bottom:6px;font:500 12px/16px inherit;color:var(--dim)}}
input{{width:100%;height:40px;padding:0 12px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}}
input:focus{{outline:2px solid var(--acc);outline-offset:1px}}
button{{margin-top:12px;width:100%;height:40px;border:0;border-radius:6px;background:var(--acc);color:#FFFFFF;font:600 14px/20px inherit;cursor:pointer}}
button:hover{{background:var(--acc-h)}}
.err{{margin:0 0 14px;padding:8px 10px;border-radius:6px;background:var(--err-bg);color:var(--err);font-size:13px}}
.note{{margin:14px 0 0;color:var(--dim);font-size:12px}}
</style></head><body><main>
<h1>Greenlight terminal</h1>
<p class="sub">Read-only view over your private network. No keystrokes or commands are sent.</p>
{err_html}
<form method="post" action="/auth/login">
<label for="token">Access token</label>
<input id="token" name="token" type="password" autocomplete="current-password" required autofocus>
<button type="submit">Open read-only view</button>
</form>
<p class="note">Token lives in <code>~/.greenlight/web-terminal.token</code> (or <code>{TOKEN_ENV}</code>).</p>
</main></body></html>"""
    return doc.encode("utf-8")


class WebTerminalServer(QuickHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        bind_addr: str,
        port: int,
        *,
        socket_name: str,
        token: bytes | None,
        require_auth: bool = True,
        allow_private_lan: bool = False,
        allowed_hosts: tuple[str, ...] = (),
        session_ttl: int = DEFAULT_TTL,
        poll_ms: int = DEFAULT_POLL_MS,
        scrollback: int = DEFAULT_SCROLLBACK,
        include_trees: bool = True,
        root_dir: Path = ROOT,
    ) -> None:
        self.bind_addr = bind_addr
        self.socket_name = valid_socket(socket_name)
        self.token = token
        self.require_auth = require_auth
        self.allow_private_lan = allow_private_lan
        self.allowed_hosts = allowed_hosts
        self.session_ttl = max(60, int(session_ttl))
        self.poll_ms = max(150, min(int(poll_ms), MAX_POLL_MS))
        self.scrollback = max(50, min(int(scrollback), MAX_SCROLLBACK))
        self.include_trees = include_trees
        self.root_dir = Path(root_dir)
        self.rate_limiter = LoginRateLimiter()
        self.stop_event = threading.Event()
        self._stream_sem = threading.BoundedSemaphore(MAX_STREAMS)
        self._state_lock = threading.Lock()
        self._state_cache: tuple[float, dict[str, Any]] | None = None
        addr_info = socket.AF_INET6 if ":" in bind_addr else socket.AF_INET
        self.address_family = addr_info
        super().__init__((bind_addr, port), WebTerminalHandler)

    def get_state(self, *, refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._state_lock:
            if not refresh and self._state_cache is not None and now - self._state_cache[0] < STATE_CACHE_SECS:
                return self._state_cache[1]
        data = build_state_payload(self.socket_name, include_trees=self.include_trees)
        data["authRequired"] = self.require_auth
        with self._state_lock:
            self._state_cache = (time.monotonic(), data)
        return data

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class WebTerminalHandler(http.server.BaseHTTPRequestHandler):
    server_version = "greenlight-web-terminal"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 15

    server: WebTerminalServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # never log peer IPs, URLs, or headers to stderr

    def _peer_ip(self) -> str:
        return str(self.client_address[0]) if self.client_address else ""

    def _is_https(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower() == "https"

    def _send_security_headers(self, *, csp: str | None = None) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        if csp:
            self.send_header("Content-Security-Policy", csp)

    def _send_bytes(
        self,
        code: int,
        body: bytes,
        content_type: str,
        *,
        csp: str | None = None,
        extra_headers: list[tuple[str, str]] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self._send_security_headers(csp=csp)
        for k, v in extra_headers or ():
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_json(
        self,
        code: int,
        obj: dict[str, Any],
        *,
        head_only: bool = False,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(obj, separators=(",", ":")).encode()
        self._send_bytes(code, body, "application/json; charset=utf-8", extra_headers=extra_headers, head_only=head_only)

    def _redirect(self, location: str, *, extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if self.close_connection:
            self.send_header("Connection", "close")
        self._send_security_headers()
        for k, v in extra_headers or ():
            self.send_header(k, v)
        self.end_headers()

    def _guard_request(self, *, head_only: bool = False) -> bool:
        if not is_allowed_peer(self._peer_ip(), allow_private_lan=self.server.allow_private_lan):
            self.close_connection = True
            diag.event("web_terminal", op="guard", outcome="peer_denied", status="403")
            self._send_json(403, {"error": "forbidden_peer"}, head_only=head_only)
            return False
        if not is_allowed_host(
            self.headers.get("Host") or "",
            bind_addr=self.server.bind_addr,
            allow_private_lan=self.server.allow_private_lan,
            allowed_hosts=self.server.allowed_hosts,
        ):
            self.close_connection = True
            diag.event("web_terminal", op="guard", outcome="host_denied", status="403")
            self._send_json(403, {"error": "forbidden_host"}, head_only=head_only)
            return False
        return True

    def _authed(self) -> bool:
        return verify_auth(self.headers, self.server.token, require_auth=self.server.require_auth)

    def _cookie_header(self, value: str, max_age: int) -> tuple[str, str]:
        secure = "; Secure" if self._is_https() else ""
        return ("Set-Cookie", f"{COOKIE_NAME}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}{secure}")

    def _require_auth_or_reject(self, *, is_api: bool, head_only: bool = False) -> bool:
        if self._authed():
            return True
        if is_api:
            self._send_json(401, {"error": "unauthorized"}, head_only=head_only)
        else:
            self._redirect("/login")
        return False

    def _serve_file(self, rel_path: str, content_type: str, *, csp: str | None = None, head_only: bool = False) -> None:
        path = self.server.root_dir / rel_path
        try:
            data = path.read_bytes()
        except OSError:
            self._send_json(404, {"error": "not_found"}, head_only=head_only)
            return
        self._send_bytes(200, data, content_type, csp=csp, head_only=head_only)

    def _handle_stream(self, session: str) -> None:
        sess = valid_session(session)
        if not sess:
            self._send_json(400, {"error": "invalid_session"})
            return
        if not self.server._stream_sem.acquire(blocking=False):
            self._send_json(503, {"error": "too_many_streams"})
            return
        try:
            first = capture_session(self.server.socket_name, sess, self.server.scrollback)
            if first is None:
                self._send_json(404, {"error": "session_not_found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self._send_security_headers()
            self.end_headers()
            self.close_connection = True
            self._stream_loop(sess, first)
        finally:
            self.server._stream_sem.release()

    def _write_sse(self, event: str, payload: dict[str, Any]) -> bool:
        msg = f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()
        try:
            self.wfile.write(msg)
            self.wfile.flush()
            return True
        except OSError:
            return False

    def _stream_loop(self, sess: str, first: dict[str, Any]) -> None:
        diag.event("web_terminal", op="stream", outcome="open", session_h=diag.h(sess))
        if not self._write_sse("frame", first):
            return
        last_hash = first["hash"]
        last_sent = time.monotonic()
        idle_ticks = 0
        base_s = self.server.poll_ms / 1000.0
        while not self.server.stop_event.is_set():
            wait_s = min(MAX_POLL_MS / 1000.0, base_s * (1 + min(idle_ticks // 6, 3)))
            if self.server.stop_event.wait(wait_s):
                break
            snap = capture_session(self.server.socket_name, sess, self.server.scrollback)
            if snap is None:
                # a busy tmux that doesn't answer in time has not lost the session
                if _run_tmux_ro(self.server.socket_name, ["list-panes", "-t", f"={sess}:"])[2] != "TimeoutExpired":
                    self._write_sse("exited", {"session": sess, "reason": "gone"})
                    break
                snap = {"hash": last_hash}
            now = time.monotonic()
            if snap["hash"] != last_hash:
                last_hash = snap["hash"]
                idle_ticks = 0
                last_sent = now
                if not self._write_sse("frame", snap):
                    break
            else:
                idle_ticks += 1
                if now - last_sent >= HEARTBEAT_SECS:
                    last_sent = now
                    try:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    except OSError:
                        break
        diag.event("web_terminal", op="stream", outcome="close", session_h=diag.h(sess))

    def _handle_api_get(self, path: str, qs: dict[str, list[str]], *, head_only: bool) -> bool:
        if path == "/api/state":
            if self._require_auth_or_reject(is_api=True, head_only=head_only):
                refresh = qs.get("refresh", ["0"])[0] == "1"
                with diag.span("web_terminal", op="state"):
                    data = self.server.get_state(refresh=refresh)
                self._send_json(200, data, head_only=head_only)
            return True
        if path.startswith("/api/capture/"):
            if self._require_auth_or_reject(is_api=True, head_only=head_only):
                self._serve_capture(urllib.parse.unquote(path[len("/api/capture/"):]), head_only=head_only)
            return True
        if path.startswith("/api/history/"):
            if self._require_auth_or_reject(is_api=True, head_only=head_only):
                self._serve_history(urllib.parse.unquote(path[len("/api/history/"):]), head_only=head_only)
            return True
        if path.startswith("/api/stream/"):
            if self._require_auth_or_reject(is_api=True, head_only=head_only):
                if head_only:
                    self._send_json(405, {"error": "method_not_allowed"}, head_only=True, extra_headers=[("Allow", "GET")])
                else:
                    self._handle_stream(urllib.parse.unquote(path[len("/api/stream/"):]))
            return True
        return False

    def _serve_capture(self, sess: str, *, head_only: bool) -> None:
        if not valid_session(sess):
            self._send_json(400, {"error": "invalid_session"}, head_only=head_only)
            return
        snap = capture_session(self.server.socket_name, sess, self.server.scrollback)
        if snap is None:
            self._send_json(404, {"error": "session_not_found"}, head_only=head_only)
            return
        self._send_json(200, snap, head_only=head_only)

    def _serve_history(self, sess: str, *, head_only: bool) -> None:
        if not valid_session(sess):
            self._send_json(400, {"error": "invalid_session"}, head_only=head_only)
            return
        hist = capture_history(self.server.socket_name, sess)
        if hist is None:
            self._send_json(404, {"error": "session_not_found"}, head_only=head_only)
            return
        self._send_json(200, {"session": sess, "text": hist}, head_only=head_only)

    def _handle_get(self, *, head_only: bool = False) -> None:
        if not self._guard_request(head_only=head_only):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/healthz":
            self._send_json(200, {"ok": True, "readOnly": True}, head_only=head_only)
            return
        if path == "/login":
            if not self.server.require_auth or self._authed():
                self._redirect("/")
            else:
                self._send_bytes(200, render_login_page(), "text/html; charset=utf-8", csp=LOGIN_CSP, head_only=head_only)
            return
        if path in ("/", "/terminal.html"):
            if self._require_auth_or_reject(is_api=False, head_only=head_only):
                self._serve_file("app/terminal.html", "text/html; charset=utf-8", csp=TERMINAL_CSP, head_only=head_only)
            return
        if path == "/ghostty-web.js":
            if self._require_auth_or_reject(is_api=True, head_only=head_only):
                self._serve_file("app/vendor/ghostty-web.js", "application/javascript; charset=utf-8", head_only=head_only)
            return
        if path.startswith("/api/") and self._handle_api_get(path, urllib.parse.parse_qs(parsed.query), head_only=head_only):
            return
        self._send_json(404, {"error": "not_found"}, head_only=head_only)

    def _read_post_body(self) -> tuple[int, bytes]:
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len or not (raw_len.isascii() and raw_len.isdigit()):
            self.close_connection = True
            return 411, b""
        n = int(raw_len)
        if n > MAX_LOGIN_BODY:
            self.close_connection = True
            return 413, b""
        try:
            body = self.rfile.read(n) if n else b""
        except OSError:
            self.close_connection = True
            return 400, b""
        if len(body) != n:
            self.close_connection = True
            return 400, b""
        return 200, body

    def _same_origin_post(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlsplit(origin)
            origin_port = parsed.port
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        raw_host = (self.headers.get("Host") or "").strip()
        host = _extract_host(raw_host)
        if not (parsed.hostname and host and parsed.hostname.lower() == host):
            return False
        default_port = 443 if parsed.scheme == "https" else 80
        eff_origin_port = origin_port if origin_port is not None else default_port
        host_port: int | None = None
        if raw_host.startswith("["):
            rest = raw_host.split("]", 1)[1]
            if rest.startswith(":") and rest[1:].isdigit():
                host_port = int(rest[1:])
        elif ":" in raw_host:
            p_str = raw_host.rsplit(":", 1)[1]
            if p_str.isdigit():
                host_port = int(p_str)
        eff_host_port = host_port if host_port is not None else (443 if self._is_https() else default_port)
        return eff_origin_port == eff_host_port

    def _handle_login(self) -> None:
        if not self._same_origin_post():
            self.close_connection = True
            self._send_json(403, {"error": "cross_origin"})
            return
        peer = self._peer_ip()
        if self.server.rate_limiter.blocked(peer):
            self.close_connection = True
            diag.event("web_terminal", op="login", outcome="rate_limited", status="429")
            self._send_json(429, {"error": "rate_limited"}, extra_headers=[("Retry-After", str(int(RATE_WINDOW_SECS)))])
            return
        rc, body = self._read_post_body()
        if rc != 200:
            self._send_json(rc, {"error": "bad_body"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        want_json = ctype == "application/json"
        cand = ""
        if want_json:
            try:
                obj = json.loads(body.decode("utf-8"))
                cand = str(obj.get("token") or "").strip() if isinstance(obj, dict) else ""
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "bad_json"})
                return
        else:
            form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
            cand = (form.get("token") or [""])[0].strip()
        tok = self.server.token
        if not tok or not cand or not hmac.compare_digest(cand.encode(errors="replace"), tok):
            self.server.rate_limiter.record_failure(peer)
            diag.event("web_terminal", op="login", outcome="rejected", status="401")
            if want_json:
                self._send_json(401, {"error": "invalid_token"})
            else:
                self._send_bytes(
                    401,
                    render_login_page(error="Invalid access token."),
                    "text/html; charset=utf-8",
                    csp=LOGIN_CSP,
                )
            return
        self.server.rate_limiter.clear(peer)
        cookie = mint_cookie(tok, self.server.session_ttl)
        hdr = [self._cookie_header(cookie, self.server.session_ttl)]
        diag.event("web_terminal", op="login", outcome="ok", status="200")
        if want_json:
            self._send_bytes(200, b'{"ok":true}', "application/json; charset=utf-8", extra_headers=hdr)
        else:
            self._redirect("/", extra_headers=hdr)

    def _handle_logout(self) -> None:
        self.close_connection = True
        if not self._same_origin_post():
            self._send_json(403, {"error": "cross_origin"})
            return
        hdr = [self._cookie_header("", 0)]
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype == "application/json" or "application/json" in (self.headers.get("Accept") or ""):
            self._send_bytes(200, b'{"ok":true}', "application/json; charset=utf-8", extra_headers=hdr)
        else:
            self._redirect("/login", extra_headers=hdr)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def _reject_read_only(self) -> None:
        self.close_connection = True
        self._send_json(405, {"error": "read_only"}, extra_headers=[("Allow", "GET, HEAD")])

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard_request():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/auth/login":
            self._handle_login()
            return
        if path == "/auth/logout":
            self._handle_logout()
            return
        self._reject_read_only()

    def _handle_mutating(self) -> None:
        if self._guard_request():
            self._reject_read_only()

    do_PUT = _handle_mutating
    do_DELETE = _handle_mutating
    do_PATCH = _handle_mutating


def _parse_int_setting(val: Any, name: str, default: int) -> int:
    raw = default if val is None else val
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be an integer (got bool)")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer (got {raw!r})") from exc


def resolve_server_settings(
    cfg: dict[str, Any],
    *,
    bind_override: str | None = None,
    port_override: int | None = None,
    socket_override: str | None = None,
    poll_ms_override: int | None = None,
    scrollback_override: int | None = None,
) -> dict[str, Any]:
    """Validate and resolve runtime settings, enforcing every opt-in and auth guardrail."""
    allow_lan = cfg.get("allow_private_lan") is True
    raw_bind = bind_override if bind_override is not None else str(cfg.get("bind") or DEFAULT_BIND)
    bind_addr, zone = validate_bind(raw_bind, allow_private_lan=allow_lan)
    port = _parse_int_setting(port_override if port_override is not None else cfg.get("port"), "port", DEFAULT_PORT)
    if port != 0 and not (1024 <= port <= 65535):
        raise ValueError(f"port must be between 1024 and 65535 (got {port})")
    req_auth = cfg.get("require_auth", True) is not False
    if zone != "loopback":
        req_auth = True  # non-loopback binds ALWAYS require token auth
    tok, tok_src = load_token()
    if req_auth and tok is None:
        raise ValueError(
            f"auth token required ({tok_src}): run `python3 scripts/web_terminal.py init-token` "
            f"or set {TOKEN_ENV} (>= {MIN_TOKEN_LEN} chars)"
        )
    sock = valid_socket(socket_override or os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight")
    allowed_hosts_raw = cfg.get("allowed_hosts")
    allowed_hosts = tuple(str(h).strip() for h in allowed_hosts_raw if isinstance(h, str) and h.strip()) if isinstance(allowed_hosts_raw, list) else ()
    ttl = _parse_int_setting(cfg.get("session_ttl_secs"), "session_ttl_secs", DEFAULT_TTL)
    poll_ms = _parse_int_setting(poll_ms_override if poll_ms_override is not None else cfg.get("poll_ms"), "poll_ms", DEFAULT_POLL_MS)
    scrollback = _parse_int_setting(
        scrollback_override if scrollback_override is not None else cfg.get("scrollback_lines"),
        "scrollback_lines",
        DEFAULT_SCROLLBACK,
    )
    return {
        "bind": bind_addr,
        "zone": zone,
        "port": port,
        "allow_private_lan": allow_lan,
        "require_auth": req_auth,
        "token": tok,
        "token_source": tok_src,
        "socket": sock,
        "allowed_hosts": allowed_hosts,
        "session_ttl": ttl,
        "poll_ms": poll_ms,
        "scrollback": scrollback,
    }


def check_status(cfg: dict[str, Any]) -> dict[str, Any]:
    """Report configuration, guardrails, token health, and tmux availability without leaking secrets."""
    enabled = cfg.get("enabled") is True
    allow_lan = cfg.get("allow_private_lan") is True
    raw_bind = str(cfg.get("bind") or DEFAULT_BIND)
    sock = os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    tmux_path = bins.find("tmux")
    base: dict[str, Any] = {
        "enabled": enabled,
        "allow_private_lan": allow_lan,
        "tmux_available": bool(tmux_path),
        "read_only": True,
    }
    bind_addr, zone = raw_bind, "invalid"
    try:
        bind_addr, zone = validate_bind(raw_bind, allow_private_lan=allow_lan)
        opts = resolve_server_settings(cfg, bind_override=bind_addr)
    except ValueError as exc:
        tok, tok_src = load_token()
        bind_ok = zone != "invalid"
        port_raw = cfg.get("port")
        port_val = DEFAULT_PORT if port_raw is None else port_raw
        req_auth = cfg.get("require_auth", True) is not False or (bind_ok and zone != "loopback")
        return {
            **base,
            "ready": False,
            "bind": bind_addr,
            "zone": zone,
            "bind_ok": bind_ok,
            "config_error": str(exc),
            "port": port_val,
            "require_auth": req_auth,
            "token_configured": tok is not None,
            "token_source": tok_src,
            "socket": sock,
            "live_sessions": 0,
        }
    sessions = list_live_sessions(opts["socket"]) if tmux_path else []
    return {
        **base,
        "ready": enabled,
        "bind": opts["bind"],
        "zone": opts["zone"],
        "bind_ok": True,
        "port": opts["port"],
        "require_auth": opts["require_auth"],
        "token_configured": opts["token"] is not None,
        "token_source": opts["token_source"],
        "socket": opts["socket"],
        "live_sessions": len(sessions),
    }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Read-only private-network web server for Greenlight's terminal.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    tok = sub.add_parser("init-token", help="Create $GREENLIGHT_HOME/web-terminal.token (0600)")
    tok.add_argument("--rotate", action="store_true", help="Replace any existing token")
    chk = sub.add_parser("check", help="Validate config, bind guardrails, token, and tmux")
    chk.add_argument("--json", action="store_true", help="Print JSON status")
    srv = sub.add_parser("serve", help="Serve terminal.html read-only")
    srv.add_argument("--bind", default=None, help="Bind IP, '127.0.0.1', '::1', or 'tailscale'")
    srv.add_argument("--port", type=int, default=None, help="Listen port (1024-65535)")
    srv.add_argument("--socket", default=None, help="tmux socket name (default: GREENLIGHT_TMUX_SOCKET or 'greenlight')")
    srv.add_argument("--poll-ms", type=int, default=None, help="SSE capture poll interval in ms")
    srv.add_argument("--scrollback", type=int, default=None, help="Scrollback lines to capture per frame")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "init-token":
        try:
            path, created = init_token(rotate=args.rotate)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        action = "created" if created else "kept existing"
        print(f"{action} 0600 token at {path} (read it directly; never logged)")
        return 0
    cfg = load_config()
    if problem := _config_problem():
        print(f"error: {problem}", file=sys.stderr)
        return 2
    if args.cmd == "check":
        st = check_status(cfg)
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            status_word = "ready" if st["ready"] else "not ready"
            err = f" ({st['config_error']})" if st.get("config_error") else ""
            print(
                f"web_terminal: {status_word} | enabled={st['enabled']} bind={st['bind']}:{st['port']} "
                f"zone={st['zone']} auth={st['require_auth']} token={st['token_source']} "
                f"tmux={st['tmux_available']} sessions={st['live_sessions']}{err}"
            )
        return 0 if st["ready"] else 1
    if args.cmd == "serve":
        if cfg.get("enabled") is not True:
            print(
                'web_terminal is off: set config.json `"web_terminal": {"enabled": true}` to opt in',
                file=sys.stderr,
            )
            return 2
        try:
            opts = resolve_server_settings(
                cfg,
                bind_override=args.bind,
                port_override=args.port,
                socket_override=args.socket,
                poll_ms_override=args.poll_ms,
                scrollback_override=args.scrollback,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        try:
            srv = WebTerminalServer(
                opts["bind"],
                opts["port"],
                socket_name=opts["socket"],
                token=opts["token"],
                require_auth=opts["require_auth"],
                allow_private_lan=opts["allow_private_lan"],
                allowed_hosts=opts["allowed_hosts"],
                session_ttl=opts["session_ttl"],
                poll_ms=opts["poll_ms"],
                scrollback=opts["scrollback"],
            )
        except OSError as exc:
            print(f"error: can't listen on {opts['bind']} port {opts['port']}: {exc.strerror or exc}", file=sys.stderr)
            return 2
        host_disp = f"[{opts['bind']}]" if ":" in opts["bind"] else opts["bind"]
        actual_port = srv.server_address[1]
        diag.event("web_terminal", op="serve", outcome="listening", state=opts["zone"], status="200")
        print(
            f"greenlight web_terminal (read-only) listening on http://{host_disp}:{actual_port} "
            f"(zone={opts['zone']}, auth={'on' if opts['require_auth'] else 'off'}, socket={opts['socket']})",
            flush=True,
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop_event.set()
            srv.server_close()
        return 0
    return 2


if __name__ == "__main__":
    diag.install("web_terminal")
    sys.exit(main())
