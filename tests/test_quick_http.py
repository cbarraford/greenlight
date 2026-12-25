"""Greenlight's servers start without a reverse DNS lookup: it took 35 s on GitHub's Macs, and PR CI runs on Linux, where it's instant."""
import socket

import pytest

import phone_api
import web_terminal
import webhooks


def _ipv6_loopback_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.parametrize("start", [
    lambda: webhooks.server("127.0.0.1", 0),
    lambda: phone_api.Server(0),
    lambda: web_terminal.WebTerminalServer("127.0.0.1", 0, socket_name="gl-quick-http", token=None, require_auth=False),
], ids=["webhooks", "phone", "web-terminal"])
def test_starting_looks_no_name_up(gl_home, monkeypatch, start):
    def lookup(*_a):
        raise AssertionError("looked its own name up")
    monkeypatch.setattr(socket, "getfqdn", lookup)
    with start() as srv:
        assert srv.server_name == str(srv.server_address[0])
        assert srv.server_port == srv.server_address[1] > 0


def test_starting_ipv6_looks_no_name_up(gl_home, monkeypatch):
    if not _ipv6_loopback_available():
        return
    def lookup(*_a):
        raise AssertionError("looked its own name up")
    monkeypatch.setattr(socket, "getfqdn", lookup)
    with web_terminal.WebTerminalServer("::1", 0, socket_name="gl-quick-http", token=None, require_auth=False) as srv:
        assert srv.server_name == "::1"
        assert srv.server_port == srv.server_address[1] > 0
