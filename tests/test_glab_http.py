"""Unit tests for scripts/_gl/glab_http.py and its _gl/proc.py integration (loopback HTTP, no real network)."""
from __future__ import annotations

import contextlib
import gzip
import http.client
import http.server
import json
import ssl
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from _gl import glab_http, proc


@pytest.fixture(autouse=True)
def _clean_glab_http(monkeypatch, tmp_path):
    glab_http.reset_caches()
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path / "glab-cfg"))
    for var in (
        "GREENLIGHT_GLAB_HTTP", "GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN",
        "GITLAB_HOST", "GITLAB_URI", "GL_HOST", "HTTPS_PROXY", "https_proxy",
        "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy", "CURL_CA_BUNDLE",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    glab_http.reset_caches()


def _write_cfg(tmp_path: Path, text: str) -> Path:
    cfg_dir = tmp_path / "glab-cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    p = cfg_dir / "config.yml"
    p.write_text(text, encoding="utf-8")
    return p


class _CountingServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, handler_cls):
        self.accepted_sockets = 0
        super().__init__(("127.0.0.1", 0), handler_cls)

    def get_request(self):
        sock, addr = super().get_request()
        self.accepted_sockets += 1
        return sock, addr


def _start_loopback(handler_cls):
    srv = _CountingServer(handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    return srv, port


def test_parse_glab_api_cmd_valid_and_rejected():
    # REST GET forms
    r = glab_http.parse_glab_api_cmd(["glab", "api", "projects/acme%2Fapp/merge_requests?state=opened"])
    assert r == glab_http.GlabRequest(host="", method="GET", path="/api/v4/projects/acme%2Fapp/merge_requests?state=opened")

    r2 = glab_http.parse_glab_api_cmd(["glab", "api", "--hostname", "git.corp.local", "-X", "get", "/user"])
    assert r2 == glab_http.GlabRequest(host="git.corp.local", method="GET", path="/api/v4/user")

    r3 = glab_http.parse_glab_api_cmd(["glab", "api", "--hostname=git.corp.local", "--method=GET", "user"])
    assert r3 == glab_http.GlabRequest(host="git.corp.local", method="GET", path="/api/v4/user")

    # Read-only GraphQL forms
    g = glab_http.parse_glab_api_cmd([
        "glab", "api", "graphql",
        "-f", "path=acme/app",
        "-F", "limit=20",
        "-F", "draft=false",
        "-F", "flag=true",
        "-F", "empty=null",
        "-F", "label=foo",
        "-f", "query=# lead comment\nquery($path: ID!) { project(fullPath: $path) { id } }",
    ])
    assert g is not None and g.is_graphql and g.method == "POST" and g.path == "/api/graphql"
    payload = json.loads(g.body.decode("utf-8"))  # type: ignore[union-attr]
    assert payload["variables"] == {"path": "acme/app", "limit": 20, "draft": False, "flag": True, "empty": None, "label": "foo"}

    g2 = glab_http.parse_glab_api_cmd(["glab", "api", "-X", "POST", "graphql", "--raw-field=query={ currentUser { username } }"])
    assert g2 is not None and g2.is_graphql

    # Rejected commands -> fallback to glab CLI
    rejected = [
        ["gh", "api", "user"],
        ["glab", "mr", "list"],
        ["glab", "api"],
        ["glab", "api", "-X", "POST", "projects/1/notes"],
        ["glab", "api", "-X", "DELETE", "projects/1/branches/x"],
        ["glab", "api", "projects/1/notes", "-f", "body=hi"],
        ["glab", "api", "--paginate", "projects/1/merge_requests"],
        ["glab", "api", "-H", "X-Custom: 1", "user"],
        ["glab", "api", "--hostname"],
        ["glab", "api", "-X"],
        ["glab", "api", "-f", "noequals", "graphql"],
        ["glab", "api", "user", "extra"],
        ["glab", "api", "https://gitlab.com/api/v4/user"],
        ["glab", "api", "projects/:fullpath/merge_requests"],
        ["glab", "api", "projects/1/merge_requests\r\nX-Injected: 1"],
        ["glab", "api", "graphql"],
        ["glab", "api", "-X", "GET", "graphql", "-f", "query={ currentUser { username } }"],
        ["glab", "api", "graphql", "-f", "query=mutation { mergeRequestUpdate(input: {}) { errors } }"],
        ["glab", "api", "graphql", "-f", "query=subscription { mergeRequestMergeStatusUpdated { id } }"],
        ["glab", "api", "graphql", "-f", "query=query { a } mutation { b }"],
    ]
    for cmd in rejected:
        assert glab_http.parse_glab_api_cmd(cmd) is None, cmd


def test_resolve_host_auth_config_env_and_fallbacks(tmp_path, monkeypatch):
    _write_cfg(tmp_path, """
host: gitlab.com
hosts:
    gitlab.com:
        api_protocol: https
        api_host: gitlab.com
        subfolder: /apps/gitlab/
        custom_headers: []
        token: "glpat-main-tok" # inline
    corp.example.com:
        api_host: "api.corp.example.com:8443"
        token: 'oauth-tok-1'
        is_oauth2: true
    ipv6.example.com:
        api_host: "[::1]:8443"
        token: tok6
    keyring.example.com:
        use_keyring: true
        token: stale-plaintext
    mtls.example.com:
        client_cert: /etc/ssl/client.pem
        token: tok
    customhdr.example.com:
        custom_headers:
          - name: X-Extra
            value: foo
        token: tok
    http.example.com:
        api_protocol: http
        token: tok
    skiptls.example.com:
        skip_tls_verify: true
        token: tok
    proxied.example.com:
        proxy: http://proxy.local:8080
        token: tok
    notoken.example.com:
        api_protocol: https
""")
    # Main host with subfolder
    a = glab_http.resolve_host_auth("")
    assert a == glab_http.HostAuth(
        host="gitlab.com", api_host="gitlab.com", port=443,
        subfolder="apps/gitlab", token="glpat-main-tok", is_oauth2=False,
    )
    # Cached hit returns same auth
    assert glab_http.resolve_host_auth("gitlab.com") == a

    # Self-hosted OAuth2 with custom port
    c = glab_http.resolve_host_auth("corp.example.com")
    assert c == glab_http.HostAuth(
        host="corp.example.com", api_host="api.corp.example.com", port=8443,
        subfolder="", token="oauth-tok-1", is_oauth2=True,
    )
    # IPv6 api_host
    v6 = glab_http.resolve_host_auth("ipv6.example.com")
    assert v6 is not None and v6.api_host == "::1" and v6.port == 8443

    # Custom transport / auth hosts -> None (fallback)
    for bad in (
        "keyring.example.com", "mtls.example.com", "customhdr.example.com",
        "http.example.com", "skiptls.example.com", "proxied.example.com", "notoken.example.com",
        "http://gitlab.com", "bad/host",
    ):
        assert glab_http.resolve_host_auth(bad) is None, bad

    # Env token overrides keyring & config
    monkeypatch.setenv("OAUTH_TOKEN", "env-oauth-tok")
    ka = glab_http.resolve_host_auth("keyring.example.com")
    assert ka is not None and ka.token == "env-oauth-tok" and ka.is_oauth2 is True
    monkeypatch.setenv("GITLAB_TOKEN", "env-pat-tok")
    pa = glab_http.resolve_host_auth("gitlab.com")
    assert pa is not None and pa.token == "env-pat-tok" and pa.is_oauth2 is False

    # Proxy env vars fall back unless NO_PROXY matches
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    assert glab_http.resolve_host_auth("gitlab.com") is None
    monkeypatch.setenv("NO_PROXY", "localhost,.gitlab.com,gitlab.com")
    assert glab_http.resolve_host_auth("gitlab.com") is not None
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("NO_PROXY")

    # CURL_CA_BUNDLE and GREENLIGHT_GLAB_HTTP=0 fall back
    monkeypatch.setenv("CURL_CA_BUNDLE", "/tmp/ca.pem")
    assert glab_http.resolve_host_auth("gitlab.com") is None
    monkeypatch.delenv("CURL_CA_BUNDLE")
    monkeypatch.setenv("GREENLIGHT_GLAB_HTTP", "0")
    assert glab_http.resolve_host_auth("gitlab.com") is None


def test_is_native_glab_binary_distinguishes_stubs_from_native(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    glab_path = bindir / "glab"

    # Script stub (like uitest.py's Python glab stub) -> False
    glab_path.write_bytes(b"#!/usr/bin/env python3\nprint('stub')\n")
    glab_path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    glab_http.reset_caches()
    assert glab_http.is_native_glab_binary("glab") is False

    # Native ELF binary -> True
    glab_path.write_bytes(b"\x7fELF" + b"\x00" * 16)
    glab_http.reset_caches()
    assert glab_http.is_native_glab_binary("glab") is True

    # Mach-O binary -> True
    glab_path.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)
    glab_http.reset_caches()
    assert glab_http.is_native_glab_binary("glab") is True

    # Custom resolve_argv (bins.glab override) -> False
    assert glab_http.is_native_glab_binary("glab", resolve_argv=lambda c: ["/custom/glab", *c[1:]]) is False
    # Path-qualified cmd[0] -> False
    assert glab_http.is_native_glab_binary("/usr/bin/glab") is False
    # Missing binary -> False
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    glab_http.reset_caches()
    assert glab_http.is_native_glab_binary("glab") is False


def test_loopback_keepalive_reuse_gzip_graphql_and_stale_reconnect(tmp_path):
    seen_reqs: list[tuple[str, str, str, bytes]] = []
    state = {"drop_once": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            seen_reqs.append(("GET", self.path, self.headers.get("PRIVATE-TOKEN", ""), b""))
            if self.path.endswith("/gzip"):
                payload = gzip.compress(json.dumps({"ok": True}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path.endswith("/drop-next"):
                # Send normal response, then close socket on next read (simulates server idle timeout)
                body = json.dumps({"n": 1}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                state["drop_once"] = True
                return
            if state["drop_once"]:
                state["drop_once"] = False
                self.close_connection = True
                self.connection.close()
                return
            body = json.dumps({"path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(n)
            seen_reqs.append(("POST", self.path, self.headers.get("PRIVATE-TOKEN", ""), raw))
            body = json.dumps({"data": {"ok": True}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_loopback(Handler)
    try:
        _write_cfg(tmp_path, f"""
hosts:
    gitlab.local:
        api_host: 127.0.0.1:{port}
        subfolder: sub
        token: secret-pat-123
""")
        pool = glab_http.GlabHttpPool(
            max_idle=2,
            conn_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        try:
            # 4 sequential requests (REST GET, gzip GET, GraphQL POST, REST GET) reuse ONE TCP connection!
            p1 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "user"], pool=pool, require_native_binary=False)
            p2 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "gzip"], pool=pool, require_native_binary=False)
            p3 = glab_http.try_request(
                ["glab", "api", "--hostname", "gitlab.local", "graphql", "-f", "path=a/b", "-f", "query=query($path: ID!) { project(fullPath: $path) { id } }"],
                pool=pool, require_native_binary=False,
            )
            p4 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "projects/1/merge_requests"], pool=pool, require_native_binary=False)
            assert p1 is not None and json.loads(p1.stdout) == {"path": "/sub/api/v4/user"}
            assert p2 is not None and json.loads(p2.stdout) == {"ok": True}
            assert p3 is not None and json.loads(p3.stdout) == {"data": {"ok": True}}
            assert p4 is not None and json.loads(p4.stdout) == {"path": "/sub/api/v4/projects/1/merge_requests"}
            assert srv.accepted_sockets == 1, f"expected 1 keep-alive TCP socket, got {srv.accepted_sockets}"
            assert seen_reqs[0][:3] == ("GET", "/sub/api/v4/user", "secret-pat-123")
            assert seen_reqs[2][:3] == ("POST", "/sub/api/graphql", "secret-pat-123")
            assert json.loads(seen_reqs[2][3])["variables"] == {"path": "a/b"}

            # Stale pooled socket drops mid-request -> transparent 1-shot reconnect succeeds
            p5 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "drop-next"], pool=pool, require_native_binary=False)
            assert p5 is not None and p5.returncode == 0
            p6 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "after-drop"], pool=pool, require_native_binary=False)
            assert p6 is not None and p6.returncode == 0 and json.loads(p6.stdout) == {"path": "/sub/api/v4/after-drop"}
            assert srv.accepted_sockets == 2
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_status_mapping_privacy_fallback_and_proc_retries(tmp_path):
    counts = {"429": 0, "502": 0}
    token = "glpat-super-secret-xyz"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            def send(code, body_obj, extra=()):
                raw = (json.dumps(body_obj) if isinstance(body_obj, dict) else body_obj).encode("utf-8")
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(raw)))
                    for k, v in extra:
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(raw)

            if self.path.endswith("/notfound"):
                send(404, {"message": f"404 Not Found echo {token}"})
            elif self.path.endswith("/redirect"):
                send(302, "", extra=[("Location", "https://evil.example/steal")])
            elif self.path.endswith("/unauth"):
                send(401, {"error": "invalid_token"})
            elif self.path.endswith("/ratelimit"):
                counts["429"] += 1
                if counts["429"] == 1:
                    send(429, {"message": "Too many requests"}, extra=[("Retry-After", "1")])
                else:
                    send(200, {"ok": "after-429"})
            elif self.path.endswith("/transient"):
                counts["502"] += 1
                if counts["502"] == 1:
                    send(502, "bad gateway")
                else:
                    send(200, {"ok": "after-502"})
            elif self.path.endswith("/slow"):
                time.sleep(0.4)
                send(200, {"ok": True})
            else:
                send(200, {"ok": True})

    srv, port = _start_loopback(Handler)
    try:
        _write_cfg(tmp_path, f"""
hosts:
    gitlab.local:
        api_host: 127.0.0.1:{port}
        token: {token}
""")
        pool = glab_http.GlabHttpPool(
            conn_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        try:
            # 404 maps to rc=1 with token scrubbed
            p404 = glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "notfound"], pool=pool, require_native_binary=False)
            assert p404 is not None and p404.returncode == 1
            assert "404" in p404.stderr and "[REDACTED]" in p404.stderr and token not in p404.stderr

            # 302 redirect and 401 return None (clean fallback to glab CLI)
            assert glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "redirect"], pool=pool, require_native_binary=False) is None
            assert glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "unauth"], pool=pool, require_native_binary=False) is None

            # Timeout raises subprocess.TimeoutExpired
            with pytest.raises(subprocess.TimeoutExpired):
                glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "slow"], timeout=0.05, pool=pool, require_native_binary=False)

            # proc.run_with_retries integrates 429 Retry-After, 502 transient retry, and span_d["via"] == "http"
            orig_try = glab_http.try_request

            def _try_with_pool(cmd, *, timeout=45.0, resolve_argv=None):
                return orig_try(cmd, timeout=timeout, resolve_argv=resolve_argv, pool=pool, require_native_binary=False)

            with mock.patch.object(glab_http, "try_request", side_effect=_try_with_pool), \
                    mock.patch.object(proc.time, "sleep"):
                span_d: dict = {}
                out = proc.run_with_retries(
                    ["glab", "api", "--hostname", "gitlab.local", "ratelimit"],
                    timeout=5, tries=3, d=span_d, slot_cm=lambda *_a, **_kw: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *x: None),
                )
                assert json.loads(out) == {"ok": "after-429"}
                assert span_d.get("via") == "http" and span_d.get("rate_limited_tries") == 1

                span_d2: dict = {}
                out2 = proc.run_with_retries(
                    ["glab", "api", "--hostname", "gitlab.local", "transient"],
                    timeout=5, tries=3, d=span_d2, slot_cm=lambda *_a, **_kw: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *x: None),
                )
                assert json.loads(out2) == {"ok": "after-502"}
                assert span_d2.get("via") == "http" and span_d2.get("tries") == 2

                span_404: dict = {}
                with pytest.raises(RuntimeError) as exc_info:
                    proc.run_with_retries(
                        ["glab", "api", "--hostname", "gitlab.local", "notfound"],
                        timeout=5, tries=3, d=span_404, slot_cm=lambda *_a, **_kw: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *x: None),
                    )
                assert getattr(exc_info.value, "_gl_class", None) == "not_found"
                assert span_404.get("tries") == 1 and span_404.get("via") == "http"
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_ssl_error_marks_host_fallback_and_transport_error_falls_back(tmp_path):
    _write_cfg(tmp_path, """
hosts:
    sslfail.local:
        token: tok1
    connfail.local:
        token: tok2
""")
    ssl_pool = mock.MagicMock()
    ssl_pool.request.side_effect = ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
    assert glab_http.try_request(["glab", "api", "--hostname", "sslfail.local", "user"], pool=ssl_pool, require_native_binary=False) is None
    # Subsequent call skips HTTP immediately for this host without touching pool again
    assert glab_http.resolve_host_auth("sslfail.local") is None

    err_pool = mock.MagicMock()
    err_pool.request.side_effect = ConnectionRefusedError("refused")
    assert glab_http.try_request(["glab", "api", "--hostname", "connfail.local", "user"], pool=err_pool, require_native_binary=False) is None
    # Transport blip does not permanently blacklist the host
    assert glab_http.resolve_host_auth("connfail.local") is not None


def test_proc_respects_mocked_subprocess_run(tmp_path):
    """Tests patching subprocess.run must never be bypassed by glab_http."""
    _write_cfg(tmp_path, "hosts:\n    gitlab.com:\n        token: tok\n")
    with mock.patch.object(glab_http, "try_request", side_effect=AssertionError("must not bypass mocked subprocess.run")), \
            mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["glab"], 0, "[]", "")):
        out = proc.run_with_retries(
            ["glab", "api", "user"], timeout=5, tries=1,
            slot_cm=lambda *_a, **_kw: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *x: None),
        )
        assert out == "[]"


def test_pool_eviction_ttl_oauth_bearer_connection_close_and_body_cap(tmp_path, monkeypatch):
    seen_auth: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            body = b'{"ok":true}' if not self.path.endswith("/big") else b"x" * 2048
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            if self.path.endswith("/close"):
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_loopback(Handler)
    try:
        _write_cfg(tmp_path, f"""
hosts:
    oauth.local:
        api_host: 127.0.0.1:{port}
        token: oauth-secret
        is_oauth2: true
""")
        pool = glab_http.GlabHttpPool(
            max_idle=1,
            idle_ttl=0.05,
            conn_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        try:
            # OAuth2 sends Authorization: Bearer
            res = glab_http.try_request(["glab", "api", "--hostname", "oauth.local", "user"], pool=pool, require_native_binary=False)
            assert res is not None and res.returncode == 0
            assert seen_auth[-1] == "Bearer oauth-secret"

            # Idle TTL expiry evicts stale connection and opens a new one
            time.sleep(0.08)
            res2 = glab_http.try_request(["glab", "api", "--hostname", "oauth.local", "user"], pool=pool, require_native_binary=False)
            assert res2 is not None and res2.returncode == 0
            assert srv.accepted_sockets == 2

            # Pool max_idle=1 evicts oldest when releasing a 2nd connection
            c_extra = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            pool._release("127.0.0.1", port, c_extra)
            assert len(pool._idle[("127.0.0.1", port)]) == 1

            # Connection: close is not returned to pool
            res3 = glab_http.try_request(["glab", "api", "--hostname", "oauth.local", "close"], pool=pool, require_native_binary=False)
            assert res3 is not None and res3.returncode == 0

            # Oversized body falls back cleanly to None
            monkeypatch.setattr(glab_http, "_MAX_BODY_BYTES", 512)
            assert glab_http.try_request(["glab", "api", "--hostname", "oauth.local", "big"], pool=pool, require_native_binary=False) is None
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()
