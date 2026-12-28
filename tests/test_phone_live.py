"""Live Chat's tunnel (phone_live.py, GET /v1/live): a real phone server and a stand-in voice provider, both on 127.0.0.1."""
from __future__ import annotations

import json
import socket
import ssl
import subprocess
import threading
import time

import pytest
from test_phone_api import call, device, home, paired, srv  # noqa: F401 - fixtures

import phone_api
import phone_live

KEY, NONCE = "provider-key-1234", "dGhlIHNhbXBsZSBub25jZQ=="


class Voice:
    """Takes one connection at a time, keeps the request it got, answers 101 and echoes in capitals."""
    def __init__(self):
        self.heard, self.answer, self.open = [], b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: x\r\n\r\nhello", []
        self.sock = socket.create_server(("127.0.0.1", 0))
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                c = self.sock.accept()[0]
            except OSError:
                return
            self.open.append(c)
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def serve(self, c):
        head = b""
        while not head.endswith(b"\r\n\r\n") and (d := c.recv(1)):
            head += d
        self.heard.append(head.decode())
        c.sendall(self.answer)
        try:
            while d := c.recv(65536):
                c.sendall(d.upper())
        except OSError:
            pass
        c.close()


@pytest.fixture
def voice(home, monkeypatch):  # noqa: F811
    v = Voice()
    monkeypatch.setattr(phone_live, "connect", lambda p: socket.create_connection(v.sock.getsockname(), 5))
    setup(home)
    yield v
    v.sock.close()


def setup(home, provider="openai", key=KEY, mode=0o600):  # noqa: F811
    f = home / "live.key"
    f.write_text(key + "\n")
    f.chmod(mode)
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "live": {"provider": provider, "key": str(f)}}}))


def ring(srv, token, more="", nonce=NONCE):  # noqa: F811
    s = socket.create_connection(srv.server_address, 5)
    s.sendall(f"GET /v1/live HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
              f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n{more}\r\n".encode())
    return s


def hear(s, end, secs=5):
    s.settimeout(secs)
    got = b""
    while not got.endswith(end):
        d = s.recv(65536)
        assert d, f"closed after {got!r}"
        got += d
    return got


def over(s, secs=5):
    s.settimeout(secs)
    try:
        return s.recv(65536) == b""
    except ConnectionResetError:
        return True


def test_the_host_adds_the_key_and_passes_on_nothing_else(srv, voice):  # noqa: F811
    token = paired(srv)
    s = ring(srv, token, "Cookie: mine\r\nX-Own: 1\r\n")
    assert hear(s, b"hello") == voice.answer, "the provider's answer comes as it is"
    s.sendall(b"abc")
    assert hear(s, b"ABC") == b"ABC"
    lines = voice.heard[0].split("\r\n")
    assert lines[0] == "GET /v1/live/sessions HTTP/1.1" and "Host: api.openai.com" in lines
    assert f"Authorization: Bearer {KEY}" in lines and f"Sec-WebSocket-Key: {NONCE}" in lines
    assert token not in voice.heard[0] and "mine" not in voice.heard[0] and "X-Own" not in voice.heard[0]
    s.close()


def test_a_lot_at_once_arrives_whole(srv, voice):  # noqa: F811
    s = ring(srv, paired(srv))
    hear(s, b"hello")
    n = 3 << 20
    threading.Thread(target=s.sendall, args=(b"a" * n,), daemon=True).start()
    got = 0
    while got < n:
        got += len(s.recv(1 << 20))
    assert got == n
    s.close()


def test_a_providers_refusal_reaches_the_phone(srv, voice):  # noqa: F811
    voice.answer = b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\nno"
    assert hear(ring(srv, paired(srv)), b"no") == voice.answer


def test_a_revoked_phones_call_ends(srv, voice, monkeypatch):  # noqa: F811
    monkeypatch.setattr(phone_live, "CHECK_SECS", 0.1)
    token = paired(srv)
    s = ring(srv, token)
    hear(s, b"hello")
    assert phone_api.revoke(device()["id"])
    assert over(s)
    refused = ring(srv, token)
    assert b" 401 " in refused.recv(100) and len(voice.heard) == 1


def test_a_second_call_ends_the_first(srv, voice):  # noqa: F811
    token = paired(srv)
    a = ring(srv, token)
    hear(a, b"hello")
    b = ring(srv, token)
    hear(b, b"hello")
    assert over(a)
    b.sendall(b"still here")
    assert hear(b, b"HERE") == b"STILL HERE"
    other = ring(srv, paired(srv, "Another"))
    hear(other, b"hello")
    b.sendall(b"yes")
    assert hear(b, b"YES") == b"YES", "another phone's call leaves this one alone"


def test_a_slow_first_try_leaves_the_call_made_after_it(srv, voice, monkeypatch):  # noqa: F811
    """You hang up while the provider is slow to connect and call again: the first try, once through, ends only itself."""
    real, slow, tries, done = phone_live.connect, threading.Event(), [], threading.Event()

    def connect(p):
        tries.append(p)
        if len(tries) == 1:
            slow.wait(10)
            done.set()
        return real(p)
    monkeypatch.setattr(phone_live, "connect", connect)
    token = paired(srv)
    a = ring(srv, token)
    until = time.monotonic() + 5
    while not tries and time.monotonic() < until:
        time.sleep(0.01)
    b = ring(srv, token)
    hear(b, b"hello")
    assert over(a), "the newer call ended it"
    slow.set()
    assert done.wait(5)
    while len(voice.open) < 2 or voice.open[1].fileno() != -1:
        assert time.monotonic() < until + 5, "the late one never ended"
        time.sleep(0.02)
    b.sendall(b"still here")
    assert hear(b, b"HERE") == b"STILL HERE"
    b.close()


def test_a_phone_revoked_while_it_connects_gets_no_call(srv, voice, monkeypatch):  # noqa: F811
    real, token, off = phone_live.connect, paired(srv), []

    def connect(p):
        off.append(phone_api.revoke(device()["id"]))
        return real(p)
    monkeypatch.setattr(phone_live, "connect", connect)
    assert over(ring(srv, token), 3) and off == [True], "not one byte of the provider's answer"


def test_a_burst_over_tls_arrives_whole(srv, home, voice, monkeypatch, tmp_path):  # noqa: F811
    """The provider's end is TLS, whose records come in pieces that aren't ready to read, and hold bytes select doesn't see."""
    cert, key = tmp_path / "cert", tmp_path / "key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=localhost"],
                   check=True, capture_output=True)
    theirs, ours = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), ssl.create_default_context(cafile=str(cert))
    theirs.load_cert_chain(cert, key)
    ours.check_hostname = False
    serve = voice.serve

    def later(c):
        c = theirs.wrap_socket(c, server_side=True)
        time.sleep(0.3)  # its session tickets come alone: something to read, and none of it the provider's words
        serve(c)
    monkeypatch.setattr(voice, "serve", later)
    monkeypatch.setattr(phone_live, "CHUNK", 1000)  # less than a record, so the rest of one is held
    monkeypatch.setattr(phone_live, "connect", lambda _p: ours.wrap_socket(socket.create_connection(voice.sock.getsockname(), 5)))
    n = (3 << 20) + 10_000  # the last record is longer than a chunk too
    voice.answer += b"z" * n
    s = ring(srv, paired(srv))
    s.settimeout(5)
    got = 0
    while got < len(voice.answer):
        d = s.recv(1 << 20)
        assert d, f"closed after {got}"
        got += len(d)
    s.sendall(b"abc")
    assert hear(s, b"ABC") == b"ABC"
    s.close()


def test_either_side_hanging_up_ends_both(srv, voice):  # noqa: F811
    token = paired(srv)
    s = ring(srv, token)
    hear(s, b"hello")
    voice.open[0].shutdown(socket.SHUT_RDWR)
    assert over(s)
    s = ring(srv, token)
    hear(s, b"hello")
    s.close()
    until = time.monotonic() + 5
    while voice.open[1].fileno() != -1 and time.monotonic() < until:
        time.sleep(0.02)
    assert voice.open[1].fileno() == -1, "the provider's end closes too"


def test_a_forgotten_call_ends(srv, voice, monkeypatch):  # noqa: F811
    monkeypatch.setattr(phone_live, "IDLE_SECS", 0.2)
    s = ring(srv, paired(srv))
    hear(s, b"hello")
    assert over(s)


def test_gemini_is_asked_its_own_way_and_early_words_arrive(srv, home, voice):  # noqa: F811
    setup(home, "gemini")
    s = socket.create_connection(srv.server_address, 5)
    s.sendall(f"GET /v1/live HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {paired(srv)}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
              f"Sec-WebSocket-Key: {NONCE}\r\nSec-WebSocket-Version: 13\r\n\r\nearly".encode())  # sent before the answer came
    assert hear(s, b"EARLY") == voice.answer + b"EARLY"
    lines, p = voice.heard[0].split("\r\n"), phone_live.PROVIDERS["gemini"]
    assert lines[0] == f"GET {p.path} HTTP/1.1" and f"Host: {p.host}" in lines and f"x-goog-api-key: {KEY}" in lines
    assert "Bearer" not in voice.heard[0]
    s.close()


def test_a_call_ends_with_the_server(srv, voice):  # noqa: F811
    s = ring(srv, paired(srv))
    hear(s, b"hello")
    srv.stopped.set()
    assert over(s)


def test_only_a_paired_app_with_a_real_handshake(srv, voice):  # noqa: F811
    token = paired(srv)
    assert b" 401 " in ring(srv, "nope").recv(100)
    assert b" 400 " in ring(srv, token, nonce="x\r").recv(100)
    assert b" 403 " in ring(srv, token, "Origin: https://example.com\r\n").recv(100)
    assert call(srv, "GET", "/v1/live", token=token).code == 400
    assert voice.heard == []


def test_a_host_that_cant_reach_the_provider_says_so(srv, voice, monkeypatch):  # noqa: F811
    def down(_p):
        raise OSError("no route")
    monkeypatch.setattr(phone_live, "connect", down)
    r = hear(ring(srv, paired(srv)), b"}")  # its head and body can come apart
    assert b" 502 " in r and b"couldn't reach OpenAI" in r and b"no route" not in r


def test_what_a_host_offers(srv, home):  # noqa: F811
    token = paired(srv)
    offered = lambda: call(srv, "GET", "/v1/host", token=token).doc["live"]  # noqa: E731
    assert offered() is None and b" 404 " in ring(srv, token).recv(100)
    setup(home, "gemini")
    assert offered() == "gemini" and phone_api.check()["live"] == "on, with Gemini"
    setup(home, mode=0o644)
    assert offered() is None and "chmod 600" in phone_api.check()["live"]
    for wrong in ({"provider": "other"}, {"provider": ["openai"]}, {"provider": {}}, {"key": "two words"}):
        setup(home, **wrong)
        assert offered() is None and phone_api.check()["live"].startswith("off: ")
        assert "two words" not in phone_api.check()["live"]
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "live": {"provider": "openai", "key": "~nosuchuser/k"}}}))
    assert offered() is None and phone_api.check()["live"].startswith("off: ")


def test_the_real_connection_checks_who_answers(monkeypatch):
    """TLS with the certificate and name checked, HTTP/1.1 only."""
    seen = {}

    def wrap(ctx, sock, server_hostname=None, **_k):
        seen.update(name=server_hostname, verify=ctx.verify_mode, hostname=ctx.check_hostname)
        return sock
    monkeypatch.setattr(ssl.SSLContext, "set_alpn_protocols", lambda _ctx, p: seen.update(alpn=p))
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    monkeypatch.setattr(phone_live.socket, "create_connection", lambda at, _t: seen.update(at=at))
    phone_live.connect(phone_live.PROVIDERS["gemini"])
    assert seen == {"alpn": ["http/1.1"], "at": ("generativelanguage.googleapis.com", 443), "name": "generativelanguage.googleapis.com",
                    "verify": ssl.CERT_REQUIRED, "hostname": True}
