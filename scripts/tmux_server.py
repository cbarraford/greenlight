#!/usr/bin/env python3
"""Start the Mac's `greenlight` tmux server from a LaunchAgent, outside the app's process coalition.

A Dock Force Quit of any Greenlight app (even a stray --uitest build) SIGTERMs its whole coalition, and a tmux server
started by the app (or anything it spawned) stays in it: on 2026-12-03 that ended every agent at once. A launchd job
gets a coalition of its own, so the server outlives any app. No KeepAlive: `tmux -D` against a live server exits 1,
and launchd would respawn it forever; `ensure` kickstarts it on demand instead (never `-k`, which kills it).

    tmux_server.py ensure    # start it if it isn't running (a no-op off the Mac, on other sockets and in tests)
    tmux_server.py status    # {"running", "pid", "launchd"}: launchd is false when anything but the job started it
"""
import contextlib
import fcntl
import json
import os
import plistlib
import re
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
NOFILE = 8192  # open files: about 2 per session (a pty, a socket); launchd's default 256 ran out at ~110 sessions on 2026-12-07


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
            "EnvironmentVariables": {k: env[k] for k in ENV_KEYS if env.get(k)}, "ProcessType": "Interactive",
            "SoftResourceLimits": {"NumberOfFiles": NOFILE}}


def start(tmux, socket, env=None, agents=None, wait=3.0):
    """Load the LaunchAgent (rewritten when its tmux path or environment changed) and kickstart it. -> pid or None."""
    f = (agents or Path.home() / "Library" / "LaunchAgents") / f"{LABEL}.plist"
    dom = f"gui/{os.getuid()}"
    body = plistlib.dumps(plist(tmux, socket, env))
    try:
        if launchd_pid():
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


def launchd_pid():
    """The pid launchd runs dev.greenlight.tmux as, or None (not loaded, not running, off the Mac)."""
    try:
        out = _run("launchctl", "print", f"gui/{os.getuid()}/{LABEL}").stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"^\s*pid = (\d+)", out, re.M)
    return int(m.group(1)) if m else None


def fds(pid, agents=None):
    """The server's open descriptors and its limit, {n, limit}, or None when lsof or ps can't say. Out of them, tmux drops
    every new client ('server exited unexpectedly'). The limit is the LaunchAgent's NumberOfFiles only when the server started
    after that plist was written; an older server keeps launchd's default (`launchctl limit maxfiles`) until it restarts."""
    f = (agents or Path.home() / "Library" / "LaunchAgents") / f"{LABEL}.plist"
    try:
        out = _run("lsof", "-n", "-P", "-p", str(pid)).stdout
        up = diag._etime_secs(_run("ps", "-o", "etime=", "-p", str(pid)).stdout)
        limit = int(_run("launchctl", "limit", "maxfiles").stdout.split()[1])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None
    with contextlib.suppress(OSError, ValueError, AttributeError):
        own = plistlib.loads(f.read_bytes()).get("SoftResourceLimits", {}).get("NumberOfFiles")
        if own and f.stat().st_mtime < time.time() - up:
            limit = own
    n = sum(1 for ln in out.splitlines()[1:] if ln.split()[3:4] and ln.split()[3][:1].isdigit())  # numbered fds, not cwd/txt
    return {"n": n, "limit": limit} if n else None


def status(socket=None, tmux=None):
    socket = socket or os.environ.get("GREENLIGHT_TMUX_SOCKET") or SOCKET
    pid = server_pid(tmux or shutil.which("tmux") or "tmux", socket)
    if not pid:
        return {"running": False}
    return {"running": True, "pid": pid, "launchd": pid == launchd_pid()}  # else an app (or a shell) started it


if __name__ == "__main__":
    diag.install("tmux_server")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "ensure":
        ensure()
    elif cmd == "status":
        print(json.dumps(status()))
    else:
        sys.exit(__doc__)
