"""Stdlib-only pooled keep-alive HTTPS client for read-only GitLab `glab api` calls.

Tier 0 leaf module: must not import any top-level `scripts/*.py` module.
Resolves host/token once from `glab` config/env (cached by file stat) and reuses
TLS connections across REST GET and read-only GraphQL POST requests. Falls back
cleanly (`None`) to the `glab` CLI on custom auth, keyring, mTLS, proxy, non-HTTPS,
redirects, 401 (OAuth2 refresh), stub/wrapper scripts, or unexpected transport errors.
"""
from __future__ import annotations

import atexit
import contextlib
import dataclasses
import errno
import hashlib
import http.client
import json
import os
import re
import selectors
import shutil
import socket
import ssl
import subprocess
import threading
import time
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_MAX_IDLE_PER_HOST = 8
_IDLE_TTL_S = 60.0
_CONNECT_TIMEOUT_S = 5.0
_HAPPY_EYEBALLS_DELAY_S = 0.25
_MAX_BODY_BYTES = 50 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_GZIP_MEMBERS = 64
_NATIVE_MAGICS = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
)
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    ConnectionResetError,
    BrokenPipeError,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)
_READONLY_GQL_RE = re.compile(r"^(?:query(?:\s|\(|$|\{)|\{)")
_WRITE_GQL_OP_RE = re.compile(r"(?:^|[}\s])(?:mutation|subscription)(?:\s|\(|$|\{)")
_PLACEHOLDER_RE = re.compile(r"(?:^|/):")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_HOST_CHARS_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")
_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[tuple[str, int, int, int, int] | None, dict[str, Any]] = (None, {})
_BIN_CACHE: tuple[tuple[str, str, int, int, int, int] | None, bool] = (None, False)
_FALLBACK_HOSTS: set[str] = set()
_UNAUTH_CACHE: dict[str, tuple[tuple[str, int, int, int, int] | None, str]] = {}
_YAML_SPECIAL_PREFIXES = ("!", "&", "*", "|", ">")


@dataclasses.dataclass(frozen=True)
class GlabRequest:
    host: str
    method: str
    path: str
    body: bytes | None = None
    is_graphql: bool = False


@dataclasses.dataclass(frozen=True)
class HostAuth:
    host: str
    api_host: str
    port: int
    subfolder: str
    token: str = dataclasses.field(repr=False)
    is_oauth2: bool = False
    cfg_stat: tuple[str, int, int, int, int] | None = None


def reset_caches() -> None:
    """Clear config, binary, and host-fallback caches and close pooled connections."""
    global _CONFIG_CACHE, _BIN_CACHE
    with _LOCK:
        _CONFIG_CACHE = (None, {})
        _BIN_CACHE = (None, False)
        _FALLBACK_HOSTS.clear()
        _UNAUTH_CACHE.clear()
    _POOL.close_all()


def invalidate_config_cache() -> None:
    """Drop the cached `glab` config so a refreshed token is re-read on the next call."""
    global _CONFIG_CACHE
    with _LOCK:
        _CONFIG_CACHE = (None, {})


def _http_disabled() -> bool:
    raw = os.environ.get("GREENLIGHT_GLAB_HTTP", "1").strip().lower()
    return raw in _FALSY


_UNSUPPORTED = object()


def _coerce_field(raw: str) -> Any:
    if raw.startswith(("@", "[", "{")):
        return _UNSUPPORTED
    if raw == "true":
        return True
    if raw == "false":
        return False
    if raw == "null":
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if raw.lower() in ("true", "false", "null"):
        return _UNSUPPORTED
    return raw


def _is_readonly_graphql(query: str) -> bool:
    lines = [ln for ln in query.splitlines() if not ln.lstrip().startswith("#")]
    stripped = "\n".join(lines).lstrip()
    return bool(_READONLY_GQL_RE.match(stripped)) and not _WRITE_GQL_OP_RE.search(stripped)


def _take_opt_value(args: Sequence[str], i: int) -> tuple[str | None, int]:
    arg = args[i]
    if "=" in arg:
        return arg.split("=", 1)[1], i + 1
    if i + 1 < len(args):
        return args[i + 1], i + 2
    return None, i + 1


def _parse_api_args(args: Sequence[str]) -> tuple[str, str, str, list[tuple[str, str, bool]]] | None:
    host = method = endpoint = ""
    fields: list[tuple[str, str, bool]] = []
    i = 0
    while i < len(args):
        arg = args[i]
        flag = arg.split("=", 1)[0]
        if flag == "--hostname":
            val, i = _take_opt_value(args, i)
            if val is None:
                return None
            host = val
        elif flag in ("-X", "--method"):
            val, i = _take_opt_value(args, i)
            if val is None:
                return None
            method = val.upper()
        elif flag in ("-f", "--raw-field", "-F", "--field"):
            val, i = _take_opt_value(args, i)
            if val is None or "=" not in val:
                return None
            k, v = val.split("=", 1)
            fields.append((k, v, flag in ("-F", "--field")))
        elif arg.startswith("-") or endpoint:
            return None
        else:
            endpoint = arg
            i += 1
    return (host, method, endpoint, fields) if endpoint else None


def parse_glab_api_cmd(cmd: Sequence[str]) -> GlabRequest | None:
    """Parse a read-only `glab api` command into a GlabRequest, or None if ineligible."""
    if len(cmd) < 3 or Path(cmd[0]).name != "glab" or cmd[1] != "api":
        return None
    parsed = _parse_api_args(cmd[2:])
    if parsed is None:
        return None
    host, method, endpoint, fields = parsed
    if any(ch in endpoint for ch in ("\r", "\n", "\x00")) or re.match(r"^https?://", endpoint, re.I):
        return None
    clean = endpoint.lstrip("/")
    if not clean or _PLACEHOLDER_RE.search(clean.split("?", 1)[0]):
        return None
    if clean == "graphql":
        return _build_graphql_request(host, method, fields)
    if method not in ("", "GET") or fields:
        return None
    return GlabRequest(host=host, method="GET", path=f"/api/v4/{clean}")


def _build_graphql_request(host: str, method: str, fields: list[tuple[str, str, bool]]) -> GlabRequest | None:
    if method not in ("", "POST"):
        return None
    query = ""
    variables: dict[str, Any] = {}
    for k, v, typed in fields:
        if k == "operationName":
            return None
        if k == "query":
            if typed and v.startswith("@"):
                return None
            query = v
        else:
            coerced = _coerce_field(v) if typed else v
            if coerced is _UNSUPPORTED:
                return None
            variables[k] = coerced
    if not query or not _is_readonly_graphql(query):
        return None
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return GlabRequest(host=host, method="POST", path="/api/graphql", body=body, is_graphql=True)


def _strip_unquoted_comment(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s[0] == '"':
        if m := re.match(r'^"((?:[^"\\]|\\.)*)"(?:\s*(?:#.*)?)?$', s):
            return f'"{m.group(1)}"'
        return s
    if s[0] == "'":
        if m := re.match(r"^'((?:[^']|'')*)'(?:\s*(?:#.*)?)?$", s):
            return f"'{m.group(1)}'"
        return s
    return re.sub(r"\s+#.*$", "", s).strip()


def _unquote_yaml_scalar(raw: str) -> str | None:
    """Decode a plain/quoted YAML scalar; return None for tags, anchors, aliases, or block scalars."""
    s = raw.strip()
    if not s:
        return ""
    if s[0] == '"':
        if m := re.match(r'^"((?:[^"\\]|\\.)*)"(?:\s*(?:#.*)?)?$', s):
            return m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        return None
    if s[0] == "'":
        if m := re.match(r"^'((?:[^']|'')*)'(?:\s*(?:#.*)?)?$", s):
            return m.group(1).replace("''", "'")
        return None
    bare = re.sub(r"\s+#.*$", "", s).strip()
    if bare.startswith(_YAML_SPECIAL_PREFIXES):
        return None
    if bare.lower() in ("null", "~"):
        return ""
    return bare


def _parse_host_kv(entry: dict[str, Any], stripped: str, indent: int, prop_indent: int, cur_key: str) -> tuple[int, str]:
    if (prop_indent >= 0 and indent > prop_indent) or stripped.startswith("- "):
        if cur_key == "custom_headers":
            entry["custom_headers"] = "present"
        return prop_indent, cur_key
    if ":" not in stripped:
        return prop_indent, cur_key
    if prop_indent < 0:
        prop_indent = indent
    k, v = stripped.split(":", 1)
    key = k.strip()
    val = _unquote_yaml_scalar(v)
    if val is None:
        entry[key] = _UNSUPPORTED
        return prop_indent, key
    if key == "custom_headers" and val in ("", "[]"):
        val = ""
    entry[key] = val
    return prop_indent, key


def _parse_host_header(stripped: str) -> str | None:
    clean = _strip_unquoted_comment(stripped)
    if not clean.endswith(":"):
        return None
    name = _unquote_yaml_scalar(clean[:-1])
    return name.lower() if name else None


def _parse_glab_yaml(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML parser for `glab-cli/config.yml` (`host` and `hosts.<h>.*`)."""
    out: dict[str, Any] = {"host": "", "hosts": {}}
    in_hosts, host_indent, prop_indent, cur_host, cur_key = False, -1, -1, "", ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_hosts = _strip_unquoted_comment(stripped) == "hosts:"
            host_indent, prop_indent, cur_host, cur_key = -1, -1, "", ""
            if not in_hosts and ":" in stripped and stripped.split(":", 1)[0].strip() == "host":
                val = _unquote_yaml_scalar(stripped.split(":", 1)[1])
                out["host"] = _UNSUPPORTED if val is None else val
            continue
        if not in_hosts:
            continue
        if host_indent < 0 or indent <= host_indent:
            prop_indent, cur_host, cur_key = -1, "", ""
            if hdr := _parse_host_header(stripped):
                host_indent = indent
                cur_host = hdr
                out["hosts"].setdefault(cur_host, {})
            continue
        if cur_host:
            prop_indent, cur_key = _parse_host_kv(out["hosts"][cur_host], stripped, indent, prop_indent, cur_key)
    return out


def _config_path() -> Path | None:
    if cfg_dir := os.environ.get("GLAB_CONFIG_DIR"):
        p = Path(cfg_dir) / "config.yml"
        return p if p.is_file() else None
    candidates: list[Path] = []
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        candidates.append(Path(xdg) / "glab-cli" / "config.yml")
    home = Path.home()
    candidates.append(home / ".config" / "glab-cli" / "config.yml")
    candidates.append(home / "Library" / "Application Support" / "glab-cli" / "config.yml")
    return next((p for p in candidates if p.is_file()), None)


def _load_glab_config() -> tuple[tuple[str, int, int, int, int] | None, dict[str, Any]]:
    global _CONFIG_CACHE
    path = _config_path()
    if path is None:
        return None, {"host": "", "hosts": {}}
    try:
        st = path.stat()
    except OSError:
        return None, {"host": "", "hosts": {}}
    key = (str(path), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CONFIG_CACHE[0] == key:
            return key, _CONFIG_CACHE[1]
    try:
        parsed = _parse_glab_yaml(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None, {"host": "", "hosts": {}}
    with _LOCK:
        _CONFIG_CACHE = (key, parsed)
    return key, parsed


def _normalize_host(raw: str) -> str | None:
    h = (raw or "").strip()
    if not h:
        return ""
    if re.match(r"^http://", h, re.I):
        return None
    h = re.sub(r"^https://", "", h, flags=re.I).rstrip("/").lower()
    if not h or "/" in h or "@" in h or not _HOST_CHARS_RE.fullmatch(h):
        return None
    return h


def _split_host_port(raw: str) -> tuple[str, int] | None:
    h = _normalize_host(raw)
    if not h:
        return None
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return None
        rest = h[end + 1 :]
        if not rest:
            return h[1:end], 443
        if rest.startswith(":") and rest[1:].isdigit():
            return h[1:end], int(rest[1:])
        return None
    if ":" in h:
        name, port_s = h.rsplit(":", 1)
        if not name or not port_s.isdigit():
            return None
        return name, int(port_s)
    return h, 443


def _proxy_applies(target_host: str) -> bool:
    if not any(os.environ.get(v) for v in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        return False
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    host = target_host.lower()
    for item in no_proxy.split(","):
        tok = item.strip().lower().split(":", 1)[0]
        if not tok:
            continue
        if tok == "*" or host == tok.lstrip(".") or host.endswith("." + tok.lstrip(".")):
            return False
    return True


def _host_has_custom_transport(hcfg: dict[str, Any]) -> bool:
    if any(v is _UNSUPPORTED for v in hcfg.values()):
        return True
    proto = str(hcfg.get("api_protocol") or "https").strip().lower()
    if proto and proto != "https":
        return True
    if any(hcfg.get(k) for k in ("proxy", "ca_cert", "client_cert", "client_key", "custom_headers")):
        return True
    return str(hcfg.get("skip_tls_verify") or "").strip().lower() in _TRUTHY


def _env_token() -> tuple[str, bool] | None:
    for var in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN"):
        if tok := os.environ.get(var, "").strip():
            return tok, False
    if tok := os.environ.get("OAUTH_TOKEN", "").strip():
        return tok, True
    return None


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _resolve_target_host(explicit_host: str, cfg: dict[str, Any]) -> tuple[str | None, str | None]:
    env_host = next((v for k in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST") if (v := os.environ.get(k))), "")
    cfg_host = cfg.get("host")
    if not env_host and cfg_host is _UNSUPPORTED:
        return (_normalize_host(explicit_host) if explicit_host else None), None
    default_host = _normalize_host(env_host or str(cfg_host or "") or "gitlab.com")
    return (_normalize_host(explicit_host) if explicit_host else default_host), default_host


def resolve_host_auth(explicit_host: str = "") -> HostAuth | None:
    """Resolve GitLab host, endpoint, and token from env + `glab` config, or None to fallback."""
    if _http_disabled() or os.environ.get("CURL_CA_BUNDLE") or os.environ.get("GITLAB_API_HOST"):
        return None
    cfg_stat, cfg = _load_glab_config()
    host, default_host = _resolve_target_host(explicit_host, cfg)
    if not host:
        return None
    with _LOCK:
        if host in _FALLBACK_HOSTS:
            return None
    hcfg = (cfg.get("hosts") or {}).get(host) or {}
    if _host_has_custom_transport(hcfg):
        return None
    ep = _split_host_port(str(hcfg.get("api_host") or host))
    if ep is None or _proxy_applies(ep[0]):
        return None
    any_env_tok = _env_token()
    env_tok = any_env_tok if (not explicit_host or host == default_host) else None
    if env_tok is not None:
        token, is_oauth2 = env_tok
    else:
        if str(hcfg.get("use_keyring") or "").strip().lower() in _TRUTHY:
            return None
        token = str(hcfg.get("token") or "").strip()
        if not token:
            return None
        is_oauth2 = (
            str(hcfg.get("is_oauth2") or "").strip().lower() in _TRUTHY
            or bool(hcfg.get("oauth2_refresh_token"))
        )
        if any_env_tok is not None and any_env_tok != (token, is_oauth2):
            return None
    with _LOCK:
        if _UNAUTH_CACHE.get(host) == (cfg_stat, _token_digest(token)):
            return None
    subfolder = str(hcfg.get("subfolder") or "").strip("/")
    return HostAuth(
        host=host, api_host=ep[0], port=ep[1], subfolder=subfolder,
        token=token, is_oauth2=is_oauth2, cfg_stat=cfg_stat,
    )


def is_native_glab_binary(
    cmd0: str,
    resolve_argv: Callable[[Sequence[str]], Sequence[str]] | None = None,
) -> bool:
    """True when `cmd0` resolves to a compiled `glab` binary (never a `#!` test stub or wrapper)."""
    global _BIN_CACHE
    if Path(cmd0).name != "glab" or os.sep in cmd0:
        return False
    if resolve_argv is not None:
        resolved = resolve_argv([cmd0])
        if not resolved or resolved[0] != cmd0:
            return False
    path_env = os.environ.get("PATH", "")
    exe = shutil.which(cmd0)
    if not exe:
        return False
    try:
        st = os.stat(exe)
    except OSError:
        return False
    key = (path_env, exe, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _BIN_CACHE[0] == key:
            return _BIN_CACHE[1]
    try:
        with open(exe, "rb") as fh:
            head = fh.read(4)
        native = head in _NATIVE_MAGICS
    except OSError:
        native = False
    with _LOCK:
        _BIN_CACHE = (key, native)
    return native


def _remaining(deadline: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("request deadline exceeded")
    return rem


def _set_conn_timeout(conn: http.client.HTTPConnection, timeout: float) -> None:
    conn.timeout = timeout
    if conn.sock is not None:
        with contextlib.suppress(OSError):
            conn.sock.settimeout(timeout)


class _DeadlineReader:
    """Proxy around HTTPResponse.fp that refreshes the socket timeout before every underlying read."""

    def __init__(self, fp: Any, conn: http.client.HTTPConnection, sock: Any, deadline: float) -> None:
        self._fp = fp
        self._conn = conn
        self._sock = sock
        self._deadline = deadline

    def _arm(self) -> None:
        rem = _remaining(self._deadline)
        _set_conn_timeout(self._conn, rem)
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.settimeout(rem)

    def read1(self, amt: int = -1) -> bytes:
        self._arm()
        data = self._fp.read1(amt)
        _remaining(self._deadline)
        return data

    def read(self, amt: int | None = None) -> bytes:
        if amt is None or amt < 0:
            chunks: list[bytes] = []
            while chunk := self.read1(_READ_CHUNK_BYTES):
                chunks.append(chunk)
            return b"".join(chunks)
        chunks = []
        left = amt
        while left > 0:
            chunk = self.read1(left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def readline(self, limit: int = -1) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            self._arm()
            buf = self._fp.peek(1)
            _remaining(self._deadline)
            if not buf:
                break
            nl = buf.find(b"\n")
            want = nl + 1 if nl >= 0 else len(buf)
            if limit >= 0:
                want = min(want, limit - total)
            if want <= 0:
                break
            piece = self._fp.read1(want)
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
            if piece.endswith(b"\n") or (limit >= 0 and total >= limit):
                break
        return b"".join(chunks)

    def flush(self) -> None:
        self._fp.flush()

    def close(self) -> None:
        self._fp.close()


def _read_bounded(
    conn: http.client.HTTPConnection,
    resp: http.client.HTTPResponse,
    deadline: float,
    *,
    sock: Any = None,
) -> bytes:
    if getattr(resp, "fp", None) is not None:
        resp.fp = _DeadlineReader(resp.fp, conn, sock or conn.sock, deadline)  # type: ignore[assignment]
    chunks: list[bytes] = []
    total = 0
    while True:
        _set_conn_timeout(conn, _remaining(deadline))
        chunk = resp.read1(_READ_CHUNK_BYTES)
        _remaining(deadline)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise ValueError("response body exceeds safety limit")
        chunks.append(chunk)
    if isinstance(resp.length, int) and resp.length > 0:
        raise http.client.IncompleteRead(b"".join(chunks), resp.length)
    return b"".join(chunks)


def _decompress_gzip_bounded(raw: bytes, deadline: float) -> bytes:
    parts: list[bytes] = []
    total = members = 0
    mv = memoryview(raw)
    pos = 0
    while pos < len(mv):
        _remaining(deadline)
        members += 1
        if members > _MAX_GZIP_MEMBERS:
            raise ValueError("too many gzip members")
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        while not decomp.eof:
            _remaining(deadline)
            if pos >= len(mv):
                raise EOFError("truncated gzip stream")
            step = min(_READ_CHUNK_BYTES, len(mv) - pos)
            out = decomp.decompress(mv[pos : pos + step], _MAX_BODY_BYTES - total + 1)
            if len(out) > _MAX_BODY_BYTES - total or decomp.unconsumed_tail:
                raise ValueError("decompressed response exceeds safety limit")
            total += len(out)
            if out:
                parts.append(out)
            pos += step - len(decomp.unused_data)
        tail = decomp.flush()
        if len(tail) > _MAX_BODY_BYTES - total:
            raise ValueError("decompressed response exceeds safety limit")
        total += len(tail)
        if tail:
            parts.append(tail)
    out_bytes = b"".join(parts)
    _remaining(deadline)
    return out_bytes


class _ConnectTimeoutError(TimeoutError):
    """TCP connect exceeded its bounded connect budget before sending any bytes."""


def _interleave_addrs(addrs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Interleave getaddrinfo results by address family (RFC 8305) preserving per-family order."""
    buckets: dict[int, list[tuple[Any, ...]]] = {}
    for res in addrs:
        buckets.setdefault(res[0], []).append(res)
    ordered: list[tuple[Any, ...]] = []
    groups = list(buckets.values())
    while groups:
        nxt: list[list[tuple[Any, ...]]] = []
        for grp in groups:
            ordered.append(grp.pop(0))
            if grp:
                nxt.append(grp)
        groups = nxt
    return ordered


def _start_nonblocking_connect(res: tuple[Any, ...]) -> tuple[socket.socket | None, bool, OSError | None]:
    af, socktype, proto, _canon, sa = res
    sock: socket.socket | None = None
    try:
        sock = socket.socket(af, socktype, proto)
        sock.setblocking(False)
        err = sock.connect_ex(sa)
        if err == 0:
            return sock, True, None
        if err in (errno.EINPROGRESS, errno.EWOULDBLOCK):
            return sock, False, None
        sock.close()
        return None, False, OSError(err, os.strerror(err))
    except OSError as exc:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        return None, False, exc


def _poll_connect_events(
    sel: selectors.BaseSelector,
    pending: set[socket.socket],
    wait: float,
) -> tuple[socket.socket | None, OSError | None]:
    last_err: OSError | None = None
    for key, _mask in sel.select(timeout=wait):
        sock: socket.socket = key.data
        sel.unregister(sock)
        pending.discard(sock)
        try:
            so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        except OSError as exc:
            last_err = exc
            with contextlib.suppress(OSError):
                sock.close()
            continue
        if so_err == 0:
            return sock, None
        last_err = OSError(so_err, os.strerror(so_err))
        with contextlib.suppress(OSError):
            sock.close()
    return None, last_err


def _advance_connect_queue(
    ordered: Sequence[tuple[Any, ...]],
    idx: int,
    deadline: float,
    pending: set[socket.socket],
    sel: selectors.BaseSelector,
    next_start: float,
    stagger: float,
) -> tuple[socket.socket | None, int, float, OSError | None]:
    last_err: OSError | None = None
    now = time.monotonic()
    while idx < len(ordered) and (not pending or now >= next_start):
        if now >= deadline:
            break
        sock, done, err = _start_nonblocking_connect(ordered[idx])
        idx += 1
        if done and sock is not None:
            return sock, idx, next_start, last_err
        if sock is not None:
            pending.add(sock)
            sel.register(sock, selectors.EVENT_WRITE, sock)
            return None, idx, time.monotonic() + stagger, last_err
        last_err = err or last_err
        now = time.monotonic()
    return None, idx, next_start, last_err


def _connect_happy_eyeballs(host: str, port: int, timeout: float) -> socket.socket:
    """Connect to (host, port) racing address families (RFC 8305) within `timeout` seconds."""
    budget = max(0.001, timeout)
    deadline = time.monotonic() + budget
    stagger = min(_HAPPY_EYEBALLS_DELAY_S, max(0.001, budget * 0.25))
    addrs = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not addrs:
        raise OSError(f"getaddrinfo returns an empty list for {host}:{port}")
    if time.monotonic() >= deadline:
        raise _ConnectTimeoutError(f"connect timed out to {host}:{port}")
    ordered = _interleave_addrs(addrs)
    idx, next_start = 0, time.monotonic()
    last_err: OSError | None = None
    pending: set[socket.socket] = set()
    with selectors.DefaultSelector() as sel:
        try:
            while True:
                winner, idx, next_start, start_err = _advance_connect_queue(
                    ordered, idx, deadline, pending, sel, next_start, stagger,
                )
                last_err = start_err or last_err
                if winner is not None:
                    return winner
                if not pending:
                    if idx >= len(ordered) and not isinstance(last_err, TimeoutError):
                        raise last_err or OSError(f"could not connect to {host}:{port}")
                    raise _ConnectTimeoutError(f"connect timed out to {host}:{port}")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise _ConnectTimeoutError(f"connect timed out to {host}:{port}")
                wait = min(rem, max(0.0, next_start - time.monotonic())) if idx < len(ordered) else rem
                winner, poll_err = _poll_connect_events(sel, pending, wait)
                if winner is not None:
                    return winner
                if poll_err is not None:
                    last_err = poll_err
                    next_start = time.monotonic()
        finally:
            for sock in pending:
                with contextlib.suppress(KeyError, ValueError):
                    sel.unregister(sock)
                with contextlib.suppress(OSError):
                    sock.close()


class _PooledHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that races address families (Happy Eyeballs) with a bounded connect budget."""

    def __init__(self, host: str, port: int, *, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._tls_ctx = context

    def connect(self) -> None:
        raw_timeout = float(self.timeout) if self.timeout is not None else 45.0
        connect_budget = min(raw_timeout * 0.5, _CONNECT_TIMEOUT_S)
        t0 = time.monotonic()
        sock = _connect_happy_eyeballs(self.host, self.port, connect_budget)
        rem = raw_timeout - (time.monotonic() - t0)
        if rem <= 0:
            with contextlib.suppress(OSError):
                sock.close()
            raise TimeoutError("request deadline exceeded")
        sock.settimeout(rem)
        try:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as exc:
                if exc.errno != errno.ENOPROTOOPT:
                    raise
            self.sock = self._tls_ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            with contextlib.suppress(OSError):
                sock.close()
            self.sock = None
            raise


class GlabHttpPool:
    """Thread-safe keep-alive `HTTPSConnection` pool keyed by `(api_host, port)`."""

    def __init__(
        self,
        *,
        max_idle: int = _MAX_IDLE_PER_HOST,
        idle_ttl: float = _IDLE_TTL_S,
        conn_factory: Callable[[str, int, float], http.client.HTTPConnection] | None = None,
    ) -> None:
        self._max_idle = max_idle
        self._idle_ttl = idle_ttl
        self._conn_factory = conn_factory
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int], list[tuple[http.client.HTTPConnection, float]]] = {}
        self._ssl_ctx: ssl.SSLContext | None = None

    def _context(self) -> ssl.SSLContext:
        with self._lock:
            if self._ssl_ctx is None:
                self._ssl_ctx = ssl.create_default_context()
            return self._ssl_ctx

    def _new_conn(self, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if self._conn_factory is not None:
            return self._conn_factory(host, port, timeout)
        return _PooledHTTPSConnection(host, port, timeout=timeout, context=self._context())

    def _borrow(self, host: str, port: int, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            for key in list(self._idle):
                bucket = self._idle[key]
                fresh: list[tuple[http.client.HTTPConnection, float]] = []
                for conn, ts in bucket:
                    if now - ts <= self._idle_ttl:
                        fresh.append((conn, ts))
                    else:
                        stale.append(conn)
                if fresh:
                    self._idle[key] = fresh
                else:
                    self._idle.pop(key, None)
            target = self._idle.get((host, port))
            if target:
                chosen = target.pop()[0]
                if not target:
                    self._idle.pop((host, port), None)
        for conn in stale:
            with contextlib.suppress(Exception):
                conn.close()
        if chosen is not None:
            _set_conn_timeout(chosen, timeout)
            return chosen, True
        return self._new_conn(host, port, timeout), False

    def _release(self, host: str, port: int, conn: http.client.HTTPConnection) -> None:
        evicted: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._idle.setdefault((host, port), [])
            bucket.append((conn, time.monotonic()))
            if len(bucket) > self._max_idle:
                evicted = bucket.pop(0)[0]
        if evicted is not None:
            with contextlib.suppress(Exception):
                evicted.close()

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                with contextlib.suppress(Exception):
                    conn.close()

    def request(
        self,
        host: str,
        port: int,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, str, dict[str, str], bytes]:
        """Execute one read-only HTTP request within one monotonic deadline, retrying once on a stale socket."""
        deadline = time.monotonic() + timeout
        conn, reused = self._borrow(host, port, _remaining(deadline))
        for attempt in range(2):
            released = False
            try:
                _set_conn_timeout(conn, _remaining(deadline))
                conn.request(method, path, body=body, headers=headers)
                _set_conn_timeout(conn, _remaining(deadline))
                sock = conn.sock
                resp = conn.getresponse()
                raw = _read_bounded(conn, resp, deadline, sock=sock)
                status, reason = resp.status, resp.reason or ""
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if hasattr(resp, "close"):
                    resp.close()
                if resp_headers.get("content-encoding", "").lower() == "gzip" and raw:
                    raw = _decompress_gzip_bounded(raw, deadline)
                if not resp.will_close and status < 500:
                    self._release(host, port, conn)
                    released = True
                else:
                    with contextlib.suppress(Exception):
                        conn.close()
                return status, reason, resp_headers, raw
            except _STALE_CONN_ERRORS:
                if not released:
                    with contextlib.suppress(Exception):
                        conn.close()
                if reused and attempt == 0:
                    conn, reused = self._new_conn(host, port, _remaining(deadline)), False
                    continue
                raise
            except BaseException:
                if not released:
                    with contextlib.suppress(Exception):
                        conn.close()
                raise
        raise http.client.RemoteDisconnected("connection closed")


_POOL = GlabHttpPool()
atexit.register(_POOL.close_all)


def _redact(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def _safe_error_detail(body_text: str, token: str) -> str:
    detail = ""
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            msg = parsed.get("message") or parsed.get("error_description") or parsed.get("error")
            if isinstance(msg, str):
                detail = msg
            elif msg is not None:
                detail = json.dumps(msg)
    except ValueError:
        pass
    if not detail:
        detail = body_text.strip()
    return _redact(detail, token)[:300]


def _build_headers(auth: HostAuth, body: bytes | None) -> dict[str, str]:
    headers = {
        "User-Agent": "greenlight-glab-http/1.0",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Connection": "keep-alive",
    }
    if auth.is_oauth2:
        headers["Authorization"] = f"Bearer {auth.token}"
    else:
        headers["PRIVATE-TOKEN"] = auth.token
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    return headers


def _map_response(
    cmd: Sequence[str],
    auth: HostAuth,
    status: int,
    reason: str,
    headers: dict[str, str],
    raw: bytes,
) -> subprocess.CompletedProcess[str] | None:
    if 300 <= status < 400:
        return None
    if status == 401:
        with _LOCK:
            _UNAUTH_CACHE[auth.host] = (auth.cfg_stat, _token_digest(auth.token))
        invalidate_config_cache()
        return None
    text = raw.decode("utf-8", errors="replace")
    if 200 <= status < 300:
        return subprocess.CompletedProcess(list(cmd), 0, text, "")
    safe_reason = _redact(reason, auth.token)[:100]
    detail = _safe_error_detail(text, auth.token)
    ra = headers.get("retry-after", "").strip()
    ra_note = f" (Retry-After: {ra})" if status == 429 and ra.isdigit() else ""
    err = f"HTTP {status} {safe_reason}{ra_note}".strip()
    if detail:
        err = f"{err}: {detail}"
    return subprocess.CompletedProcess(list(cmd), 1, "", _redact(err, auth.token))


def try_request(
    cmd: Sequence[str],
    *,
    timeout: float | None = 45.0,
    resolve_argv: Callable[[Sequence[str]], Sequence[str]] | None = None,
    pool: GlabHttpPool | None = None,
    require_native_binary: bool = True,
) -> subprocess.CompletedProcess[str] | None:
    """Attempt a read-only `glab api` request via pooled HTTPS; return None to fall back to `glab`."""
    req = parse_glab_api_cmd(cmd)
    if req is None:
        return None
    if require_native_binary and not is_native_glab_binary(cmd[0], resolve_argv):
        return None
    auth = resolve_host_auth(req.host)
    if auth is None:
        return None
    eff_timeout = float(timeout) if timeout is not None else 45.0
    full_path = f"/{auth.subfolder}{req.path}" if auth.subfolder else req.path
    headers = _build_headers(auth, req.body)
    active_pool = _POOL if pool is None else pool
    try:
        status, reason, resp_headers, raw = active_pool.request(
            auth.api_host, auth.port, req.method, full_path, headers, req.body, eff_timeout,
        )
    except _ConnectTimeoutError:
        return None
    except TimeoutError:
        raise subprocess.TimeoutExpired(list(cmd), eff_timeout) from None
    except ssl.SSLCertVerificationError:
        with _LOCK:
            _FALLBACK_HOSTS.add(auth.host)
        return None
    except (OSError, http.client.HTTPException, ValueError, EOFError, zlib.error):
        return None
    return _map_response(cmd, auth, status, reason, resp_headers, raw)
