"""Greenlight's servers start without a reverse DNS lookup: it took 35 s on GitHub's Macs, and PR CI runs on Linux, where it's instant."""
import socket

import pytest

import phone_api
import web_terminal
import webhooks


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
        assert srv.server_port == srv.server_address[1] > 0
