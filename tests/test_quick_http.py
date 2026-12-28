"""Greenlight's servers start without a reverse DNS lookup: it took 35 s on GitHub's Macs, and PR CI runs on Linux, where it's instant.
And the guards on the iPhone API: which Host headers it answers, and how many wrong tries it allows."""
import socket

import pytest

import phone_api
from _gl.quick_http import LoginRateLimiter, is_allowed_host


@pytest.mark.parametrize("start", [
    lambda: phone_api.Server(0),
], ids=["phone"])
def test_starting_looks_no_name_up(gl_home, monkeypatch, start):
    def lookup(*_a):
        raise AssertionError("looked its own name up")
    monkeypatch.setattr(socket, "getfqdn", lookup)
    with start() as srv:
        assert srv.server_name == str(srv.server_address[0])
        assert srv.server_port == srv.server_address[1] > 0


@pytest.mark.parametrize("host", ["127.0.0.1:8788", "localhost:8788", "LOCALHOST", "[::1]:8788", "[::ffff:127.0.0.1]:1", "My-Mac.local",
                                  "my-mac:8790", "devbox.tailnet-abc.ts.net", "100.64.10.20:8788", "100.127.255.254",
                                  "[fd7a:115c:a1e0::42]:8790", "[::ffff:100.100.10.2]"])
def test_allowed_hosts(monkeypatch, host):
    monkeypatch.setattr(socket, "gethostname", lambda: "My-Mac.local")
    assert is_allowed_host(host)


@pytest.mark.parametrize("host", ["", "[::1", "evil.example:8788", "evil.ts.net.attacker.com", ".ts.net", "a/b.ts.net", "192.168.1.50",
                                  "10.0.0.8", "172.16.4.2", "[fd12:3456::1]", "8.8.8.8", "100.128.0.1", "0.0.0.0", "[::]",
                                  "169.254.1.1", "224.0.0.1", "not-an-ip"])
def test_refused_hosts(monkeypatch, host):
    monkeypatch.setattr(socket, "gethostname", lambda: "My-Mac.local")
    assert not is_allowed_host(host)


def test_rate_limiter() -> None:
    rl = LoginRateLimiter(max_fails=3, window=60.0)
    t = 100.0
    assert not rl.blocked("100.64.0.2", now=t)
    rl.record_failure("100.64.0.2", now=t)
    rl.record_failure("100.64.0.2", now=t + 1)
    assert not rl.blocked("100.64.0.2", now=t + 2)
    rl.record_failure("100.64.0.2", now=t + 2)
    assert rl.blocked("100.64.0.2", now=t + 3)
    assert not rl.blocked("100.64.0.2", now=t + 63)
    for i in range(3):
        rl.record_failure("100.64.0.2", now=t + 63 + i)
    assert rl.blocked("100.64.0.2", now=t + 66)
    rl.clear("100.64.0.2")
    assert not rl.blocked("100.64.0.2", now=t + 66)
