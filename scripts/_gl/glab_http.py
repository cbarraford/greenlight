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
import gzip
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_MAX_IDLE_PER_HOST = 8
_IDLE_TTL_S = 60.0
_MAX_BODY_BYTES = 50 * 1024 * 1024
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
)
_READONLY_GQL_RE = re.compile(r"^(?:query(?:\s|\(|$|\{)|\{)")
_WRITE_GQL_OP_RE = re.compile(r"(?:^|[}\s])(?:mutation|subscription)(?:\s|\(|$|\{)")
_PLACEHOLDER_RE = re.compile(r"(?:^|/):")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_HOST_CHARS_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")
_LOCK = threading.Lock()
_CONFIG_CACHE: tuple[tuple[str, int, int, int] | None, dict[str, Any]] = (None, {})
_BIN_CACHE: tuple[tuple[str, str, int, int, int] | None, bool] = (None, False)
_FALLBACK_HOSTS: set[str] = set()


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
    token: str
    is_oauth2: bool = False


def reset_caches() -> None:
    """Clear config, binary, and host-fallback caches and close pooled connections."""
    global _CONFIG_CACHE, _BIN_CACHE
    with _LOCK:
        _CONFIG_CACHE = (None, {})
        _BIN_CACHE = (None, False)
        _FALLBACK_HOSTS.clear()
    _POOL.close_all()


def invalidate_config_cache() -> None:
    """Drop the cached `glab` config so a refreshed token is re-read on the next call."""
    global _CONFIG_CACHE
    with _LOCK:
        _CONFIG_CACHE = (None, {})


def _http_disabled() -> bool:
    raw = os.environ.get("GREENLIGHT_GLAB_HTTP", "1").strip().lower()
    return raw in _FALSY


def _coerce_field(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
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
        if k == "query":
            query = v
        else:
            variables[k] = _coerce_field(v) if typed else v
    if not query or not _is_readonly_graphql(query):
        return None
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return GlabRequest(host=host, method="POST", path="/api/graphql", body=body, is_graphql=True)


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s[0] == '"':
        if m := re.match(r'^"((?:[^"\\]|\\.)*)"(?:\s*(?:#.*)?)?$', s):
            return m.group(1).replace('\\"', '"').replace("\\\\", "\\")
    elif s[0] == "'":
        if m := re.match(r"^'((?:[^']|'')*)'(?:\s*(?:#.*)?)?$", s):
            return m.group(1).replace("''", "'")
    return re.sub(r"\s+#.*$", "", s).strip()


def _parse_host_kv(entry: dict[str, Any], stripped: str, cur_key: str) -> str:
    if stripped.startswith("- "):
        if cur_key == "custom_headers":
            entry["custom_headers"] = "present"
        return cur_key
    if ":" not in stripped:
        return cur_key
    k, v = stripped.split(":", 1)
    key = k.strip()
    val = _unquote_yaml_scalar(v)
    if key == "custom_headers" and val in ("", "[]"):
        val = ""
    entry[key] = val
    return key


def _parse_glab_yaml(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML parser for `glab-cli/config.yml` (`host` and `hosts.<h>.*`)."""
    out: dict[str, Any] = {"host": "", "hosts": {}}
    in_hosts, host_indent, cur_host, cur_key = False, -1, "", ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_hosts = stripped == "hosts:"
            host_indent, cur_host, cur_key = -1, "", ""
            if not in_hosts and ":" in stripped and stripped.split(":", 1)[0].strip() == "host":
                out["host"] = _unquote_yaml_scalar(stripped.split(":", 1)[1])
            continue
        if not in_hosts:
            continue
        if host_indent < 0 or indent <= host_indent:
            if stripped.endswith(":"):
                host_indent, cur_key = indent, ""
                cur_host = _unquote_yaml_scalar(stripped[:-1]).lower()
                out["hosts"].setdefault(cur_host, {})
            continue
        if cur_host:
            cur_key = _parse_host_kv(out["hosts"][cur_host], stripped, cur_key)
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


def _load_glab_config() -> dict[str, Any]:
    global _CONFIG_CACHE
    path = _config_path()
    if path is None:
        return {"host": "", "hosts": {}}
    try:
        st = path.stat()
    except OSError:
        return {"host": "", "hosts": {}}
    key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CONFIG_CACHE[0] == key:
            return _CONFIG_CACHE[1]
    try:
        parsed = _parse_glab_yaml(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {"host": "", "hosts": {}}
    with _LOCK:
        _CONFIG_CACHE = (key, parsed)
    return parsed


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


def resolve_host_auth(explicit_host: str = "") -> HostAuth | None:
    """Resolve GitLab host, endpoint, and token from env + `glab` config, or None to fallback."""
    if _http_disabled() or os.environ.get("CURL_CA_BUNDLE"):
        return None
    cfg = _load_glab_config()
    raw_host = (
        explicit_host
        or next((v for k in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST") if (v := os.environ.get(k))), "")
        or str(cfg.get("host") or "")
        or "gitlab.com"
    )
    host = _normalize_host(raw_host)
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
    env_tok = _env_token()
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
    subfolder = str(hcfg.get("subfolder") or "").strip("/")
    return HostAuth(host=host, api_host=ep[0], port=ep[1], subfolder=subfolder, token=token, is_oauth2=is_oauth2)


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
    key = (path_env, exe, st.st_ino, st.st_mtime_ns, st.st_size)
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
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._context())

    def _borrow(self, host: str, port: int, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._idle.get((host, port))
            while bucket:
                conn, ts = bucket.pop()
                if now - ts <= self._idle_ttl:
                    chosen = conn
                    break
                stale.append(conn)
        for conn in stale:
            with contextlib.suppress(Exception):
                conn.close()
        if chosen is not None:
            chosen.timeout = timeout
            if chosen.sock is not None:
                with contextlib.suppress(OSError):
                    chosen.sock.settimeout(timeout)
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
        """Execute one read-only HTTP request, transparently retrying once on a stale pooled socket."""
        conn, reused = self._borrow(host, port, timeout)
        for attempt in range(2):
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read(_MAX_BODY_BYTES + 1)
                if len(raw) > _MAX_BODY_BYTES:
                    with contextlib.suppress(Exception):
                        conn.close()
                    raise ValueError("response body exceeds safety limit")
                status, reason = resp.status, resp.reason or ""
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                keep = (
                    not resp.will_close
                    and status < 500
                    and resp_headers.get("connection", "").lower() != "close"
                )
                if keep:
                    self._release(host, port, conn)
                else:
                    with contextlib.suppress(Exception):
                        conn.close()
                if resp_headers.get("content-encoding", "").lower() == "gzip" and raw:
                    raw = gzip.decompress(raw)
                return status, reason, resp_headers, raw
            except _STALE_CONN_ERRORS:
                with contextlib.suppress(Exception):
                    conn.close()
                if reused and attempt == 0:
                    conn, reused = self._new_conn(host, port, timeout), False
                    continue
                raise
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.close()
                raise
        raise http.client.RemoteDisconnected("connection closed")


_POOL = GlabHttpPool()
atexit.register(_POOL.close_all)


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
    detail = detail[:300]
    if token:
        detail = detail.replace(token, "[REDACTED]")
    return detail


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
        invalidate_config_cache()
        return None
    text = raw.decode("utf-8", errors="replace")
    if 200 <= status < 300:
        return subprocess.CompletedProcess(list(cmd), 0, text, "")
    detail = _safe_error_detail(text, auth.token)
    ra = headers.get("retry-after", "").strip()
    ra_note = f" (Retry-After: {ra})" if status == 429 and ra.isdigit() else ""
    err = f"HTTP {status} {reason}{ra_note}".strip()
    if detail:
        err = f"{err}: {detail}"
    return subprocess.CompletedProcess(list(cmd), 1, "", err)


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
    except TimeoutError:
        raise subprocess.TimeoutExpired(list(cmd), eff_timeout) from None
    except ssl.SSLError:
        with _LOCK:
            _FALLBACK_HOSTS.add(auth.host)
        return None
    except (OSError, http.client.HTTPException, ValueError, gzip.BadGzipFile):
        return None
    return _map_response(cmd, auth, status, reason, resp_headers, raw)
