#!/usr/bin/env python3
"""term_bridge: single persistent multiplexed PTY/tmux bridge + standby shell pool for Greenlight.

Runs one long-lived process per host (locally or over a single SSH stdio stream) so opening a new
terminal tab needs zero local forkpty/ssh spawns and can claim a pre-warmed `gl-warm-*` tmux
session for the active workspace via `tmux rename-session` (~6 ms on host + 1 RTT).

Protocol (line-delimited JSON on stdin/stdout; binary PTY payloads are base64-encoded):
  bridge -> app: {"e":"ready","v":1,"tmux":true}
                 {"e":"opened","id":"0:1","warm":true}
                 {"e":"out","id":"0:1","d":"<b64>"}
                 {"e":"exit","id":"0:1","code":0}
                 {"e":"metrics","metrics":{...}}
                 {"e":"pong"}
  app -> bridge: {"op":"config","tmux_opts":[...],"hooks":[...],"tmux_mark":"...","run_mark":"..."}
                 {"op":"open","id":"0:1","session":"mc-...","cwd":"/path","cols":80,"rows":24,"run":""}
                 {"op":"in","id":"0:1","d":"<b64>"}
                 {"op":"size","id":"0:1","cols":120,"rows":40}
                 {"op":"close","id":"0:1","session":"mc-...","kill":true}
                 {"op":"warm","cwd":"/path","from":"mc-..."}
                 {"op":"kill","session":"mc-..."}
                 {"op":"metrics"}
                 {"op":"ping"}

Stdlib only. Quitting the bridge detaches user `mc-*` sessions (never kills them) and cleans up
only its own unused `gl-warm-*` standby session.
"""
from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import json
import os
import queue
import re
import secrets
import selectors
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import bins
import diag
import host_metrics

SESSION_RE = re.compile(r"^mc-[\w-]{1,64}\Z")
PANE_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{1,64}\Z")
SOCKET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\Z")
WARM_PREFIX = "gl-warm-"
WARM_DEADLINE = 15.0  # secs a standby's start-server/new-session client may run; one blocked on tmux's socket lock never exits
WARM_PID_RE = re.compile(r"^gl-warm-(\d+)-[0-9a-f]+\Z")
DEFAULT_TMUX_MARK = "\x1b]6973;greenlight-tmux\x07"
DEFAULT_RUN_MARK = "\x1b]6973;greenlight-run\x07"
DEFAULT_FRESH_MARK = "\x1b]6973;greenlight-fresh\x07"
NON_POSIX_SHELLS = frozenset({"fish", "csh", "tcsh", "nu", "xonsh"})
MAX_IN_BUF = 4 * 1024 * 1024
# Leave room for another paste or keys while a reader is paused. Each frame
# must also fit MAX_IN_BUF after base64 encoding and JSON framing.
MAX_INPUT = 2 * 1024 * 1024
MAX_WRITE_BUF = 2 * MAX_INPUT
OUT_HIGH_WATER = 2 * 1024 * 1024
OUT_LOW_WATER = 512 * 1024
OUT_COALESCE_CAP = 65536
OUT_FLUSH_THRESHOLD = 32768
FAST_PATH_DIRS = (
    "~/.local/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/opt/local/bin",
    "/nix/var/nix/profiles/default/bin",
    "~/.nix-profile/bin",
)


def sanitize_text(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    return val.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8")


def valid_session(name: Any) -> str | None:
    return name if isinstance(name, str) and SESSION_RE.fullmatch(name) else None


def valid_pane_id(pane_id: Any) -> str | None:
    return pane_id if isinstance(pane_id, str) and PANE_ID_RE.fullmatch(pane_id) else None


def ensure_server(socket: str, tmux_bin: str | None, env: dict) -> str:
    """The Mac's `greenlight` server starts from launchd, outside the app's coalition (tmux_server.py); else as before.
    -> "" to go on, or why not: a server holds the socket but doesn't answer, and a start-capable command (start-server,
    new-session) would put a second server on the path, orphaning the first with every agent in it."""
    if tmux_bin:
        import tmux_server

        try:
            tmux_server.ensure(socket, tmux_bin, env)
        except tmux_server.Deaf as e:
            return str(e)
        except Exception:  # noqa: BLE001, S110 - anything else: start it as before
            pass
    return ""


def valid_socket(name: str) -> str:
    if not name or name[0] in ".-" or ".." in name or not SOCKET_RE.fullmatch(name):
        raise ValueError(f"invalid tmux socket: {name!r}")
    return name


def clamp_size(cols: Any, rows: Any) -> tuple[int, int]:
    c = cols if isinstance(cols, int) and not isinstance(cols, bool) else 80
    r = rows if isinstance(rows, int) and not isinstance(rows, bool) else 24
    return max(10, min(c, 65535)), max(2, min(r, 65535))


def resolve_cwd(cwd: Any) -> str:
    home = os.path.expanduser("~")
    if isinstance(cwd, str) and cwd.startswith("/") and ".." not in cwd.split("/") and os.path.isdir(cwd):
        return os.path.normpath(cwd)
    return home


def default_shell(env: dict[str, str]) -> str:
    shell = sanitize_text(env.get("SHELL")).strip()
    if shell:
        return shell
    return "/bin/zsh" if os.access("/bin/zsh", os.X_OK) else "/bin/sh"


_SYS_PATH_DIRS = frozenset({"/usr/bin", "/bin", "/usr/sbin", "/sbin"})


def build_env(base: dict[str, str] | None = None) -> dict[str, str]:
    import tmux_server

    env = tmux_server.clean_env(base)  # a server started here hands its env to every pane
    env.pop("TMUX", None)  # the bridge may itself be launched inside tmux; its clients must attach independently
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["TERM_PROGRAM"] = "Greenlight"
    cur = [p for p in (env.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin").split(":") if p]
    extra = list(dict.fromkeys(os.path.expanduser(d) for d in FAST_PATH_DIRS))
    extra_set = set(extra)
    rest = [p for p in cur if p not in extra_set]
    # first ahead of system dirs even when diag.install's bins.ensure_path appended them, without demoting user venv/pyenv prefixes
    sys_idx = next((i for i, p in enumerate(rest) if p in _SYS_PATH_DIRS), len(rest))
    env["PATH"] = ":".join(rest[:sys_idx] + extra + rest[sys_idx:])
    if not any(env.get(k) for k in ("LANG", "LC_ALL", "LC_CTYPE")):
        env["LANG"] = "en_US.UTF-8"
    return env


def set_winsize(fd: int, cols: int, rows: int) -> None:
    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _set_nonblock(fd: int) -> None:
    with contextlib.suppress(OSError):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)


def _attach_ctty() -> None:
    os.setsid()
    with contextlib.suppress(OSError):
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _split_tmux_cmds(cmds: list[str]) -> list[str]:
    argv: list[str] = []
    for raw in cmds:
        clean = sanitize_text(raw)
        if not clean.strip():
            continue
        try:
            toks = shlex.split(clean)
        except ValueError:
            continue
        if toks:
            argv.extend([";", *toks])
    return argv


class PaneProc:
    """One attached PTY child process multiplexed by TermBridge."""

    def __init__(self, pane_id: str, session: str, master_fd: int, proc: subprocess.Popen[bytes]) -> None:
        self.pane_id = pane_id
        self.session = session
        self.master_fd = master_fd
        self.proc = proc
        self.write_buf = bytearray()
        self.paused = False  # the app has enough of this pane's output for now (op "pause")

    def resize(self, cols: int, rows: int) -> None:
        if self.master_fd >= 0:
            set_winsize(self.master_fd, cols, rows)

    def close_master(self) -> None:
        if self.master_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.master_fd)
            self.master_fd = -1

    def terminate_group(self) -> None:
        if self.proc.poll() is not None:
            return
        with contextlib.suppress(OSError):
            os.killpg(self.proc.pid, signal.SIGHUP)
        with contextlib.suppress(OSError):
            os.killpg(self.proc.pid, signal.SIGTERM)
        with contextlib.suppress(OSError):
            self.proc.terminate()

    def kill_group(self) -> None:
        if self.proc.poll() is not None:
            return
        with contextlib.suppress(OSError):
            os.killpg(self.proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            self.proc.kill()

    def stop(self) -> None:
        self.close_master()
        if self.proc.poll() is None:
            self.terminate_group()
            try:
                self.proc.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                self.kill_group()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    self.proc.wait(timeout=0.3)


class StandbyPool:
    """Keeps at most one pre-warmed `gl-warm-*` tmux session for the focused pane's folder."""

    def __init__(self, tmux_bin: str | None, socket: str, env: dict[str, str]) -> None:
        self.tmux_bin = tmux_bin
        self.socket = socket
        self.env = env
        self.opts_argv: list[str] = []
        self.warm_name: str | None = None
        self.warm_cwd: str = ""
        self.warm_session: str = ""
        self.warm_proc: subprocess.Popen[bytes] | None = None
        self.warm_at = 0.0
        self.last_size: tuple[int, int] = (80, 24)
        self._retired: list[tuple[subprocess.Popen[bytes], str]] = []
        self._retired_at: dict[subprocess.Popen[bytes], float] = {}
        self._pending_kills: list[tuple[subprocess.Popen[bytes], str, float]] = []
        self._swept = False
        self._opts_server_pid: int | None = None
        self._opts_socket_path: str = ""
        self._opts_socket_ino: int | None = None

    def _clear_opts_cache(self) -> None:
        self._opts_server_pid = None
        self._opts_socket_path = ""
        self._opts_socket_ino = None

    def set_opts(self, tmux_opts: list[str], hooks: list[str]) -> None:
        new_argv = _split_tmux_cmds([*tmux_opts, *hooks])
        if new_argv != self.opts_argv:
            self.opts_argv = new_argv
            self._clear_opts_cache()

    def _opts_live(self) -> bool:
        if not self._opts_server_pid or not self._opts_socket_path or self._opts_socket_ino is None:
            return False
        try:
            os.kill(self._opts_server_pid, 0)
            st = os.stat(self._opts_socket_path)
        except OSError:
            self._clear_opts_cache()
            return False
        if st.st_ino != self._opts_socket_ino:
            self._clear_opts_cache()
            return False
        return True

    @staticmethod
    def _kill_timed_out(proc: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(OSError):
            proc.kill()  # SIGKILL: tmux client waiting on socket lock ignores SIGTERM
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
        if getattr(proc, "stdout", None) is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()  # type: ignore[union-attr]

    def ensure_opts_prefix(self) -> list[str]:
        """Configure server-global tmux options/hooks once per live tmux server PID.
        Returns `[]` when an already-running server has `opts_argv` applied (fast path),
        or `["start-server", *opts_argv, ";"]` on a cold server with zero sessions (never
        leaves an empty `exit-empty off` server behind, where `tmux list-panes -a` fails)."""
        if not self.tmux_bin:
            return ["start-server", *self.opts_argv, ";"]
        if not self.opts_argv:
            return []
        if self._opts_live():
            return []
        proc: subprocess.Popen[bytes] | None = None
        try:
            # Probe whether a server with live sessions already exists (no start-server).
            proc = subprocess.Popen(
                [self.tmux_bin, "-L", self.socket, "display-message", "-p", "#{pid}\t#{socket_path}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
                close_fds=True,
            )
            out_b, _ = proc.communicate(timeout=4.0)
            if proc.returncode == 0:
                parts = out_b.decode("utf-8", errors="replace").strip().split("\t", 1)
                if len(parts) == 2 and parts[0].isdigit() and parts[1]:
                    pid = int(parts[0])
                    st = os.stat(parts[1])
                    if pid > 0:
                        # Apply server-global options once onto this live server.
                        apply_proc = subprocess.Popen(
                            [*self._base(), *self.opts_argv[1:]],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=self.env,
                            close_fds=True,
                        )
                        try:
                            apply_proc.wait(timeout=5.0)
                        except subprocess.TimeoutExpired:
                            self._kill_timed_out(apply_proc)
                        if apply_proc.returncode == 0:
                            self._opts_server_pid = pid
                            self._opts_socket_path = parts[1]
                            self._opts_socket_ino = st.st_ino
                            return []
        except subprocess.TimeoutExpired:
            if proc is not None:
                self._kill_timed_out(proc)
        except OSError:
            pass
        return ["start-server", *self.opts_argv, ";"]

    def set_size(self, cols: int, rows: int) -> None:
        self.last_size = (cols, rows)

    def _base(self) -> list[str]:
        assert self.tmux_bin is not None
        return [self.tmux_bin, "-L", self.socket, "-f", "/dev/null"]

    def _run_quick(self, args: list[str], timeout: float = 3.0) -> int:
        if not self.tmux_bin:
            return 127
        try:
            r = subprocess.run(
                [self.tmux_bin, "-L", self.socket, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
                timeout=timeout,
            )
            return r.returncode
        except (OSError, subprocess.SubprocessError):
            return 1

    def pane_cwd(self, session: str) -> str:
        """The live folder of `session`'s pane (tmux's pane_current_path), or "" when tmux has no such session here."""
        if not session or not self.tmux_bin:
            return ""
        try:
            r = subprocess.run(
                [self.tmux_bin, "-L", self.socket, "display-message", "-p", "-t", f"={session}:", "#{pane_current_path}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=self.env,
                timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return r.stdout.removesuffix("\n") if r.returncode == 0 else ""

    def _list_sessions(self) -> list[str]:
        if not self.tmux_bin:
            return []
        try:
            r = subprocess.run(
                [self.tmux_bin, "-L", self.socket, "list-sessions", "-F", "#{session_name}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self.env,
                text=True,
                timeout=2.0,
            )
            return r.stdout.splitlines() if r.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            return []

    def sweep_stale(self) -> None:
        if self._swept or not self.tmux_bin:
            return
        self._swept = True
        me = os.getpid()
        for name in self._list_sessions():
            m = WARM_PID_RE.fullmatch(name)
            if not m:
                continue
            pid = int(m.group(1))
            if pid <= 0 or pid == me:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self.kill_session(name)
            except OSError:
                pass

    def has_session(self, session: str) -> bool:
        return self._run_quick(["has-session", "-t", f"={session}"], timeout=2.0) == 0

    def kill_session(self, session: str) -> None:
        if session and self.tmux_bin:
            self._run_quick(["kill-session", "-t", f"={session}"], timeout=2.0)

    def kill_session_async(self, session: str) -> None:
        """Spawn non-blocking `tmux kill-session` so the keystroke loop never stalls."""
        if not session or not self.tmux_bin:
            return
        try:
            proc = subprocess.Popen(
                [self.tmux_bin, "-L", self.socket, "kill-session", "-t", f"={session}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
                close_fds=True,
            )
            self._pending_kills.append((proc, session, time.monotonic()))
        except (OSError, ValueError):
            self.kill_session(session)

    def wait_pending_kills(self, session: str | None = None, timeout: float = 2.0) -> None:
        """Wait for in-flight async kill-session procs (all, or matching `session`), falling back to sync kill."""
        if not self._pending_kills:
            return
        deadline = time.monotonic() + timeout
        still: list[tuple[subprocess.Popen[bytes], str, float]] = []
        for proc, target, started in self._pending_kills:
            if session is not None and target != session:
                still.append((proc, target, started))
                continue
            rem = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=0.3)
                if target:
                    self.kill_session(target)
        self._pending_kills = still

    def has_pending_work(self) -> bool:
        return self.warm_proc is not None or bool(self._retired) or bool(self._pending_kills)

    def _reap_proc(self) -> None:
        if self.warm_proc is None:
            return
        rc = self.warm_proc.poll()
        if rc is None and time.monotonic() - self.warm_at > WARM_DEADLINE:
            with contextlib.suppress(OSError):
                self.warm_proc.kill()  # SIGKILL: tmux's client ignores SIGTERM while it waits on the socket lock
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                rc = self.warm_proc.wait(timeout=0.5)
        if rc is None:
            return
        self.warm_proc = None
        if rc != 0:
            name = self.warm_name
            self.warm_name = None
            self.warm_cwd = ""
            self.warm_session = ""
            if name and self.has_session(name):
                self.kill_session(name)

    def _poll_retired(self, proc: subprocess.Popen[bytes], now: float) -> int | None:
        rc = proc.poll()
        started = self._retired_at.get(proc)
        if rc is None and started is not None and now - started > WARM_DEADLINE:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                rc = proc.wait(timeout=0.5)
        return rc

    def tick(self) -> None:
        self._reap_proc()
        now = time.monotonic()
        if self._pending_kills:
            still_k: list[tuple[subprocess.Popen[bytes], str, float]] = []
            for proc, target, started in self._pending_kills:
                rc = proc.poll()
                if rc is None and now - started > WARM_DEADLINE:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        rc = proc.wait(timeout=0.3)
                if rc is None:
                    still_k.append((proc, target, started))
            self._pending_kills = still_k
        if not self._retired:
            return
        still: list[tuple[subprocess.Popen[bytes], str]] = []
        for proc, name in self._retired:
            if self._poll_retired(proc, now) is None:
                still.append((proc, name))
            else:
                self._retired_at.pop(proc, None)
                if name:
                    self.kill_session(name)
        self._retired = still

    def _retire_current(self) -> None:
        if not self.warm_name:
            return
        old = self.warm_name
        old_proc = self.warm_proc
        self.warm_name = None
        self.warm_cwd = ""
        self.warm_session = ""
        self.warm_proc = None
        if old_proc is not None and old_proc.poll() is None:
            with contextlib.suppress(OSError):
                old_proc.kill()  # never SIGTERM: a client blocked on tmux's socket lock ignores it and piles up (2026-12-07)
            self._retired.append((old_proc, old))
        else:
            self.kill_session(old)

    def warm(self, cwd: str, target_session: str = "") -> None:
        if not self.tmux_bin:
            return
        target = resolve_cwd(cwd)
        want_session = valid_session(target_session) or ""
        if ensure_server(self.socket, self.tmux_bin, self.env):
            return  # a deaf server holds the socket: warm nothing (the pane's own launch says why)
        self.tick()
        if self.warm_name and self.warm_cwd == target and self.warm_session == want_session:
            if self.warm_proc is not None or self.has_session(self.warm_name):
                return
            self.warm_name = None
            self.warm_session = ""
        self._retire_current()
        name = f"{WARM_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
        cols, rows = self.last_size
        env_args = ["-e", f"GREENLIGHT_TMUX_SOCKET={self.socket}"]
        if want_session:
            env_args += ["-e", f"GREENLIGHT_SESSION={want_session}"]
        argv = [
            *self._base(),
            *self.ensure_opts_prefix(),
            "new-session",
            "-d",
            "-s",
            name,
            "-c",
            target.replace("#", "##"),  # a format: ade_basement._spawn
            "-x",
            str(cols),
            "-y",
            str(rows),
            *env_args,
            *_pane_argv(target, f"exec {shlex.quote(default_shell(self.env))} -l"),
        ]
        try:
            self.warm_proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
                cwd=target,
                close_fds=True,
            )
            self.warm_name = name
            self.warm_cwd = target
            self.warm_session = want_session
            self.warm_at = time.monotonic()
        except (OSError, ValueError):
            self.warm_name = None
            self.warm_cwd = ""
            self.warm_session = ""
            self.warm_proc = None

    def _retire_claimed(self, proc: subprocess.Popen[bytes], started: float, kill: bool) -> None:
        if proc.poll() is not None:
            return
        if kill:
            with contextlib.suppress(OSError):
                proc.kill()
        self._retired.append((proc, ""))
        self._retired_at[proc] = started

    def _claim_argv(self, name: str, session: str, target: str, warm_session: str) -> list[str]:
        """Tmux command to claim standby `name` as `session`.

        When warmed with `target_session == session`, the pre-warmed shell already has the right env so
        only `rename-session` runs (zero respawn). For legacy callers without `next_session`, configure and
        respawn the private `gl-warm-*` session *before* renaming so a collision on `session` can never
        respawn or kill another caller's live session.
        """
        if warm_session == session:
            return ["rename-session", "-t", f"={name}", session]
        shell_cmd = _pane_argv(target, f"exec {shlex.quote(default_shell(self.env))} -l")
        return [
            "set-environment", "-t", f"={name}", "GREENLIGHT_SESSION", session,
            ";", "set-environment", "-t", f"={name}", "GREENLIGHT_TMUX_SOCKET", self.socket,
            ";", "respawn-pane", "-k", "-t", f"={name}:",
            "-c", target.replace("#", "##"),
            "-e", f"GREENLIGHT_SESSION={session}",
            "-e", f"GREENLIGHT_TMUX_SOCKET={self.socket}",
            *shell_cmd,
            ";", "rename-session", "-t", f"={name}", session,
        ]

    def claim(self, cwd: str, session: str) -> bool:
        if not self.tmux_bin or not self.warm_name:
            return False
        target = resolve_cwd(cwd)
        if self.warm_cwd != target or (self.warm_session and self.warm_session != session):
            return False
        retired_proc: subprocess.Popen[bytes] | None = None
        retired_at = self.warm_at if self.warm_at else time.monotonic()
        if self.warm_proc is not None:
            try:
                rc = self.warm_proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                # tmux creates the session before its client process has fully exited.
                # Claim the usable session now and reap that client through the retired list.
                if not self.has_session(self.warm_name):
                    return False
                retired_proc = self.warm_proc
                rc = 0
            self.warm_proc = None
            if rc != 0:
                name = self.warm_name
                self.warm_name = None
                self.warm_cwd = ""
                self.warm_session = ""
                self.warm_at = 0.0
                if name and self.has_session(name):
                    self.kill_session(name)
                return False
        name = self.warm_name
        warm_session = self.warm_session
        self.warm_name = None
        self.warm_cwd = ""
        self.warm_session = ""
        self.warm_at = 0.0
        if self._run_quick(self._claim_argv(name, session, target, warm_session), timeout=2.0) == 0:
            if retired_proc is not None:
                self._retire_claimed(retired_proc, retired_at, kill=False)
            return True
        if retired_proc is not None:
            self._retire_claimed(retired_proc, retired_at, kill=True)
        if self.has_session(name):
            self.kill_session(name)
        return False

    def cleanup(self) -> None:
        if self.warm_proc is not None:
            if self.warm_proc.poll() is None:
                with contextlib.suppress(OSError):
                    self.warm_proc.terminate()
                try:
                    self.warm_proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        self.warm_proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        self.warm_proc.wait(timeout=0.3)
                except OSError:
                    pass
            self.warm_proc = None
        if self.warm_name:
            name = self.warm_name
            self.warm_name = None
            self.warm_cwd = ""
            self.warm_session = ""
            self.kill_session(name)
        for proc, name in self._retired:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=0.3)
            if name:
                self.kill_session(name)
        self._retired.clear()
        self._retired_at.clear()
        self.wait_pending_kills(timeout=2.0)


def _sweep_stale_sessions(tmux_bin: str | None, socket: str, env: dict[str, str]) -> None:
    """Thread-safe standalone sweep of dead-bridge `gl-warm-*` sessions using immutable snapshots."""
    if not tmux_bin:
        return
    try:
        r = subprocess.run(
            [tmux_bin, "-L", socket, "list-sessions", "-F", "#{session_name}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
            timeout=2.0,
        )
        names = r.stdout.splitlines() if r.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        return
    me = os.getpid()
    for name in names:
        m = WARM_PID_RE.fullmatch(name)
        if not m:
            continue
        pid = int(m.group(1))
        if pid <= 0 or pid == me:
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [tmux_bin, "-L", socket, "kill-session", "-t", f"={name}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=2.0,
                )
        except OSError:
            pass


def _in_dir(cwd: str, cmd: str) -> str:
    """A tmux pane command that first moves into `cwd`. `-c` alone isn't enough: tmux 3.7 chdirs its own server into
    the pane's dir to fork, and when the server's cwd is gone (a fork that failed out of open files leaves it in that
    worktree, which is later removed) getcwd fails and it skips the chdir: every new pane started in the dead dir and its
    shell hung (2026-12-08). A cd in the pane needs no server restart. `cwd` is absolute (resolve_cwd): no `--`, for fish.
    No `2>/dev/null` either: csh and tcsh read the 2 as a second folder, and every pane started in the home folder."""
    return f"cd {shlex.quote(cwd)} || cd; {cmd}"


def _pane_argv(cwd: str, cmd: str) -> list[str]:
    """`_in_dir` as separate words, which tmux execs itself. It runs a lone string through the user's own `$SHELL -c`, and
    xonsh and nushell can't read `||` or `'\\''`: the pane died at once and left its greenlight-run file behind."""
    return ["/bin/sh", "-c", _in_dir(cwd, cmd)]


def _run_shell_cmd(shell: str, arg_expr: str, value: str) -> str:
    # DISABLE_AUTO_UPDATE: as ade_basement._spawn, and not for the shell you get after the run
    body = f'trap : INT; eval "{arg_expr}"; exec env -u DISABLE_AUTO_UPDATE {shlex.quote(shell)} -l'
    if os.path.basename(shell) in NON_POSIX_SHELLS:
        return f"exec /bin/sh -c {shlex.quote(body)} greenlight {shlex.quote(value)}"
    return f"exec env DISABLE_AUTO_UPDATE=true {shlex.quote(shell)} -lic {shlex.quote(body)} greenlight {shlex.quote(value)}"


class TermBridge:
    """Multiplexes PTY streams and a StandbyPool over a single JSONL stdio transport."""

    def __init__(
        self,
        socket: str | None = None,
        in_fd: int | None = None,
        out_fd: int | None = None,
        wake_fd: int | None = None,
    ) -> None:
        self.env = build_env()
        self.socket = valid_socket(socket or os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight")
        self.env["GREENLIGHT_TMUX_SOCKET"] = self.socket
        ov = bins.configured("tmux")
        if ov:
            cand = ov if os.sep in ov else shutil.which(ov, path=self.env["PATH"]) or bins.find(ov)
            self.tmux_bin = cand if cand and bins.is_executable(cand) else None
        else:
            self.tmux_bin = shutil.which("tmux", path=self.env["PATH"])
        self.pool = StandbyPool(self.tmux_bin, self.socket, self.env)
        self.tmux_mark = DEFAULT_TMUX_MARK
        self.run_mark = DEFAULT_RUN_MARK
        self.fresh_mark = DEFAULT_FRESH_MARK
        self.in_fd = sys.stdin.fileno() if in_fd is None else in_fd
        self.out_fd = sys.stdout.fileno() if out_fd is None else out_fd
        self.wake_fd = wake_fd
        self.sel = selectors.DefaultSelector()
        self.panes: dict[str, PaneProc] = {}
        self._in_buf = bytearray()
        self._in_drop_until_nl = False
        self._out_buf = bytearray()
        self._out_registered = False
        self._paused_read = False
        self._reaping: list[tuple[PaneProc, float]] = []
        self._stop = False
        self._out_failed = False
        self._bg_wake_lock = threading.Lock()
        self._bg_wake_r: int | None = None
        self._bg_wake_w: int | None = None
        self._bg_jobs: queue.SimpleQueue[tuple[str, Any] | None] = queue.SimpleQueue()
        self._bg_results: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self._bg_thread: threading.Thread | None = None
        self._defer_flush = False

    def _update_pane_events(self, pane: PaneProc) -> None:
        if pane.master_fd < 0 or self.panes.get(pane.pane_id) is not pane:
            return
        events = (0 if self._paused_read or pane.paused else selectors.EVENT_READ) | (selectors.EVENT_WRITE if pane.write_buf else 0)
        with contextlib.suppress(KeyError, ValueError):
            try:
                self.sel.get_key(pane.master_fd)
                registered = True
            except KeyError:
                registered = False
            if events and registered:
                self.sel.modify(pane.master_fd, events, pane)
            elif events and not registered:
                self.sel.register(pane.master_fd, events, pane)
            elif not events and registered:
                self.sel.unregister(pane.master_fd)

    def _set_read_pause(self, pause: bool) -> None:
        if self._paused_read == pause:
            return
        self._paused_read = pause
        for pane in list(self.panes.values()):
            self._update_pane_events(pane)

    def _sync_out_registration(self) -> None:
        want = bool(self._out_buf) and not self._stop
        if want and not self._out_registered:
            with contextlib.suppress(KeyError, ValueError, OSError):
                self.sel.register(self.out_fd, selectors.EVENT_WRITE, "stdout")
                self._out_registered = True
        elif not want and self._out_registered:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(self.out_fd)
            self._out_registered = False

    def _flush_out(self, *, allow_stopped: bool = False) -> None:
        if self._out_buf and (allow_stopped or not self._stop) and not getattr(self, "_out_failed", False):
            written = 0
            mv = memoryview(self._out_buf)
            try:
                total = len(mv)
                while written < total and (allow_stopped or not self._stop):
                    try:
                        n = os.write(self.out_fd, mv[written:])
                        if n <= 0:
                            self._out_failed = True
                            self._stop = True
                            break
                        written += n
                    except BlockingIOError:
                        break
                    except OSError:
                        self._out_failed = True
                        self._stop = True
                        break
            finally:
                mv.release()
            if written:
                if written >= len(self._out_buf):
                    self._out_buf.clear()
                else:
                    del self._out_buf[:written]
        if len(self._out_buf) >= OUT_HIGH_WATER:
            self._set_read_pause(True)
        elif len(self._out_buf) <= OUT_LOW_WATER:
            self._set_read_pause(False)
        self._sync_out_registration()

    def send(self, obj: dict[str, Any]) -> None:
        if self._stop:
            return
        payload = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        self._out_buf.extend(payload)
        if not getattr(self, "_defer_flush", False) or len(self._out_buf) >= OUT_FLUSH_THRESHOLD:
            self._flush_out()

    def _emit_out(self, pane_id: str, data: bytes, mark: bool = False) -> None:
        if data:
            msg: dict[str, Any] = {"e": "out", "id": pane_id, "d": base64.b64encode(data).decode("ascii")}
            if mark:
                msg["mark"] = True
            self.send(msg)

    def _write_run_file(self, run: str) -> str | None:
        dirs: list[str] = []
        env_tmp = self.env.get("TMPDIR")
        if env_tmp:
            dirs.append(env_tmp)
        sys_tmp = tempfile.gettempdir()
        if sys_tmp not in dirs:
            dirs.append(sys_tmp)
        clean = sanitize_text(run)
        for tmp_dir in dirs:
            path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="greenlight-run.", dir=tmp_dir, delete=False
                ) as fh:
                    path = fh.name
                    os.chmod(path, 0o600)
                    fh.write(clean)
                return path
            except (OSError, UnicodeError):
                if path:
                    with contextlib.suppress(OSError):
                        os.unlink(path)
        return None

    def _build_launch_argv(
        self, session: str, cwd: str, run: str
    ) -> tuple[list[str], bool, list[bytes], str | None]:
        shell = default_shell(self.env)
        marks: list[bytes] = []
        if not self.tmux_bin:
            if run:
                marks.append(self.run_mark.encode("utf-8", errors="replace"))
                return ["/bin/sh", "-c", _run_shell_cmd(shell, "$1", run)], False, marks, None
            return [shell, "-l"], False, marks, None

        live = self.pool.has_session(session)
        fresh_mark = getattr(self, "fresh_mark", DEFAULT_FRESH_MARK)
        tmux_chunk = self.tmux_mark + ("" if live else fresh_mark)
        if not run and not live and self.pool.claim(cwd, session):
            marks.append(tmux_chunk.encode("utf-8", errors="replace"))
            return [self.tmux_bin, "-L", self.socket, "attach-session", "-t", f"={session}"], True, marks, None

        if why := ensure_server(self.socket, self.tmux_bin, self.env):  # a plain shell that says why, never a 2nd server
            # no marks: the page must not take it for tmux, nor a run as delivered
            return ["/bin/sh", "-c", 'printf "greenlight: %s\\n" "$1"; exec "$2" -l', "sh", why, shell], False, [], None
        run_cmd = ""
        tmp_file: str | None = None
        if run:
            tmp_file = None if live else self._write_run_file(run)
            marks.append(self.run_mark.encode("utf-8", errors="replace"))
            if not live and not tmp_file:
                return ["/bin/sh", "-c", _run_shell_cmd(shell, "$1", run)], False, marks, None
            run_cmd = _run_shell_cmd(
                shell,
                '$(command cat "$1" 2>/dev/null && command rm -f "$1")',
                tmp_file or "/dev/null/live",
            )

        marks.append(tmux_chunk.encode("utf-8", errors="replace"))
        base = [self.tmux_bin, "-L", self.socket, "-f", "/dev/null"]
        prefix_fn = getattr(self.pool, "ensure_opts_prefix", None)
        prefix = prefix_fn() if callable(prefix_fn) else ["start-server", *self.pool.opts_argv, ";"]
        argv = [
            *base, *prefix, "new-session", "-A", "-s", session, "-c", cwd.replace("#", "##"),  # a format: ade_basement._spawn
            "-e", f"GREENLIGHT_SESSION={session}", "-e", f"GREENLIGHT_TMUX_SOCKET={self.socket}",
        ]
        argv += _pane_argv(cwd, run_cmd or f"exec {shlex.quote(shell)} -l")  # -A onto a live session: tmux ignores it
        return argv, False, marks, tmp_file

    def _pane_env(self, session: str, argv: list[str]) -> dict[str, str]:
        env = dict(self.env)
        env["GREENLIGHT_TMUX_SOCKET"] = self.socket
        if not self.tmux_bin or not argv or argv[0] != self.tmux_bin:
            env["GREENLIGHT_SESSION"] = session
        return env

    def _spawn_pty(self, pane_id: str, session: str, cwd: str, cols: int, rows: int, argv: list[str]) -> PaneProc:
        master_fd, slave_fd = os.openpty()
        try:
            set_winsize(slave_fd, cols, rows)
            _set_nonblock(master_fd)
            proc = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=cwd,
                env=self._pane_env(session, argv),
                preexec_fn=_attach_ctty,
                close_fds=True,
            )
        except Exception:
            os.close(master_fd)
            raise
        finally:
            os.close(slave_fd)
        pane = PaneProc(pane_id, session, master_fd, proc)
        self.panes[pane_id] = pane
        if not self._paused_read:
            self.sel.register(master_fd, selectors.EVENT_READ, pane)
        return pane

    def _reap_exiting(self) -> None:
        if not self._reaping:
            return
        now = time.monotonic()
        still: list[tuple[PaneProc, float]] = []
        for pane, deadline in self._reaping:
            if pane.proc.poll() is not None:
                continue
            if now >= deadline:
                pane.kill_group()
            still.append((pane, deadline))
        self._reaping = still

    def _drop_pane(self, pane_id: str, emit_exit: bool = False) -> None:
        pane = self.panes.pop(pane_id, None)
        if not pane:
            return
        if pane.master_fd >= 0:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(pane.master_fd)
        pane.close_master()
        code = 0
        if emit_exit:
            try:
                rc = pane.proc.wait(timeout=0.15)
                code = rc if rc >= 0 else 128 + (-rc)
            except subprocess.TimeoutExpired:
                code = -1
        if pane.proc.poll() is None:
            pane.terminate_group()
            self._reaping.append((pane, time.monotonic() + 0.5))
        if emit_exit:
            self.send({"e": "exit", "id": pane_id, "code": code})

    def _pane_dir(self, msg: dict[str, Any]) -> str:
        """Warm and open in the same folder. Recheck at open in case the source moved or closed."""
        src = valid_session(msg.get("from"))
        live = self.pool.pane_cwd(src) if src and src != msg.get("session") else ""
        # tmux can briefly report no path while the shell starts. Don't displace the standby on that hint.
        if msg.get("op") == "warm" and src and not live and self.pool.warm_cwd:
            return self.pool.warm_cwd
        return resolve_cwd(live if live and os.path.isdir(live) else msg.get("cwd"))

    def _handle_open(self, msg: dict[str, Any]) -> None:
        pane_id = valid_pane_id(msg.get("id"))
        session = valid_session(msg.get("session"))
        if not pane_id or not session:
            return
        self.pool.wait_pending_kills(session=session, timeout=2.0)
        self._drop_pane(pane_id, emit_exit=False)
        cwd = self._pane_dir(msg)
        cols, rows = clamp_size(msg.get("cols"), msg.get("rows"))
        self.pool.set_size(cols, rows)
        run = sanitize_text(msg.get("run"))
        tmp_file: str | None = None
        try:
            argv, warm, marks, tmp_file = self._build_launch_argv(session, cwd, run)
            self._spawn_pty(pane_id, session, cwd, cols, rows, argv)
            for mark in marks:
                self._emit_out(pane_id, mark, mark=True)
            self.send({"e": "opened", "id": pane_id, "warm": warm})
            # Flush `opened` + marks before standby replenishment so the client never waits on `warm()`'s tmux calls.
            self._flush_out()
            # A background launch without a source must not displace the focused pane's standby.
            if not self._stop and not run and (not self.pool.warm_name or valid_session(msg.get("from"))):
                self.pool.warm(cwd, target_session=valid_session(msg.get("next_session")) or "")
        except (OSError, ValueError):
            if tmp_file:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_file)
            self.send({"e": "exit", "id": pane_id, "code": 127})

    def _handle_in(self, msg: dict[str, Any]) -> None:
        pane = self.panes.get(str(msg.get("id") or ""))
        raw = msg.get("d")
        if not pane or not isinstance(raw, str):
            return
        try:
            data = base64.b64decode(raw, validate=True)
        except ValueError:
            return
        if not data:
            return
        if len(data) > MAX_INPUT or len(pane.write_buf) + len(data) > MAX_WRITE_BUF:
            self.send({"e": "input_rejected", "id": pane.pane_id})
            return
        pane.write_buf.extend(data)
        self._flush_pane_write(pane)

    def _flush_pane_write(self, pane: PaneProc) -> None:
        if pane.master_fd < 0 or self.panes.get(pane.pane_id) is not pane:
            return
        if pane.write_buf:
            written = 0
            mv = memoryview(pane.write_buf)
            try:
                total = len(mv)
                while written < total:
                    try:
                        n = os.write(pane.master_fd, mv[written:])
                        if n > 0:
                            written += n
                        else:
                            break
                    except BlockingIOError:
                        break
                    except OSError:
                        mv.release()
                        self._drop_pane(pane.pane_id, emit_exit=True)
                        return
            finally:
                with contextlib.suppress(ValueError):
                    mv.release()
            if written:
                if written >= len(pane.write_buf):
                    pane.write_buf.clear()
                else:
                    del pane.write_buf[:written]
        self._update_pane_events(pane)

    def _handle_size(self, msg: dict[str, Any]) -> None:
        pane = self.panes.get(str(msg.get("id") or ""))
        if pane:
            cols, rows = clamp_size(msg.get("cols"), msg.get("rows"))
            self.pool.set_size(cols, rows)
            pane.resize(cols, rows)

    def _handle_pause(self, msg: dict[str, Any]) -> None:
        pane = self.panes.get(str(msg.get("id") or ""))
        if pane:
            pane.paused = msg.get("on") is True
            self._update_pane_events(pane)

    def _handle_close(self, msg: dict[str, Any]) -> None:
        pane_id = valid_pane_id(msg.get("id"))
        if pane_id:
            self._drop_pane(pane_id, emit_exit=False)
        session = valid_session(msg.get("session"))
        if msg.get("kill") and session:
            if getattr(self, "_bg_thread", None) is not None:
                self.pool.kill_session_async(session)
            else:
                self.pool.kill_session(session)

    def _handle_kill(self, msg: dict[str, Any]) -> None:
        session = valid_session(msg.get("session"))
        if session:
            if getattr(self, "_bg_thread", None) is not None:
                self.pool.kill_session_async(session)
            else:
                self.pool.kill_session(session)

    def _handle_config(self, msg: dict[str, Any]) -> None:
        raw_opts = msg.get("tmux_opts")
        raw_hooks = msg.get("hooks")
        opts = [sanitize_text(x) for x in raw_opts if isinstance(x, str)] if isinstance(raw_opts, list) else []
        hooks = [sanitize_text(x) for x in raw_hooks if isinstance(x, str)] if isinstance(raw_hooks, list) else []
        self.pool.set_opts(opts, hooks)
        tmux_mark = sanitize_text(msg.get("tmux_mark"))
        if tmux_mark:
            self.tmux_mark = tmux_mark
        run_mark = sanitize_text(msg.get("run_mark"))
        if run_mark:
            self.run_mark = run_mark
        fresh_mark = sanitize_text(msg.get("fresh_mark"))
        if fresh_mark:
            self.fresh_mark = fresh_mark

    def _handle_turn(self, msg: dict[str, Any]) -> None:
        req_id = sanitize_text(msg.get("id"))
        session = valid_session(msg.get("session"))
        if not req_id:
            return
        if not session:
            self.send({"e": "turn", "id": req_id, "result": {"error": "invalid_session"}})
        elif getattr(self, "_bg_thread", None) is not None:
            self._bg_jobs.put(("turn", (req_id, session)))
        else:
            self.send({"e": "turn", "id": req_id, "result": self._run_turn(session)})

    def _handle_metrics(self) -> None:
        if getattr(self, "_bg_thread", None) is not None:
            self._bg_jobs.put(("metrics", None))
        else:
            self.send({"e": "metrics", "metrics": host_metrics.collect()})

    def _handle_message(self, msg: dict[str, Any]) -> None:
        op = msg.get("op")
        if op == "open":
            self._handle_open(msg)
        elif op == "in":
            self._handle_in(msg)
        elif op == "size":
            self._handle_size(msg)
        elif op == "pause":
            self._handle_pause(msg)
        elif op == "close":
            self._handle_close(msg)
        elif op == "warm":
            self.pool.warm(self._pane_dir(msg), target_session=valid_session(msg.get("next_session")) or "")
        elif op == "turn":
            self._handle_turn(msg)
        elif op == "kill":
            self._handle_kill(msg)
        elif op == "config":
            self._handle_config(msg)
        elif op == "metrics":
            self._handle_metrics()
        elif op == "ping":
            self.pool.wait_pending_kills(timeout=2.0)
            self.send({"e": "pong"})

    def _read_stdin(self) -> None:
        try:
            chunk = os.read(self.in_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            self._stop = True
            return
        if not chunk:
            self._stop = True
            return
        self._in_buf.extend(chunk)
        pos = 0
        buf_len = len(self._in_buf)
        while not self._stop:
            nl = self._in_buf.find(b"\n", pos)
            if nl < 0:
                if buf_len - pos > MAX_IN_BUF:
                    pos = buf_len
                    self._in_drop_until_nl = True
                break
            raw_line = bytes(self._in_buf[pos:nl])
            pos = nl + 1
            if self._in_drop_until_nl:
                self._in_drop_until_nl = False
                continue
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                try:
                    self._handle_message(obj)
                except Exception as exc:
                    diag.event("bridge_err", **diag.failure(exc))
        if pos:
            if pos >= len(self._in_buf):
                self._in_buf.clear()
            else:
                del self._in_buf[:pos]

    def _read_pane(self, pane: PaneProc) -> None:
        if pane.master_fd < 0 or self.panes.get(pane.pane_id) is not pane:
            return
        chunks: list[bytes] = []
        total = 0
        eof = False
        while total < OUT_COALESCE_CAP:
            try:
                chunk = os.read(pane.master_fd, min(65536, OUT_COALESCE_CAP - total))
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EINTR, errno.EAGAIN):
                    break
                eof = True
                break
            if not chunk:
                eof = True
                break
            chunks.append(chunk)
            total += len(chunk)
        if chunks:
            self._emit_out(pane.pane_id, chunks[0] if len(chunks) == 1 else b"".join(chunks))
        if eof:
            self._drop_pane(pane.pane_id, emit_exit=True)

    @staticmethod
    def _run_turn(session: str) -> dict[str, Any]:
        try:
            dash_mod = sys.modules.get("dash")
            if dash_mod is not None and hasattr(dash_mod, "turn"):
                return {"session": session, **dash_mod.turn(session)}
            from dash_rpc.turn import turn  # noqa: PLC0415

            return {"session": session, **turn(session)}
        except Exception as exc:  # noqa: BLE001
            return {"session": session, "error": str(exc)[:200]}

    def _wake_bg(self) -> None:
        with self._bg_wake_lock:
            if self._bg_wake_w is not None:
                with contextlib.suppress(OSError):
                    os.write(self._bg_wake_w, b"1")

    def _bg_worker(self) -> None:
        while True:
            job = self._bg_jobs.get()
            if job is None:
                return
            kind, arg = job
            try:
                if kind == "metrics":
                    self._bg_results.put({"e": "metrics", "metrics": host_metrics.collect()})
                    self._wake_bg()
                elif kind == "turn":
                    req_id, session = arg
                    self._bg_results.put({"e": "turn", "id": req_id, "result": self._run_turn(session)})
                    self._wake_bg()
                elif kind == "sweep":
                    tmux_bin, sock, env_copy = arg
                    _sweep_stale_sessions(tmux_bin, sock, env_copy)
            except Exception as exc:  # noqa: BLE001 - background worker must never crash bridge
                diag.event("bridge_err", **diag.failure(exc))

    def _start_bg(self) -> None:
        try:
            r_fd, w_fd = os.pipe()
            _set_nonblock(r_fd)
            _set_nonblock(w_fd)
            self._bg_wake_r, self._bg_wake_w = r_fd, w_fd
            self.sel.register(r_fd, selectors.EVENT_READ, "bg_wake")
            self._bg_thread = threading.Thread(target=self._bg_worker, name="term-bridge-bg", daemon=True)
            self._bg_thread.start()
        except OSError:
            self._bg_thread = None

    def _drain_bg(self) -> None:
        if self._bg_wake_r is not None:
            with contextlib.suppress(OSError):
                os.read(self._bg_wake_r, 256)
        while not self._stop:
            try:
                msg = self._bg_results.get_nowait()
            except queue.Empty:
                break
            self.send(msg)

    def _drain_wake(self) -> None:
        if self.wake_fd is None:
            return
        with contextlib.suppress(OSError):
            os.read(self.wake_fd, 256)

    def _dispatch_event(self, key: selectors.SelectorKey, mask: int) -> None:
        data = key.data
        if data == "stdin":
            self._read_stdin()
        elif data == "stdout":
            self._flush_out()
        elif data == "wake":
            self._drain_wake()
        elif data == "bg_wake":
            self._drain_bg()
        elif isinstance(data, PaneProc):
            if self.panes.get(data.pane_id) is not data:
                return
            if mask & selectors.EVENT_READ:
                self._read_pane(data)
            if (mask & selectors.EVENT_WRITE) and self.panes.get(data.pane_id) is data:
                self._flush_pane_write(data)

    def _select_timeout(self) -> float | None:
        if self._reaping:
            return 0.1
        if self.pool.has_pending_work():
            return 0.5
        return None

    def _event_priority(self, item: tuple[selectors.SelectorKey, int]) -> int:
        data = item[0].data
        if data == "stdout":
            return 0
        if data in ("wake", "bg_wake"):
            return 1
        if data == "stdin":
            return 2
        return 3

    def run(self) -> int:
        _set_nonblock(self.in_fd)
        _set_nonblock(self.out_fd)
        self.sel.register(self.in_fd, selectors.EVENT_READ, "stdin")
        if self.wake_fd is not None:
            _set_nonblock(self.wake_fd)
            self.sel.register(self.wake_fd, selectors.EVENT_READ, "wake")
        try:
            self._start_bg()
            self.send({"e": "ready", "v": 1, "tmux": bool(self.tmux_bin), "max_input": MAX_INPUT})
            if self._bg_thread is not None:
                self._bg_jobs.put(("sweep", (self.tmux_bin, self.socket, dict(self.env))))
            else:
                self.pool.sweep_stale()
            while not self._stop:
                ready = self.sel.select(timeout=self._select_timeout())
                if len(ready) > 1:
                    ready.sort(key=self._event_priority)
                self._defer_flush = True
                try:
                    for key, mask in ready:
                        self._dispatch_event(key, mask)
                        if self._stop:
                            break
                finally:
                    self._defer_flush = False
                if self._out_buf and not self._out_failed:
                    self._flush_out(allow_stopped=True)
                self.pool.tick()
                self._reap_exiting()
        finally:
            if self._out_buf and not self._out_failed:
                self._flush_out(allow_stopped=True)
            self.shutdown()
        return 0

    def shutdown(self) -> None:
        if self._bg_thread is not None:
            self._bg_jobs.put(None)
            self._bg_thread.join(timeout=1.0)
            self._bg_thread = None
        if self._bg_wake_r is not None:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(self._bg_wake_r)
        with self._bg_wake_lock:
            wake_w = self._bg_wake_w
            self._bg_wake_w = None
        wake_r = self._bg_wake_r
        self._bg_wake_r = None
        for fd in (wake_r, wake_w):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        for pane_id in list(self.panes):
            pane = self.panes.pop(pane_id, None)
            if not pane:
                continue
            if pane.master_fd >= 0:
                with contextlib.suppress(KeyError, ValueError):
                    self.sel.unregister(pane.master_fd)
            pane.stop()
        for pane, _ in self._reaping:
            pane.stop()
        self._reaping.clear()
        if self._out_registered:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(self.out_fd)
            self._out_registered = False
        with contextlib.suppress(KeyError, ValueError):
            self.sel.unregister(self.in_fd)
        if self.wake_fd is not None:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(self.wake_fd)
        self.sel.close()
        self.pool.cleanup()


def main() -> int:
    diag.install("term_bridge")
    wake_r, wake_w = os.pipe()
    _set_nonblock(wake_r)
    _set_nonblock(wake_w)
    prev_wake = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    bridge = TermBridge(wake_fd=wake_r)

    def _on_sig(_signum: int, _frame: Any) -> None:
        bridge._stop = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    try:
        return bridge.run()
    finally:
        signal.set_wakeup_fd(prev_wake)
        for fd in (wake_r, wake_w):
            with contextlib.suppress(OSError):
                os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
