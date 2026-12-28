"""An HTTP server that starts at once, even where a reverse DNS lookup hangs, and the guards a server on a tailnet needs."""
from __future__ import annotations

import http.server
import ipaddress
import re
import socket
import socketserver
import threading
import time

RATE_WINDOW_SECS = 60.0
RATE_MAX_FAILS = 10
TAILSCALE_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


class QuickHTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer's own server_bind also looks up the address's full name (socket.getfqdn), which only CGI scripts need
        # and which can take over 30 s on a Mac.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]


def _extract_host(host_header: str) -> str:
    h = (host_header or "").strip()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end].lower() if end > 0 else ""
    return h.split(":", 1)[0].lower()


def is_allowed_host(host_header: str) -> bool:
    """Reject DNS-rebinding Host headers; permit localhost, this machine's name, and Tailscale hosts and IPs."""
    host = _extract_host(host_header)
    if not host:
        return False
    local = socket.gethostname().lower()
    if host == "localhost" or (local and host in (local, local.split(".", 1)[0])):
        return True
    if host.endswith(".ts.net") and len(host) > len(".ts.net") and re.fullmatch(r"[a-z0-9.-]+", host):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in net for net in TAILSCALE_NETS)


class LoginRateLimiter:
    """In-memory per-peer sliding-window failure limiter."""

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
