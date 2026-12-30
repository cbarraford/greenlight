#!/usr/bin/env python3
"""Start the Mac's `greenlight` tmux server from a LaunchAgent, outside the app's process coalition.

A Dock Force Quit of any Greenlight app (even a stray --uitest build) SIGTERMs its whole coalition, and a tmux server
started by the app (or anything it spawned) stays in it: on 2026-12-03 that ended every agent at once. A launchd job
gets a coalition of its own, so the server outlives any app. No KeepAlive: `tmux -D` against a live server exits 1,
and launchd would respawn it forever; `ensure` kickstarts it on demand instead (never `-k`, which kills it).

    tmux_server.py ensure    # start it if it isn't running (a no-op off the Mac, on other sockets and in tests); rc 3: a
                             # server holds the socket but doesn't answer, so start nothing (never a second server)
    tmux_server.py status    # {"running", "pid", "launchd", "servers"}: launchd is false when anything but the job started it
"""
import contextlib
import fcntl
import json
import os
import plistlib
import re
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag
from _gl import paths

LABEL = "dev.greenlight.tmux"
SOCKET = "greenlight"
LOCK = f"/tmp/greenlight-tmux-server-{os.getuid()}.lock"  # noqa: S108 - never TMPDIR: the app, SSH and agents differ on it
ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SHELL", "GREENLIGHT_HOME")  # what panes inherit from the server: launchd's is bare
NOFILE = 8192  # open files: about 2 per session (a pty, a socket); launchd's default 256 ran out at ~110 sessions on 2026-12-07


# What describes one agent or one Greenlight run, never the user's shell. A tmux server keeps the environment it was started with
# and gives it to every pane: one started from a headless `claude -p` had each later Claude think it was headless too (no
# /design, no artifacts) until 2026-12-21. Exact names: CLAUDE_CONFIG_DIR, CLAUDE_CODE_USE_BEDROCK and the like are the user's.
RUN_ENV = frozenset({
    "AI_AGENT", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_PERSONS_COREDUMP_FILTER",
    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS", "CLAUDE_EFFORT",
    "CLAUDE_PID", "GREENLIGHT_CHAT_DIR", "GREENLIGHT_FROM", "GREENLIGHT_REQUEST", "GREENLIGHT_REQUEST_FILE", "GREENLIGHT_RUN",
    "GREENLIGHT_SESSION", *(var for var, _ in diag.HARNESS_ENV)})


def run_vars(env):
    """The names in env that belong to one run. GIT_EDITOR only as the `true` Claude sets for its tools: in a pane it makes
    a plain `git commit` abort; any other value is the user's editor."""
    return sorted(k for k, v in env.items() if k in RUN_ENV or (k == "GIT_EDITOR" and v == "true"))


def clean_env(base=None):
    """A copy of base (os.environ) for a tmux client, which may start the server: without any run's own variables."""
    env = dict(os.environ if base is None else base)
    for var in run_vars(env):
        del env[var]
    return env


def _run(*argv, timeout=10):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


ANSWER_SECS = 5  # a server busier than this reads as not answering


def server_pid(tmux, socket):
    """The server's pid, or None when no server answers on the socket."""
    try:
        p = _run(tmux, "-L", socket, "display", "-p", "#{pid}", timeout=ANSWER_SECS)
        return int(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip().isdigit() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def scrub(tmux, socket):
    """Remove a run's variables from a live server's global environment, for one started before clean_env (or by hand). Only
    new panes change; what runs keeps its own. Best effort: a launch never fails on it."""
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        out = _run(tmux, "-L", socket, "show-environment", "-g", timeout=ANSWER_SECS).stdout
        names = run_vars(dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln))
        argv = [a for var in names for a in (";", "set-environment", "-g", "-u", var)][1:]
        if argv and _run(tmux, "-L", socket, *argv, timeout=ANSWER_SECS).returncode == 0:
            diag.event("tmux_server", did="scrub", n=len(names))


def wanted(socket):
    """Only the real socket on the Mac, never under a test run (tests use their own gl-* sockets)."""
    return (sys.platform == "darwin" and socket == SOCKET
            and not os.environ.get("GREENLIGHT_NO_MICROTICK") and not os.environ.get("PYTEST_CURRENT_TEST"))


def plist(tmux, socket, env=None):
    env = os.environ if env is None else env  # the caller's: term_bridge passes the env it gives panes
    env_vars = {k: env[k] for k in ENV_KEYS if env.get(k)}
    env_vars["GREENLIGHT_TMUX_SOCKET"] = socket
    return {"Label": LABEL, "ProgramArguments": [tmux, "-L", socket, "-f", "/dev/null", "-D"],
            "EnvironmentVariables": env_vars, "ProcessType": "Interactive",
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


class Deaf(RuntimeError):
    """A tmux server still holds the socket but doesn't answer: a start-capable client (start-server, new-session) would
    put a second server on the path and orphan the first with every agent in it (2026-12-07). Start nothing."""


def raise_nofile(want=NOFILE):
    """Raise this process's soft open-file limit to `want` (never lower it): a tmux server this process or its children
    start inherits it, however it starts. launchd's plist covers only its own job."""
    with contextlib.suppress(ValueError, OSError):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want if hard == resource.RLIM_INFINITY else min(want, hard), hard))


def holders(socket):
    """Pids of tmux servers holding the socket's path, answering or not (a client's end shows no path). [] when lsof can't
    say. Two pids: a second server took the path, and the first runs on, unreachable."""
    tail = f"/tmux-{os.getuid()}/{socket}"
    try:
        out = _run("lsof", "-n", "-a", "-U", "-c", "tmux", "-Fpn").stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids, pid = set(), None
    for ln in out.splitlines():
        if ln[:1] == "p" and ln[1:].isdigit():
            pid = int(ln[1:])
        elif ln[:1] == "n" and ln[1:].split(" ")[0].endswith(tail) and pid:  # Linux adds " type=STREAM (LISTEN)"
            pids.add(pid)
    return sorted(pids)


def ensure(socket=None, tmux=None, env=None):
    """Start the server from launchd when none is running. -> True when this call started it. Never replaces a live
    server (it only scrubs its environment), and on any failure leaves things as they were: the caller's own `start-server`
    then starts one as before.
    Raises Deaf when a server holds the socket but doesn't answer: the caller must then start nothing on it."""
    socket = socket or os.environ.get("GREENLIGHT_TMUX_SOCKET") or SOCKET
    tmux = tmux or shutil.which("tmux")
    raise_nofile()
    if not tmux:
        return False
    if server_pid(tmux, socket):
        scrub(tmux, socket)
        return False
    if shutil.which(tmux) and (pids := holders(socket)):  # slow path only: an answering server never pays for lsof
        time.sleep(1)  # one another client is starting binds the path a moment before it answers: not deaf
        if not _refuses(tmux, socket):
            return False  # it answers, or it's only busy: a client waits on a busy one and never starts another
        diag.event("tmux_server", did="deaf", n=len(pids))
        raise Deaf(f"a tmux server (pid {', '.join(map(str, pids))}) holds -L {socket} but isn't answering, likely out of "
                   "open files: not starting a second one. Check `diag.py doctor`.")
    if not wanted(socket):
        return False
    with _lock():  # the app and a tick may both find no server: one starts it, the other then finds it live
        if server_pid(tmux, socket):  # never bootout (start's rewrite) under a server another caller just started
            return False
        pid = start(tmux, socket, env)
    diag.event("tmux_server", did="start" if pid else "fail")
    return bool(pid)


def _refuses(tmux, socket):
    """True when a client is turned away (dropped, refused, no path): the case where tmux's client starts a new server."""
    try:
        return _run(tmux, "-L", socket, "display", "-p", "#{pid}", timeout=ANSWER_SECS).returncode != 0
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return True


@contextlib.contextmanager
def _lock():
    with open(LOCK, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


_JOB = f"gui/{os.getuid()}/{LABEL}"
_NOT_LOADED = (3, 113)  # launchctl: 3 No such process, 113 Could not find specified service


def _launchd_job():
    """(state, pid) for our launchd job: ('loaded', pid_or_None), ('absent', None), or ('unknown', None)."""
    try:
        p = _run("launchctl", "print", _JOB)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", None
    if p.returncode == 0:
        out = p.stdout or ""
        if m := re.search(r"^\s*pid = (\d+)", out, re.M):
            return "loaded", int(m.group(1))
        if re.search(r"^\s*state = not running\b", out, re.M):
            return "loaded", None
        return "unknown", None
    return ("absent", None) if p.returncode in _NOT_LOADED else ("unknown", None)


def launchd_pid():
    """The pid launchd runs dev.greenlight.tmux as, or None (not loaded, not running, off the Mac)."""
    return _launchd_job()[1]


def _is_idle(pid, socket):
    """True only when `socket` is answered by `pid` itself and reports zero sessions (fail closed on any doubt)."""
    tmux = shutil.which("tmux") or "tmux"
    if server_pid(tmux, socket) != pid:
        return False
    try:
        p = _run(tmux, "-L", socket, "list-sessions", "-F", "#{session_id}", timeout=ANSWER_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and p.stdout is not None and not p.stdout.strip()


def _bootout():
    """Unload our job from launchd; True when removed or already absent (rc 3/113)."""
    try:
        return _run("launchctl", "bootout", _JOB).returncode in (0, *_NOT_LOADED)
    except (OSError, subprocess.TimeoutExpired):
        return False


def uninstall(agents=None, socket=SOCKET):
    """Undo `start`: remove the LaunchAgent and end its server, unless a terminal still runs in it (an agent may be at
    work): then only the plist goes and the server is left to the user. -> what to tell them, "" when nothing was there."""
    f = (agents or Path.home() / "Library" / "LaunchAgents") / f"{LABEL}.plist"
    had = f.exists()
    if not paths.own_home():  # the loaded job is the account's, not this HOME's
        f.unlink(missing_ok=True)
        return f"{f} removed" if had else ""
    state, pid = _launchd_job()
    if state == "absent" and not had:
        return ""
    f.unlink(missing_ok=True)
    if state == "absent":
        return f"{LABEL} launch agent removed"
    if state == "unknown" or (pid and not _is_idle(pid, socket)):
        head = f"{LABEL} launch agent removed, but its" if had else f"{LABEL}'s"
        return f"{head} terminals may still run. Once their work is done, `launchctl bootout {_JOB}` ends them all."
    if not _bootout():
        return f"{LABEL} launch agent could not be unloaded; run `launchctl bootout {_JOB}` to finish."
    return f"{LABEL} launch agent removed"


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
        return {"running": False, "servers": len(holders(socket))}  # 1+: a server holds the socket but doesn't answer
    return {"running": True, "pid": pid, "launchd": pid == launchd_pid(),  # else an app (or a shell) started it
            "servers": len(holders(socket)) or 1}  # 2+: a second server took the path; the older one runs on, orphaned


if __name__ == "__main__":
    diag.install("tmux_server")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "ensure":
        try:
            ensure()
        except Deaf as e:
            print(e, file=sys.stderr)
            sys.exit(3)  # the app's pane then opens a plain shell, no tmux (App.paneCmd)
    elif cmd == "status":
        print(json.dumps(status()))
    else:
        sys.exit(__doc__)
