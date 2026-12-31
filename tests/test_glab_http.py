"""Unit tests for scripts/_gl/glab_http.py and its _gl/proc.py integration (loopback HTTP, no real network)."""
from __future__ import annotations

import contextlib
import errno
import gzip
import http.client
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from _gl import glab_http, proc
from _gl.quick_http import QuickHTTPServer


@pytest.fixture(autouse=True)
def _clean_glab_http(monkeypatch, tmp_path):
    glab_http.reset_caches()
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path / "glab-cfg"))
    for var in (
        "GREENLIGHT_GLAB_HTTP", "GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN",
        "GITLAB_HOST", "GITLAB_URI", "GL_HOST", "GITLAB_API_HOST",
        "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
        "CURL_CA_BUNDLE",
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


class _CountingServer(QuickHTTPServer):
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


def test_loopback_server_binds_without_reverse_dns(monkeypatch):
    """Test server uses QuickHTTPServer so slow/failing socket.getfqdn never stalls startup."""
    class _Ok(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

    monkeypatch.setattr(socket, "getfqdn", lambda *_a, **_k: (_ for _ in ()).throw(OSError("dns stalled")))
    srv, port = _start_loopback(_Ok)
    try:
        assert port > 0
    finally:
        srv.shutdown()
        srv.server_close()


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
        ["glab", "api", "graphql", "-f", "operationName=Op", "-f", "query=query Op { currentUser { username } }"],
        ["glab", "api", "graphql", "-F", "query=@q.graphql"],
        ["glab", "api", "graphql", "-F", "x=@file.txt", "-f", "query={ currentUser { username } }"],
        ["glab", "api", "graphql", "-F", "flag=True", "-f", "query={ currentUser { username } }"],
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
        token: "dummy" # inline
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
    # Main host with subfolder; repr never exposes token
    a = glab_http.resolve_host_auth("")
    assert a is not None and a.host == "gitlab.com" and a.api_host == "gitlab.com" and a.port == 443
    assert a.subfolder == "apps/gitlab" and a.token == "dummy" and a.is_oauth2 is False
    assert "dummy" not in repr(a)
    # Cached hit returns same auth
    assert glab_http.resolve_host_auth("gitlab.com") == a

    # Self-hosted OAuth2 with custom port
    c = glab_http.resolve_host_auth("corp.example.com")
    assert c is not None and c.host == "corp.example.com" and c.api_host == "api.corp.example.com"
    assert c.port == 8443 and c.subfolder == "" and c.token == "oauth-tok-1" and c.is_oauth2 is True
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

    # Env token applies to the default host; for a non-default --hostname whose config token differs, fall back to glab
    monkeypatch.setenv("OAUTH_TOKEN", "env-oauth-tok")
    oa = glab_http.resolve_host_auth("")
    assert oa is not None and oa.token == "env-oauth-tok" and oa.is_oauth2 is True
    assert glab_http.resolve_host_auth("corp.example.com") is None
    assert glab_http.resolve_host_auth("keyring.example.com") is None
    monkeypatch.setenv("GITLAB_HOST", "keyring.example.com")
    ka = glab_http.resolve_host_auth("keyring.example.com")
    assert ka is not None and ka.token == "env-oauth-tok" and ka.is_oauth2 is True
    monkeypatch.delenv("GITLAB_HOST")
    monkeypatch.setenv("GITLAB_TOKEN", "env-pat-tok")
    pa = glab_http.resolve_host_auth("gitlab.com")
    assert pa is not None and pa.token == "env-pat-tok" and pa.is_oauth2 is False
    # GITLAB_TOKEN + non-default --hostname with its own config token -> fall back when they differ, allow when identical
    assert glab_http.resolve_host_auth("corp.example.com") is None
    monkeypatch.setenv("GITLAB_TOKEN", "oauth-tok-1")
    # Same token string, but config is OAuth2 (Bearer) while GITLAB_TOKEN is PAT (PRIVATE-TOKEN) -> fall back
    assert glab_http.resolve_host_auth("corp.example.com") is None
    monkeypatch.setenv("GITLAB_HOST", "corp.example.com")
    monkeypatch.setenv("GITLAB_TOKEN", "dummy")
    same_pat = glab_http.resolve_host_auth("gitlab.com")
    assert same_pat is not None and same_pat.token == "dummy" and same_pat.is_oauth2 is False
    monkeypatch.delenv("GITLAB_HOST")

    # Proxy env vars fall back unless NO_PROXY matches
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    assert glab_http.resolve_host_auth("gitlab.com") is None
    monkeypatch.setenv("NO_PROXY", "localhost,.gitlab.com,gitlab.com")
    assert glab_http.resolve_host_auth("gitlab.com") is not None
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("NO_PROXY")

    # GITLAB_API_HOST, CURL_CA_BUNDLE and GREENLIGHT_GLAB_HTTP=0 fall back
    monkeypatch.setenv("GITLAB_API_HOST", "api.alt.example.com")
    assert glab_http.resolve_host_auth("gitlab.com") is None
    monkeypatch.delenv("GITLAB_API_HOST")
    monkeypatch.setenv("CURL_CA_BUNDLE", "/tmp/ca.pem")
    assert glab_http.resolve_host_auth("gitlab.com") is None
    monkeypatch.delenv("CURL_CA_BUNDLE")
    monkeypatch.setenv("GREENLIGHT_GLAB_HTTP", "0")
    assert glab_http.resolve_host_auth("gitlab.com") is None


def test_yaml_inline_host_comment_nested_mappings_and_tags_never_cross_contaminate(tmp_path):
    """Inline comments on host headers, nested mapping keys, and YAML tags never leak one host's token to another."""
    _write_cfg(tmp_path, """
hosts:
    first.example.com:
        token: tok-first
        custom_headers:
          - name: X-One
            token: nested-not-host-token
    second.example.com: # work instance
        token: tok-second
    tagged.example.com:
        token: !!null
    anchored.example.com:
        token: &a tok-anchored
""")
    # first.example.com has custom_headers (fallback), and second.example.com gets its own token (never overwriting first)
    assert glab_http.resolve_host_auth("first.example.com") is None
    s = glab_http.resolve_host_auth("second.example.com")
    assert s is not None and s.token == "tok-second"
    assert glab_http.resolve_host_auth("tagged.example.com") is None
    assert glab_http.resolve_host_auth("anchored.example.com") is None

    # Verify two clean hosts with inline comment stay completely isolated, and mapping-style custom_headers falls back
    _write_cfg(tmp_path, """
host: &default corp.example.com
hosts:
    a.example.com:
        token: tok-a
    b.example.com: # comment on host header
        token: tok-b
    mapcustom.example.com:
        token: tok-m
        custom_headers:
            X-Foo: bar
""")
    glab_http.reset_caches()
    a = glab_http.resolve_host_auth("a.example.com")
    b = glab_http.resolve_host_auth("b.example.com")
    assert a is not None and a.token == "tok-a"
    assert b is not None and b.token == "tok-b"
    assert glab_http.resolve_host_auth("mapcustom.example.com") is None
    # Unsupported top-level host: must never fall back to gitlab.com or leak GITLAB_TOKEN to gitlab.com
    with mock.patch.dict("os.environ", {"GITLAB_TOKEN": "example-env-tok"}):
        assert glab_http.resolve_host_auth("") is None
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
        token: dummy-123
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
            assert seen_reqs[0][:3] == ("GET", "/sub/api/v4/user", "dummy-123")
            assert seen_reqs[2][:3] == ("POST", "/sub/api/graphql", "dummy-123")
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
    token = "dummy-redact-xyz"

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

            # 302 redirect returns None (clean fallback to glab CLI)
            assert glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "redirect"], pool=pool, require_native_binary=False) is None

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
                    timeout=5, tries=3, d=span_d, slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
                )
                assert json.loads(out) == {"ok": "after-429"}
                assert span_d.get("via") == "http" and span_d.get("rate_limited_tries") == 1

                span_d2: dict = {}
                out2 = proc.run_with_retries(
                    ["glab", "api", "--hostname", "gitlab.local", "transient"],
                    timeout=5, tries=3, d=span_d2, slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
                )
                assert json.loads(out2) == {"ok": "after-502"}
                assert span_d2.get("via") == "http" and span_d2.get("tries") == 2

                span_404: dict = {}
                with pytest.raises(RuntimeError) as exc_info:
                    proc.run_with_retries(
                        ["glab", "api", "--hostname", "gitlab.local", "notfound"],
                        timeout=5, tries=3, d=span_404, slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
                    )
                assert getattr(exc_info.value, "_gl_class", None) == "not_found"
                assert span_404.get("tries") == 1 and span_404.get("via") == "http"

            # 401 returns None (clean fallback to glab CLI for OAuth2 refresh)
            assert glab_http.try_request(["glab", "api", "--hostname", "gitlab.local", "unauth"], pool=pool, require_native_binary=False) is None
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_ssl_error_marks_host_fallback_and_stale_tls_reconnects(tmp_path):
    _write_cfg(tmp_path, """
hosts:
    sslfail.local:
        token: tok1
    connfail.local:
        token: tok2
    eof.local:
        token: tok3
""")
    ssl_pool = mock.MagicMock()
    ssl_pool.request.side_effect = ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
    assert glab_http.try_request(["glab", "api", "--hostname", "sslfail.local", "user"], pool=ssl_pool, require_native_binary=False) is None
    assert glab_http.resolve_host_auth("sslfail.local") is None

    # Transient TLS EOF / ZeroReturn does not blacklist the host
    eof_pool = mock.MagicMock()
    eof_pool.request.side_effect = ssl.SSLEOFError("EOF occurred in violation of protocol")
    assert glab_http.try_request(["glab", "api", "--hostname", "eof.local", "user"], pool=eof_pool, require_native_binary=False) is None
    assert glab_http.resolve_host_auth("eof.local") is not None

    err_pool = mock.MagicMock()
    err_pool.request.side_effect = ConnectionRefusedError("refused")
    assert glab_http.try_request(["glab", "api", "--hostname", "connfail.local", "user"], pool=err_pool, require_native_binary=False) is None
    assert glab_http.resolve_host_auth("connfail.local") is not None

    # Real GlabHttpPool reconnects once when a reused socket raises SSLEOFError or SSLZeroReturnError
    for exc_cls in (ssl.SSLEOFError, ssl.SSLZeroReturnError):
        created = 0

        class _FakeResp:
            status = 200
            reason = "OK"
            will_close = False
            length = 0

            def __init__(self, data: bytes):
                self._buf = data

            def read1(self, n: int = -1) -> bytes:
                out, self._buf = self._buf, b""
                return out

            def getheaders(self):
                return [("Content-Type", "application/json")]

        class _FakeConn:
            def __init__(self, fail_on_second: bool):
                self.sock = None
                self.timeout = 5.0
                self.calls = 0
                self.fail_on_second = fail_on_second

            def request(self, *_a, **_kw):
                self.calls += 1
                if self.fail_on_second and self.calls == 2:
                    raise exc_cls("stale tls socket")

            def getresponse(self):
                return _FakeResp(b'{"reconnected":true}')

            def close(self):
                return

        def _factory(_h, _p, _t):
            nonlocal created
            created += 1
            return _FakeConn(fail_on_second=(created == 1))

        real_pool = glab_http.GlabHttpPool(conn_factory=_factory)
        try:
            r1 = glab_http.try_request(["glab", "api", "--hostname", "eof.local", "user"], pool=real_pool, require_native_binary=False)
            r2 = glab_http.try_request(["glab", "api", "--hostname", "eof.local", "user"], pool=real_pool, require_native_binary=False)
            assert r1 is not None and r2 is not None and json.loads(r2.stdout) == {"reconnected": True}
            assert created == 2
        finally:
            real_pool.close_all()


def test_real_loopback_tls_verification_rejects_untrusted_cert(tmp_path):
    """Production default HTTPSConnection verifies TLS certificates and rejects untrusted self-signed certs."""
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl not available")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(cert),
         "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1"],
        check=True, capture_output=True,
    )

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = _CountingServer(_H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        _write_cfg(tmp_path, f"hosts:\n    tls.local:\n        api_host: 127.0.0.1:{port}\n        token: tok\n")
        pool = glab_http.GlabHttpPool()  # default factory: real HTTPSConnection + ssl.create_default_context()
        try:
            assert glab_http.try_request(["glab", "api", "--hostname", "tls.local", "user"], pool=pool, require_native_binary=False) is None
            assert glab_http.resolve_host_auth("tls.local") is None
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_security_redaction_gzip_bomb_truncated_body_401_memo_and_deadline(tmp_path, monkeypatch):
    """Covers token boundary/reason redaction, gzip bomb cap, truncated body/gzip, 401 memoization, and overall deadline."""
    token = "dummy-boundary-value"
    unauth_hits = 0

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            nonlocal unauth_hits
            if self.path.endswith("/boundary"):
                body = ("x" * 290 + token + "tail").encode("utf-8")
                self.send_response(400, f"Bad {token}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.endswith("/bomb"):
                gz = gzip.compress(b"A" * 4096)
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path.endswith("/badgzip"):
                bad = b"\x1f\x8b\x08\x00truncated"
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(bad)))
                self.end_headers()
                self.wfile.write(bad)
            elif self.path.endswith("/multigzip"):
                gz = gzip.compress(b'{"a":') + gzip.compress(b"1}")
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path.endswith("/multigzipbomb"):
                gz = gzip.compress(b"A" * 400) + gzip.compress(b"B" * 400)
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path.endswith("/multigzipjunk"):
                gz = gzip.compress(b'{"ok":true}') + b"trailing-garbage"
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path.endswith("/manygzip"):
                gz = gzip.compress(b"") * 200
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)
            elif self.path.endswith("/chunked"):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (b'{"chunk":', b"true}"):
                    self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            elif self.path.endswith("/chunked-slow"):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"2\r\n{}\r\n0\r\n")
                self.wfile.flush()
                # Fragment a single trailer line across 12 slow writes (600ms total) to test per-recv deadline refresh
                for piece in (b"X", b"-", b"T", b":", b" ", b"a", b"b", b"c", b"d", b"\r", b"\n", b"\r\n"):
                    time.sleep(0.05)
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(piece)
                        self.wfile.flush()
            elif self.path.endswith("/trunc"):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"partial":')
                self.close_connection = True
            elif self.path.endswith("/trickle"):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                for _ in range(20):
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(b"a" * 5)
                        self.wfile.flush()
                    time.sleep(0.04)
            elif self.path.endswith("/unauth"):
                unauth_hits += 1
                self.send_response(401)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

    srv, port = _start_loopback(Handler)
    try:
        cfg_p = _write_cfg(tmp_path, f"hosts:\n    sec.local:\n        api_host: 127.0.0.1:{port}\n        token: {token}\n")
        pool = glab_http.GlabHttpPool(conn_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t))
        try:
            # 1. Token crossing 300-char boundary AND echoed in HTTP reason phrase is fully redacted
            res = glab_http.try_request(["glab", "api", "--hostname", "sec.local", "boundary"], pool=pool, require_native_binary=False)
            assert res is not None and res.returncode == 1
            assert token not in res.stderr and "tok-boundary" not in res.stderr and "[REDACTED]" in res.stderr

            # 2. Gzip bomb exceeding _MAX_BODY_BYTES decompressed falls back cleanly (single & multi-member)
            monkeypatch.setattr(glab_http, "_MAX_BODY_BYTES", 512)
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "bomb"], pool=pool, require_native_binary=False) is None
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "multigzipbomb"], pool=pool, require_native_binary=False) is None
            monkeypatch.setattr(glab_http, "_MAX_BODY_BYTES", 50 * 1024 * 1024)

            # 2b. Valid multi-member gzip decodes; trailing garbage & excessive members fail closed; chunked reuses pooled socket
            mg = glab_http.try_request(["glab", "api", "--hostname", "sec.local", "multigzip"], pool=pool, require_native_binary=False)
            assert mg is not None and json.loads(mg.stdout) == {"a": 1}
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "multigzipjunk"], pool=pool, require_native_binary=False) is None
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "manygzip"], pool=pool, require_native_binary=False) is None
            ch = glab_http.try_request(["glab", "api", "--hostname", "sec.local", "chunked"], pool=pool, require_native_binary=False)
            assert ch is not None and json.loads(ch.stdout) == {"chunk": True}
            socks_after_chunked = srv.accepted_sockets
            ch2 = glab_http.try_request(["glab", "api", "--hostname", "sec.local", "multigzip"], pool=pool, require_native_binary=False)
            assert ch2 is not None and json.loads(ch2.stdout) == {"a": 1}
            assert srv.accepted_sockets == socks_after_chunked

            # 2c. Trickling fragmented single trailer line cannot escape the monotonic deadline
            t_ch = time.monotonic()
            with pytest.raises(subprocess.TimeoutExpired):
                glab_http.try_request(["glab", "api", "--hostname", "sec.local", "chunked-slow"], timeout=0.08, pool=pool, require_native_binary=False)
            assert time.monotonic() - t_ch < 0.30

            # 3. Malformed/truncated gzip falls back cleanly without releasing/closing another worker's socket
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "badgzip"], pool=pool, require_native_binary=False) is None
            assert not pool._idle.get(("127.0.0.1", port))

            # 4. Truncated Content-Length body never returns rc=0
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "trunc"], pool=pool, require_native_binary=False) is None

            # 5. Slow trickling response hits overall monotonic deadline mid-body (via read1, not after all 0.8s arrive)
            t0 = time.monotonic()
            with pytest.raises(subprocess.TimeoutExpired):
                glab_http.try_request(["glab", "api", "--hostname", "sec.local", "trickle"], timeout=0.15, pool=pool, require_native_binary=False)
            assert time.monotonic() - t0 < 0.45

            # 6. 401 is memoized for unchanged (config stat, token) so repeated calls don't keep failing over HTTP
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "unauth"], pool=pool, require_native_binary=False) is None
            assert glab_http.try_request(["glab", "api", "--hostname", "sec.local", "unauth"], pool=pool, require_native_binary=False) is None
            assert unauth_hits == 1
            # Updating config with a new token clears the 401 block
            cfg_p.write_text(f"hosts:\n    sec.local:\n        api_host: 127.0.0.1:{port}\n        token: new-tok-2\n", encoding="utf-8")
            assert glab_http.resolve_host_auth("sec.local") is not None
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_proc_end_to_end_native_glab_uses_http_with_zero_subprocesses(tmp_path, monkeypatch):
    """Unpatched proc.run_with_retries -> glab_http.try_request (require_native_binary=True) executes 0 subprocesses."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_elf = bindir / "glab"
    fake_elf.write_bytes(b"\x7fELF" + b"\x00" * 32)
    fake_elf.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))

    class _H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            body = b'{"username":"e2e"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_loopback(_H)
    try:
        _write_cfg(tmp_path, f"hosts:\n    gitlab.com:\n        api_host: 127.0.0.1:{port}\n        token: tok-e2e\n")
        pool = glab_http.GlabHttpPool(conn_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t))
        monkeypatch.setattr(glab_http, "_POOL", pool)
        try:
            span_d: dict = {}
            out = proc.run_with_retries(
                ["glab", "api", "user"], timeout=5, tries=1, d=span_d,
                slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
            )
            assert json.loads(out) == {"username": "e2e"}
            assert span_d.get("via") == "http"
            # Note: fake_elf is not a real executable ELF (would raise OSError if subprocess.run were called)
        finally:
            pool.close_all()
    finally:
        srv.shutdown()
        srv.server_close()


def test_proc_falls_back_to_subprocess_when_glab_config_missing(tmp_path, monkeypatch):
    """When no glab config or token is available, proc.run_with_retries falls back to subprocess.run."""
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["glab"], 0, "[]", "")):
        out = proc.run_with_retries(
            ["glab", "api", "user"], timeout=5, tries=1,
            slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
        )
        assert out == "[]"


def test_proc_fallback_timeout_budget_and_non_glab_untouched(monkeypatch):
    """HTTP fallback deducts elapsed HTTP time from CLI timeout, expires before spawning if exhausted, and leaves non-glab untouched."""
    seen_timeouts: list[float | None] = []
    now = [100.0]

    def fake_run(argv, **kw):
        seen_timeouts.append(kw.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(proc.time, "monotonic", lambda: now[0])

    # 1. Partial budget spent in try_request -> subprocess.run receives exact remaining timeout
    def slow_fallback(*_a, **_kw):
        now[0] += 0.2
        return None

    with mock.patch.object(glab_http, "try_request", side_effect=slow_fallback):
        out = proc.run_with_retries(
            ["glab", "api", "user"], timeout=0.5, tries=1,
            slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
        )
    assert out == "ok" and seen_timeouts == [pytest.approx(0.3)]

    # 2. Exhausted budget in try_request -> TimeoutExpired raised without calling subprocess.run
    seen_timeouts.clear()
    with mock.patch.object(glab_http, "try_request", side_effect=slow_fallback), \
            pytest.raises(subprocess.TimeoutExpired):
        proc.run_with_retries(
            ["glab", "api", "user"], timeout=0.1, tries=1,
            slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
        )
    assert seen_timeouts == []

    # 3. Non-glab command receives the exact untouched timeout
    out_other = proc.run_with_retries(
        ["git", "status"], timeout=12.5, tries=1,
        slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
    )
    assert out_other == "ok" and seen_timeouts == [12.5]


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
        token: example-oauth-tok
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
            assert seen_auth[-1] == "Bearer example-oauth-tok"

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


class _StalledConnectSocket(socket.socket):
    """Real socket subclass backed by a full pipe fd so selectors.select() genuinely blocks on EVENT_WRITE."""

    def __init__(self, af: int, socktype: int, proto: int) -> None:
        super().__init__(socket.AF_INET, socket.SOCK_STREAM, 0)
        self._r_fd, self._w_fd = os.pipe()
        os.set_blocking(self._w_fd, False)
        chunk = b"x" * 65536
        while True:
            try:
                os.write(self._w_fd, chunk)
            except BlockingIOError:
                break
        self.closed_pipe = False

    def fileno(self) -> int:
        return self._w_fd

    def setblocking(self, flag: bool) -> None:
        return

    def connect_ex(self, address) -> int:
        return errno.EINPROGRESS

    def close(self) -> None:
        if not self.closed_pipe:
            self.closed_pipe = True
            for fd in (self._r_fd, self._w_fd):
                with contextlib.suppress(OSError):
                    os.close(fd)
        super().close()


def test_happy_eyeballs_dead_first_addr_and_connect_timeout_fallback(tmp_path, monkeypatch):
    """Dead/dropped IPv6 first address fails over to IPv4 via Happy Eyeballs; total connect timeout falls back to glab."""
    # 1. Family interleaving preserves per-family order while alternating AF_INET6 / AF_INET
    raw_addrs = [
        (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:db8::1", 443, 0, 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:db8::2", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443)),
    ]
    interleaved = glab_http._interleave_addrs(raw_addrs)
    assert [a[0] for a in interleaved] == [socket.AF_INET6, socket.AF_INET, socket.AF_INET6]

    class OkHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            body = b'{"dual_stack":"ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv, port = _start_loopback(OkHandler)
    stalled_socks: list[_StalledConnectSocket] = []
    real_socket = socket.socket

    def _socket_factory(af, socktype, proto=0, fileno=None):
        if af == socket.AF_INET6 and fileno is None:
            s = _StalledConnectSocket(af, socktype, proto)
            stalled_socks.append(s)
            return s
        return real_socket(af, socktype, proto, fileno=fileno)

    try:
        # 2. Dead IPv6 first + live IPv4 second through REAL _PooledHTTPSConnection (even on tight 0.4s budget!)
        # Match a socket with TCP_NODELAY explicitly enabled (4 on macOS, 1 on Linux).
        with real_socket(socket.AF_INET, socket.SOCK_STREAM) as reference:
            reference.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            enabled = reference.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
        wrapped_info: list[tuple[str, int]] = []

        class _PassthroughSSLContext:
            def wrap_socket(self, sock, server_hostname=""):
                nodelay = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
                assert nodelay != 0
                wrapped_info.append((server_hostname, nodelay))
                assert sock.getpeername() == ("127.0.0.1", port)
                return sock

        monkeypatch.setattr(socket, "socket", _socket_factory)
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda h, p, *_a: [
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:db8::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port)),
            ],
        )

        _write_cfg(tmp_path, f"hosts:\n    gl.local:\n        api_host: gl.local:{port}\n        token: tok\n")
        pool = glab_http.GlabHttpPool()
        pool._ssl_ctx = _PassthroughSSLContext()  # type: ignore[assignment]
        try:
            t0 = time.monotonic()
            res = glab_http.try_request(
                ["glab", "api", "--hostname", "gl.local", "user"],
                timeout=1.0, pool=pool, require_native_binary=False,
            )
            elapsed = time.monotonic() - t0
            assert res is not None and res.returncode == 0 and json.loads(res.stdout) == {"dual_stack": "ok"}
            assert elapsed < 0.9
            assert wrapped_info == [("gl.local", enabled)]
            assert stalled_socks and all(s.closed_pipe for s in stalled_socks)
        finally:
            pool.close_all()

        # 3. All addresses silently drop -> bounded by _CONNECT_TIMEOUT_S even when caller timeout is large (10s)
        stalled_socks.clear()
        monkeypatch.setattr(glab_http, "_CONNECT_TIMEOUT_S", 0.15)
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda h, p, *_a: [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("2001:db8::1", port, 0, 0))],
        )
        pool2 = glab_http.GlabHttpPool()
        pool2._ssl_ctx = _PassthroughSSLContext()  # type: ignore[assignment]
        try:
            t0 = time.monotonic()
            fallback = glab_http.try_request(
                ["glab", "api", "--hostname", "gl.local", "user"],
                timeout=10.0, pool=pool2, require_native_binary=False,
            )
            elapsed = time.monotonic() - t0
            assert fallback is None
            assert 0.1 <= elapsed < 1.0
            assert stalled_socks and all(s.closed_pipe for s in stalled_socks)

            # 4. Through proc.run_with_retries, connect-timeout fallback hands remaining timeout budget to glab CLI
            seen_cli_timeouts: list[float | None] = []
            orig_try = glab_http.try_request
            monkeypatch.setattr(
                glab_http, "try_request",
                lambda cmd, *, timeout=45.0, resolve_argv=None: orig_try(
                    cmd, timeout=timeout, resolve_argv=resolve_argv, pool=pool2, require_native_binary=False,
                ),
            )
            with mock.patch.object(
                proc.subprocess, "run",
                side_effect=lambda argv, **kw: (
                    seen_cli_timeouts.append(kw.get("timeout")) or subprocess.CompletedProcess(argv, 0, '{"from":"glab"}', "")
                ),
            ):
                out = proc.run_with_retries(
                    ["glab", "api", "--hostname", "gl.local", "user"],
                    timeout=10.0, tries=1, slot_cm=lambda *_a, **_kw: contextlib.nullcontext(),
                )
            assert json.loads(out) == {"from": "glab"}
            assert len(seen_cli_timeouts) == 1 and seen_cli_timeouts[0] is not None and seen_cli_timeouts[0] > 8.0

            # 5. Kernel-reported ETIMEDOUT on connect falls back to glab (returns None, never TimeoutExpired)
            monkeypatch.setattr(
                glab_http, "_start_nonblocking_connect",
                lambda _res: (None, False, OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))),
            )
            assert orig_try(
                ["glab", "api", "--hostname", "gl.local", "user"],
                timeout=10.0, pool=pool2, require_native_binary=False,
            ) is None
        finally:
            pool2.close_all()
    finally:
        srv.shutdown()
        srv.server_close()
