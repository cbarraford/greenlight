"""Unit and live-tmux HTTP/SSE integration tests for scripts/web_terminal.py."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import web_terminal as wt  # noqa: E402

VALID_TOKEN = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"  # noqa: S105 - test fixture token


def _tmux_available() -> bool:
    return shutil.which("tmux") is not None


# ---- Bind, IP zone, peer, and host guardrails


def test_ip_zone_classification() -> None:
    assert wt.ip_zone("127.0.0.1") == "loopback"
    assert wt.ip_zone("::1") == "loopback"
    assert wt.ip_zone("::ffff:127.0.0.1") == "loopback"
    assert wt.ip_zone("100.64.0.1") == "tailscale"
    assert wt.ip_zone("100.127.255.254") == "tailscale"
    assert wt.ip_zone("fd7a:115c:a1e0::42") == "tailscale"
    assert wt.ip_zone("::ffff:100.100.10.2") == "tailscale"
    assert wt.ip_zone("192.168.1.50") == "private_lan"
    assert wt.ip_zone("10.0.0.8") == "private_lan"
    assert wt.ip_zone("172.16.4.2") == "private_lan"
    assert wt.ip_zone("fd12:3456::1") == "private_lan"
    for bad in ("0.0.0.0", "::", "", "not-an-ip", "8.8.8.8", "1.1.1.1", "169.254.1.1", "fe80::1", "224.0.0.1", "2001:4860:4860::8888", "::ffff:8.8.8.8"):
        assert wt.ip_zone(bad) == "forbidden", bad


def test_validate_bind_guardrails() -> None:
    assert wt.validate_bind("127.0.0.1") == ("127.0.0.1", "loopback")
    assert wt.validate_bind("localhost") == ("127.0.0.1", "loopback")
    assert wt.validate_bind("::1") == ("::1", "loopback")
    assert wt.validate_bind("100.88.12.34") == ("100.88.12.34", "tailscale")
    assert wt.validate_bind("fd7a:115c:a1e0::1") == ("fd7a:115c:a1e0::1", "tailscale")
    with pytest.raises(ValueError, match="allow_private_lan"):
        wt.validate_bind("192.168.1.25", allow_private_lan=False)
    assert wt.validate_bind("192.168.1.25", allow_private_lan=True) == ("192.168.1.25", "private_lan")
    for bad in ("0.0.0.0", "::", "", "8.8.8.8", "169.254.10.1", "example.com"):
        with pytest.raises(ValueError):
            wt.validate_bind(bad, allow_private_lan=True)


def test_validate_bind_tailscale_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wt.bins, "find", lambda name: "/usr/bin/tailscale" if name == "tailscale" else None)

    class _Res:
        def __init__(self, rc: int, out: str) -> None:
            self.returncode = rc
            self.stdout = out

    # IPv4 Tailscale address
    monkeypatch.setattr(wt.subprocess, "run", lambda argv, **_kw: _Res(0, "100.77.88.99\n") if "-4" in argv else _Res(1, ""))
    assert wt.validate_bind("tailscale") == ("100.77.88.99", "tailscale")

    # IPv6 fallback when IPv4 fails
    monkeypatch.setattr(wt.subprocess, "run", lambda argv, **_kw: _Res(1, "") if "-4" in argv else _Res(0, "fd7a:115c:a1e0::5\n"))
    assert wt.validate_bind("tailscale") == ("fd7a:115c:a1e0::5", "tailscale")

    # Non-tailscale IP refused
    monkeypatch.setattr(wt.subprocess, "run", lambda _argv, **_kw: _Res(0, "8.8.8.8\n"))
    with pytest.raises(ValueError, match="no active Tailscale IP"):
        wt.validate_bind("tailscale")

    # Missing CLI refused
    monkeypatch.setattr(wt.bins, "find", lambda _name: None)
    monkeypatch.setattr(wt.shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="tailscale CLI not found"):
        wt.validate_bind("tailscale")


def test_allowed_peer_and_host_guards() -> None:
    assert wt.is_allowed_peer("127.0.0.1")
    assert wt.is_allowed_peer("100.77.1.2")
    assert not wt.is_allowed_peer("192.168.1.5", allow_private_lan=False)
    assert wt.is_allowed_peer("192.168.1.5", allow_private_lan=True)
    assert not wt.is_allowed_peer("8.8.8.8", allow_private_lan=True)

    assert wt.is_allowed_host("127.0.0.1:8788", bind_addr="127.0.0.1")
    assert wt.is_allowed_host("localhost:8788", bind_addr="127.0.0.1")
    assert wt.is_allowed_host("[::1]:8788", bind_addr="::1")
    assert wt.is_allowed_host("devbox.tailnet-abc.ts.net", bind_addr="127.0.0.1")
    assert wt.is_allowed_host("100.64.10.20:8788", bind_addr="100.64.10.20")
    assert wt.is_allowed_host("custom.internal:8788", bind_addr="127.0.0.1", allowed_hosts=("custom.internal",))
    assert not wt.is_allowed_host("", bind_addr="127.0.0.1")
    assert not wt.is_allowed_host("evil.example:8788", bind_addr="127.0.0.1")
    assert not wt.is_allowed_host("evil.ts.net.attacker.com", bind_addr="127.0.0.1")


# ---- Token, cookie, rate limiter, and config enforcement


def test_token_lifecycle_and_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.delenv(wt.TOKEN_ENV, raising=False)
    assert wt.load_token() == (None, "missing")

    path, created = wt.init_token()
    assert created is True
    assert path == tmp_path / "web-terminal.token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    tok1, src1 = wt.load_token()
    assert src1 == "file" and tok1 is not None and len(tok1) >= wt.MIN_TOKEN_LEN

    _, created_again = wt.init_token(rotate=False)
    assert created_again is False
    assert wt.load_token()[0] == tok1

    _, rotated = wt.init_token(rotate=True)
    assert rotated is True
    tok2, _ = wt.load_token()
    assert tok2 is not None and tok2 != tok1

    # World/group readable permissions are rejected fail-closed
    os.chmod(path, 0o644)
    assert wt.load_token() == (None, "insecure_perms")
    os.chmod(path, 0o600)

    # Short token rejected
    path.write_text("short\n", encoding="utf-8")
    assert wt.load_token() == (None, "token_too_short")

    # Symlink rejected
    real = tmp_path / "real.tok"
    real.write_text(VALID_TOKEN + "\n", encoding="utf-8")
    os.chmod(real, 0o600)
    path.unlink()
    path.symlink_to(real)
    assert wt.load_token() == (None, "token_symlink")
    with pytest.raises(ValueError, match="symlink"):
        wt.init_token()

    # Invalid UTF-8 and oversized (>4096 bytes) rejected cleanly as unreadable
    path.unlink()
    path.write_bytes(b"\xff\xfe\xfa\xfb" * 10)
    os.chmod(path, 0o600)
    assert wt.load_token() == (None, "unreadable")
    path.write_bytes(b"a" * 4097)
    os.chmod(path, 0o600)
    assert wt.load_token() == (None, "unreadable")
    path.unlink()

    # Non-regular file (directory and FIFO) rejected non-blockingly by load_token & init_token
    path.mkdir()
    assert wt.load_token() == (None, "not_file")
    with pytest.raises(ValueError, match="non-regular"):
        wt.init_token(rotate=False)
    path.rmdir()

    os.mkfifo(path)
    try:
        assert wt.load_token() == (None, "not_file")
    finally:
        path.unlink()

    # Env override works and validates length
    monkeypatch.setenv(wt.TOKEN_ENV, "short")
    assert wt.load_token() == (None, "token_too_short")
    monkeypatch.setenv(wt.TOKEN_ENV, VALID_TOKEN)
    assert wt.load_token() == (VALID_TOKEN.encode("utf-8"), "env")


def test_cookie_and_auth_verification() -> None:
    tok = VALID_TOKEN.encode("utf-8")
    now = 1_700_000_000.0
    cookie = wt.mint_cookie(tok, ttl=300, now=now)
    assert wt.verify_cookie(cookie, tok, now=now + 10)
    assert not wt.verify_cookie(cookie, tok, now=now + 301)
    assert not wt.verify_cookie(cookie + "x", tok, now=now + 10)
    assert not wt.verify_cookie(cookie, b"other-token-long-enough-1234567890", now=now + 10)
    assert not wt.verify_cookie("bad.cookie", tok, now=now + 10)

    assert wt.verify_auth({"Authorization": f"Bearer {VALID_TOKEN}"}, tok, require_auth=True)
    assert not wt.verify_auth({"Authorization": "Bearer wrong"}, tok, require_auth=True)
    assert wt.verify_auth({"Cookie": f"{wt.COOKIE_NAME}={cookie}"}, tok, require_auth=True, now=now + 10)
    # Non-RFC2109 sibling cookies and multi-Cookie headers still authenticate cleanly
    assert wt.verify_auth({"Cookie": f"bad[key]=1; bad@x=2; {wt.COOKIE_NAME}={cookie}"}, tok, require_auth=True, now=now + 10)

    class _MultiHdrs:
        def get(self, _k: str, d: str = "") -> str:
            return d

        def get_all(self, k: str) -> list[str]:
            return ["other=1", f"{wt.COOKIE_NAME}={cookie}"] if k == "Cookie" else []

    assert wt.verify_auth(_MultiHdrs(), tok, require_auth=True, now=now + 10)
    assert not wt.verify_auth({}, tok, require_auth=True)
    assert wt.verify_auth({}, None, require_auth=False)


def test_resolve_server_settings_enforces_non_loopback_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.delenv(wt.TOKEN_ENV, raising=False)
    # Non-loopback refuses to start without a token even if require_auth=False
    with pytest.raises(ValueError, match="auth token required"):
        wt.resolve_server_settings({"bind": "100.64.1.2", "require_auth": False})
    # Loopback may explicitly disable auth (e.g. behind tailscale serve)
    opts = wt.resolve_server_settings({"bind": "127.0.0.1", "require_auth": False})
    assert opts["zone"] == "loopback" and opts["require_auth"] is False
    # Invalid port refused
    with pytest.raises(ValueError, match="port"):
        wt.resolve_server_settings({"bind": "127.0.0.1", "port": 80, "require_auth": False})


def test_rate_limiter() -> None:
    rl = wt.LoginRateLimiter(max_fails=3, window=60.0)
    t = 100.0
    assert not rl.blocked("100.64.0.2", now=t)
    rl.record_failure("100.64.0.2", now=t)
    rl.record_failure("100.64.0.2", now=t + 1)
    assert not rl.blocked("100.64.0.2", now=t + 2)
    rl.record_failure("100.64.0.2", now=t + 2)
    assert rl.blocked("100.64.0.2", now=t + 3)
    assert not rl.blocked("100.64.0.2", now=t + 63)
    rl.record_failure("100.64.0.2", now=t + 63)
    rl.clear("100.64.0.2")
    assert not rl.blocked("100.64.0.2", now=t + 64)


def test_session_and_socket_validation_and_format() -> None:
    assert wt.valid_session("mc-abc123") == "mc-abc123"
    assert wt.valid_session("work_1.2") == "work_1.2"
    for bad in ("", "gl-warm-123-abcd", "../etc", "-flag", "has space", "a/b", "a;ls"):
        assert wt.valid_session(bad) is None
    assert wt.valid_socket("greenlight") == "greenlight"
    for bad in ("", "-bad", "a..b", "a/b"):
        with pytest.raises(ValueError):
            wt.valid_socket(bad)
    assert wt.format_capture_ansi("\x1b[32mhi\x1b[0m\nline2\n\n\n") == "\x1b[32mhi\x1b[0m\r\nline2\x1b[0m"
    assert wt.format_capture_ansi("\n\n  \n") == ""
    with pytest.raises(ValueError, match="non-read-only"):
        wt._run_tmux_ro("greenlight", ["send-keys", "echo pwned"])


def test_match_workspace() -> None:
    trees = [
        {"path": "/repos/app", "resume": {"session": "mc-r1"}},
        {"path": "/repos/app/sub", "agentSessions": ["mc-a2"]},
    ]
    assert wt.match_workspace("/tmp", "mc-r1", trees) == "/repos/app"
    assert wt.match_workspace("/tmp", "mc-a2", trees) == "/repos/app/sub"
    assert wt.match_workspace("/repos/app/sub/src", "mc-other", trees) == "/repos/app/sub"
    assert wt.match_workspace("/repos/app/pkg", "mc-other", trees) == "/repos/app"
    assert wt.match_workspace("/var/empty", "mc-other", trees) == ""


def test_cli_opt_in_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.delenv(wt.TOKEN_ENV, raising=False)
    # Disabled by default: serve refuses with exit 2
    assert wt.main(["serve"]) == 2
    assert "web_terminal is off" in capsys.readouterr().err

    # check reports not ready
    assert wt.main(["check", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["enabled"] is False and out["ready"] is False and out["token_configured"] is False

    # init-token + enable in config -> check reports ready (both JSON and human output)
    assert wt.main(["init-token"]) == 0
    _ = capsys.readouterr()
    (tmp_path / "config.json").write_text(json.dumps({"web_terminal": {"enabled": True}}), encoding="utf-8")
    assert wt.main(["check", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["enabled"] is True and out2["ready"] is True and out2["token_configured"] is True
    assert VALID_TOKEN not in json.dumps(out2)
    assert wt.main(["check"]) == 0
    assert "web_terminal: ready" in capsys.readouterr().out

    # check_status preserves resolved bind/zone for named binds ("localhost", "tailscale") on post-bind errors
    st_loc = wt.check_status({"enabled": True, "bind": "localhost", "require_auth": False, "port": 80})
    assert st_loc["bind_ok"] is True and st_loc["bind"] == "127.0.0.1" and st_loc["zone"] == "loopback" and st_loc["require_auth"] is False

    monkeypatch.setattr(wt, "resolve_tailscale_ip", lambda: "100.77.88.99")
    (tmp_path / "web-terminal.token").unlink()
    st_ts = wt.check_status({"enabled": True, "bind": "tailscale"})
    assert st_ts["bind_ok"] is True and st_ts["bind"] == "100.77.88.99" and st_ts["zone"] == "tailscale" and st_ts["require_auth"] is True
    assert st_ts["ready"] is False and "auth token required" in st_ts["config_error"]

    # check_status rejects port 80 and non-integer port (matching resolve_server_settings)
    st_low = wt.check_status({"enabled": True, "port": 80})
    assert st_low["ready"] is False and "port" in st_low["config_error"]
    st_bad = wt.check_status({"enabled": True, "port": "not-a-port"})
    assert st_bad["ready"] is False and "integer" in st_bad["config_error"]
    st_bool = wt.check_status({"enabled": True, "port": True})
    assert st_bool["ready"] is False and "integer" in st_bool["config_error"]


# ---- Live HTTP + SSE + tmux integration test


def _req(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = dict(headers or {})
        if body is not None and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


@pytest.mark.skipif(not _tmux_available(), reason="tmux is required for live integration test")
def test_live_http_auth_capture_and_sse_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    sock = f"gl-wt-test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    ws_dir = tmp_path / "ws-alpha"
    ws_dir.mkdir()
    try:
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "mc-alpha", "-c", str(ws_dir), "-x", "110", "-y", "32",
             "sh -c \"printf '\\033[32mALPHA_READY\\033[0m\\n'; cat\""],
            check=True,
        )
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "mc-beta", "-x", "100", "-y", "30",
             "printf 'BETA_READY\\n'; sleep 30"],
            check=True,
        )
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "gl-warm-999-deadbeef", "sleep 30"],
            check=True,
        )
        time.sleep(0.35)

        srv = wt.WebTerminalServer(
            "127.0.0.1",
            0,
            socket_name=sock,
            token=VALID_TOKEN.encode("utf-8"),
            require_auth=True,
            poll_ms=150,
            include_trees=False,
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Health check & security headers
            code, hdrs, body = _req(port, "GET", "/healthz")
            assert code == 200
            assert json.loads(body) == {"ok": True, "readOnly": True}
            assert hdrs["x-content-type-options"] == "nosniff"
            assert hdrs["x-frame-options"] == "DENY"
            assert hdrs["referrer-policy"] == "same-origin"
            assert hdrs["cache-control"] == "no-store"

            # 2. DNS rebinding Host guard (also closes connection)
            code, hdrs, body = _req(port, "GET", "/healthz", headers={"Host": "evil.example:8788"})
            assert code == 403 and json.loads(body)["error"] == "forbidden_host" and hdrs.get("connection") == "close"

            # 3. Unauthenticated gating
            code, hdrs, _ = _req(port, "GET", "/")
            assert code == 303 and hdrs["location"] == "/login"
            code, _, body = _req(port, "GET", "/login")
            assert code == 200 and b"Access token" in body
            assert _req(port, "GET", "/api/state")[0] == 401
            assert _req(port, "GET", "/ghostty-web.js")[0] == 401
            assert _req(port, "GET", "/api/capture/mc-alpha")[0] == 401

            # 4. Strictly read-only HTTP methods + HEAD error has empty body
            for meth, p in (("PUT", "/api/state"), ("DELETE", "/api/capture/mc-alpha"), ("PATCH", "/"), ("POST", "/api/in")):
                code, hdrs, body = _req(port, meth, p, body=b"{}")
                assert code == 405 and json.loads(body)["error"] == "read_only"
                assert hdrs.get("allow") == "GET, HEAD" and hdrs.get("connection") == "close"
            code, _, body = _req(port, "HEAD", "/api/state")
            assert code == 401 and body == b""
            code, _, body = _req(port, "HEAD", "/api/stream/mc-alpha")
            assert code == 401 and body == b""

            # 5. Login failure + cookie login
            form_bad = urllib.parse.urlencode({"token": "wrong-token"}).encode("utf-8")
            code, _, _ = _req(port, "POST", "/auth/login", headers={"Content-Type": "application/x-www-form-urlencoded"}, body=form_bad)
            assert code == 401

            form_ok = urllib.parse.urlencode({"token": VALID_TOKEN}).encode("utf-8")
            code, hdrs, _ = _req(port, "POST", "/auth/login", headers={"Content-Type": "application/x-www-form-urlencoded"}, body=form_ok)
            assert code == 303 and hdrs["location"] == "/"
            set_cookie = hdrs["set-cookie"]
            assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
            cookie_pair = set_cookie.split(";", 1)[0]

            # 6. Authenticated HTML, JS, state, capture, history
            code, hdrs, body = _req(port, "GET", "/", headers={"Cookie": cookie_pair})
            assert code == 200 and b"ghostty-web.js" in body
            assert "frame-ancestors 'none'" in hdrs["content-security-policy"]
            assert _req(port, "GET", "/ghostty-web.js", headers={"Cookie": cookie_pair})[0] == 200

            code, hdrs, body = _req(port, "HEAD", "/api/stream/mc-alpha", headers={"Cookie": cookie_pair})
            assert code == 405 and hdrs.get("allow") == "GET" and body == b""

            code, _, body = _req(port, "GET", "/api/state?refresh=1", headers={"Cookie": cookie_pair})
            assert code == 200
            state = json.loads(body)
            assert state["readOnly"] is True and state["authRequired"] is True
            sess_names = [s["session"] for s in state["sessions"]]
            assert "mc-alpha" in sess_names and "mc-beta" in sess_names
            assert "gl-warm-999-deadbeef" not in sess_names

            code, _, body = _req(port, "GET", "/api/capture/mc-alpha", headers={"Cookie": cookie_pair})
            assert code == 200
            cap = json.loads(body)
            assert "ALPHA_READY" in cap["ansi"] and cap["cols"] == 110 and cap["rows"] == 32
            assert _req(port, "GET", "/api/capture/gl-warm-999-deadbeef", headers={"Cookie": cookie_pair})[0] == 400
            assert _req(port, "GET", "/api/capture/mc-missing", headers={"Cookie": cookie_pair})[0] == 404

            code, _, body = _req(port, "GET", "/api/history/mc-alpha", headers={"Cookie": cookie_pair})
            assert code == 200 and "ALPHA_READY" in json.loads(body)["text"]

            # 7. Live SSE stream: initial frame, live update, and exited event
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/stream/mc-alpha", headers={"Cookie": cookie_pair})
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.getheader("Content-Type", "").startswith("text/event-stream")

            def read_event() -> tuple[str, dict[str, object]]:
                ev_name = ""
                data_lines: list[str] = []
                while True:
                    raw = resp.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if ev_name or data_lines:
                            return ev_name, json.loads("\n".join(data_lines))
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        ev_name = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.split(":", 1)[1].strip())
                return ev_name, {}

            ev1, d1 = read_event()
            assert ev1 == "frame" and "ALPHA_READY" in str(d1.get("ansi"))

            # Deterministically trigger live output after ev1 arrives
            subprocess.run(["tmux", "-L", sock, "send-keys", "-t", "=mc-alpha:", "ALPHA_LIVE_UPDATE", "Enter"], check=True)
            ev2, d2 = read_event()
            while ev2 == "frame" and "ALPHA_LIVE_UPDATE" not in str(d2.get("ansi")):
                ev2, d2 = read_event()
            assert ev2 == "frame" and "ALPHA_LIVE_UPDATE" in str(d2.get("ansi"))

            # Verify viewing NEVER resized the tmux pane
            size_out = subprocess.run(
                ["tmux", "-L", sock, "display-message", "-p", "-t", "=mc-alpha:", "#{pane_width}x#{pane_height}"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            assert size_out == "110x32"

            # Kill session -> stream emits `exited`
            subprocess.run(["tmux", "-L", sock, "kill-session", "-t", "=mc-alpha"], check=True)
            ev_end, d_end = read_event()
            while ev_end == "frame":
                ev_end, d_end = read_event()
            assert ev_end == "exited" and d_end.get("session") == "mc-alpha"
            conn.close()

            # 8. Logout clears cookie
            code, hdrs, _ = _req(port, "POST", "/auth/logout", headers={"Cookie": cookie_pair, "Accept": "application/json"}, body=b"")
            assert code == 200 and "Max-Age=0" in hdrs["set-cookie"]
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, check=False)


def test_bearer_auth_and_rate_limit_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    srv = wt.WebTerminalServer(
        "127.0.0.1",
        0,
        socket_name=f"gl-wt-rl-{os.getpid()}",
        token=VALID_TOKEN.encode("utf-8"),
        require_auth=True,
        include_trees=False,
    )
    srv.rate_limiter = wt.LoginRateLimiter(max_fails=2, window=60.0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Bearer token works on API
        code, _, body = _req(port, "GET", "/api/state", headers={"Authorization": f"Bearer {VALID_TOKEN}"})
        assert code == 200 and json.loads(body)["readOnly"] is True

        # JSON login rate limits after 2 failures
        bad = json.dumps({"token": "bad"}).encode("utf-8")
        assert _req(port, "POST", "/auth/login", headers={"Content-Type": "application/json"}, body=bad)[0] == 401
        assert _req(port, "POST", "/auth/login", headers={"Content-Type": "application/json"}, body=bad)[0] == 401
        code, hdrs, body = _req(port, "POST", "/auth/login", headers={"Content-Type": "application/json"}, body=bad)
        assert code == 429 and "retry-after" in hdrs and json.loads(body)["error"] == "rate_limited"
        assert hdrs.get("connection") == "close"
    finally:
        srv.shutdown()
        srv.server_close()


def test_same_origin_post_secure_cookie_body_limits_and_stream_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    srv = wt.WebTerminalServer(
        "127.0.0.1",
        0,
        socket_name=f"gl-wt-sec-{os.getpid()}",
        token=VALID_TOKEN.encode(),
        require_auth=True,
        include_trees=False,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ok_body = json.dumps({"token": VALID_TOKEN}).encode()
        # Cross-origin Origin rejected with 403 + Connection: close
        code, hdrs, body = _req(
            port, "POST", "/auth/login",
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            body=ok_body,
        )
        assert code == 403 and json.loads(body)["error"] == "cross_origin" and hdrs.get("connection") == "close"

        # Cross-site Sec-Fetch-Site rejected
        code, _, body = _req(
            port, "POST", "/auth/login",
            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
            body=ok_body,
        )
        assert code == 403 and json.loads(body)["error"] == "cross_origin"

        # Malformed Origin ports return 403 (never 500)
        for bad_origin in ("http://127.0.0.1:99999", "http://127.0.0.1:abc", "http://[::1"):
            code, _, body = _req(
                port, "POST", "/auth/login",
                headers={"Content-Type": "application/json", "Origin": bad_origin},
                body=ok_body,
            )
            assert code == 403 and json.loads(body)["error"] == "cross_origin", bad_origin

        # Default-port normalization + X-Forwarded-Proto: https sets Secure cookie
        code, hdrs, _ = _req(
            port, "POST", "/auth/login",
            headers={
                "Content-Type": "application/json",
                "Host": "127.0.0.1:443",
                "Origin": "https://127.0.0.1",
                "X-Forwarded-Proto": "https",
            },
            body=ok_body,
        )
        assert code == 200 and "; Secure" in hdrs["set-cookie"]

        # Body limits: missing Content-Length -> 411, oversized -> 413
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/auth/login")
        conn.putheader("Content-Type", "application/json")
        conn.endheaders()
        r411 = conn.getresponse()
        r411.read()
        assert r411.status == 411 and r411.getheader("Connection") == "close"
        conn.close()

        big = b"x" * (wt.MAX_LOGIN_BODY + 16)
        code, hdrs, _ = _req(port, "POST", "/auth/login", headers={"Content-Type": "application/json"}, body=big)
        assert code == 413 and hdrs.get("connection") == "close"

        # MAX_STREAMS cap -> 503 too_many_streams
        srv._stream_sem = threading.BoundedSemaphore(1)
        assert srv._stream_sem.acquire(blocking=False)
        try:
            code, _, body = _req(port, "GET", "/api/stream/mc-any", headers={"Authorization": f"Bearer {VALID_TOKEN}"})
            assert code == 503 and json.loads(body)["error"] == "too_many_streams"
        finally:
            srv._stream_sem.release()
    finally:
        srv.shutdown()
        srv.server_close()


def test_build_state_payload_non_destructive_and_tab_title(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    monkeypatch.setenv("GREENLIGHT_USAGE", "off")
    # Queue a real pane event in gl_home (rebound into greenlight.STATE); build_state_payload must NOT drain it!
    events_file = gl_home / "pane-events.jsonl"
    events_file.write_text('{"op":"split","target":"mc-1","session":"mc-2"}\n', encoding="utf-8")
    payload = wt.build_state_payload(f"gl-wt-nd-{os.getpid()}", include_trees=True)
    assert "listedAt" in payload["workspaces"]
    assert events_file.is_file() and "mc-2" in events_file.read_text(encoding="utf-8")
    assert "pane_events" not in payload["workspaces"]

    # When dash.trees_payload raises, fallback sets listOk=False (never wipes client tabs)
    import dash

    def _boom(**_kw: object) -> dict[str, object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(dash, "trees_payload", _boom)
    fb = wt.build_state_payload(f"gl-wt-nd-{os.getpid()}", include_trees=True)
    assert fb["workspaces"]["listOk"] is False

    # Tab characters inside #{pane_title} must not drop the session or corrupt metadata
    line = "\t".join(["mc-tab1", "%1", "/tmp/ws", "claude", "1700000000", "1699999900", "120", "40", "title\twith\ttabs"])
    monkeypatch.setattr(wt, "_run_tmux_ro", lambda _s, _a, timeout=5.0: (0, line + "\n", ""))
    live = wt.list_live_sessions("greenlight")
    assert len(live) == 1 and live[0]["session"] == "mc-tab1" and live[0]["title"] == "title\twith\ttabs"


def test_serve_says_what_is_wrong(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    cfg = tmp_path / "config.json"
    cfg.write_text('{"web_terminal": {"enabled": true,}}')
    for cmd in ("serve", "check"):
        assert wt.main([cmd]) == 2
        err = capsys.readouterr().err
        assert f"can't read {cfg}" in err and "is off" not in err
    wt.init_token()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        cfg.write_text(json.dumps({"web_terminal": {"enabled": True, "port": port}}))
        assert wt.main(["serve"]) == 2
    assert f"can't listen on 127.0.0.1 port {port}" in capsys.readouterr().err


def test_silent_tmux_is_not_a_closed_session_and_odd_token_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    frame = {"session": "mc-1", "ansi": "", "hash": "h1"}
    snaps = iter([frame, None, {**frame, "hash": "h2"}, None])
    answers = iter(["TimeoutExpired", "can't find session"])
    monkeypatch.setattr(wt, "capture_session", lambda *_a: next(snaps))
    monkeypatch.setattr(wt, "_run_tmux_ro", lambda *_a: (127, "", next(answers)))
    srv = wt.WebTerminalServer("127.0.0.1", 0, socket_name="gl-wt-none", token=VALID_TOKEN.encode(), include_trees=False, poll_ms=50)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, _, _ = _req(port, "POST", "/auth/login", headers={"Content-Type": "application/json"}, body=b'{"token": "\\ud800"}')
        assert code == 401
        _, _, body = _req(port, "GET", "/api/stream/mc-1", headers={"Authorization": f"Bearer {VALID_TOKEN}"})
        text = body.decode() if isinstance(body, bytes) else body
        assert [ln[7:] for ln in text.splitlines() if ln.startswith("event: ")] == ["frame", "frame", "exited"]
    finally:
        srv.shutdown()
        srv.server_close()
