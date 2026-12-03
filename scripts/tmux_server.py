#!/usr/bin/env python3
"""Start the Mac's `greenlight` tmux server from a LaunchAgent, outside the app's process coalition.

A Dock Force Quit of any Greenlight app (even a stray --uitest build) SIGTERMs its whole coalition, and a tmux server
started by the app (or anything it spawned) stays in it: on 2026-12-03 that ended every agent at once. A launchd job
gets a coalition of its own, so the server outlives any app. No KeepAlive: `tmux -D` against a live server exits 1,
and launchd would respawn it forever; `ensure` kickstarts it on demand instead (never `-k`, which kills it).

    tmux_server.py ensure    # start it if it isn't running (a no-op off the Mac, on other sockets and in tests)
    tmux_server.py status    # {"running", "pid", "launchd"}: launchd is false when the server shares an app's coalition
"""
import contextlib
import ctypes
import fcntl
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

import diag

LABEL = "dev.greenlight.tmux"
SOCKET = "greenlight"
LOCK = f"/tmp/greenlight-tmux-server-{os.getuid()}.lock"  # noqa: S108 - never TMPDIR: the app, SSH and agents differ on it
ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SHELL", "GREENLIGHT_HOME")  # what panes inherit from the server: launchd's is bare


def _run(*argv, timeout=10):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def server_pid(tmux, socket):
    """The server's pid, or None when no server answers on the socket."""
    try:
        p = _run(tmux, "-L", socket, "display", "-p", "#{pid}", timeout=5)
        return int(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip().isdigit() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def wanted(socket):
    """Only the real socket on the Mac, never under a test run (tests use their own gl-* sockets)."""
    return (sys.platform == "darwin" and socket == SOCKET
            and not os.environ.get("GREENLIGHT_NO_MICROTICK") and not os.environ.get("PYTEST_CURRENT_TEST"))


def plist(tmux, socket, env=None):
    env = os.environ if env is None else env  # the caller's: term_bridge passes the env it gives panes
    return {"Label": LABEL, "ProgramArguments": [tmux, "-L", socket, "-f", "/dev/null", "-D"],
            "EnvironmentVariables": {k: env[k] for k in ENV_KEYS if env.get(k)}, "ProcessType": "Interactive"}


def start(tmux, socket, env=None, agents=None, wait=3.0):
    """Load the LaunchAgent (rewritten when its tmux path or environment changed) and kickstart it. -> pid or None."""
    f = (agents or Path.home() / "Library" / "LaunchAgents") / f"{LABEL}.plist"
    dom = f"gui/{os.getuid()}"
    body = plistlib.dumps(plist(tmux, socket, env))
    try:
        if "pid = " in _run("launchctl", "print", f"{dom}/{LABEL}").stdout:
            return None  # its server runs, only slow to answer: never bootout (or rewrite) under it
        if not f.exists() or f.read_bytes() != body:
            _run("launchctl", "bootout", f"{dom}/{LABEL}")  # an older definition: launchd keeps the loaded copy
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(body)
        _run("launchctl", "bootstrap", dom, str(f))  # rc 5 when it's already loaded: fine
        if _run("launchctl", "kickstart", f"{dom}/{LABEL}").returncode != 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if pid := server_pid(tmux, socket):
            return pid
        time.sleep(0.1)
    return None


def ensure(socket=None, tmux=None, env=None):
    """Start the server from launchd when none is running. -> True when this call started it. Never replaces a live
    server, and on any failure leaves things as they were: the caller's own `start-server` then starts one as before."""
    socket = socket or os.environ.get("GREENLIGHT_TMUX_SOCKET") or SOCKET
    tmux = tmux or shutil.which("tmux")
    if not tmux or not wanted(socket) or server_pid(tmux, socket):
        return False
    with _lock():  # the app and a tick may both find no server: one starts it, the other then finds it live
        if server_pid(tmux, socket):  # never bootout (start's rewrite) under a server another caller just started
            return False
        pid = start(tmux, socket, env)
    diag.event("tmux_server", did="start" if pid else "fail")
    return bool(pid)


@contextlib.contextmanager
def _lock():
    with open(LOCK, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def responsible(pid):
    """The pid macOS holds responsible for pid (its app, for a process an app spawned); None off the Mac."""
    try:
        f = ctypes.CDLL("/usr/lib/libSystem.B.dylib").responsibility_get_pid_responsible_for_pid
    except (OSError, AttributeError):
        return None
    f.restype, f.argtypes = ctypes.c_int, [ctypes.c_int]
    r = f(pid)
    return r if r > 0 else None


def status(socket=None, tmux=None):
    socket = socket or os.environ.get("GREENLIGHT_TMUX_SOCKET") or SOCKET
    pid = server_pid(tmux or shutil.which("tmux") or "tmux", socket)
    if not pid:
        return {"running": False}
    r = responsible(pid)
    return {"running": True, "pid": pid, "launchd": None if r is None else r == pid}


if __name__ == "__main__":
    diag.install("tmux_server")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "ensure":
        ensure()
    elif cmd == "status":
        print(json.dumps(status()))
    else:
        sys.exit(__doc__)
