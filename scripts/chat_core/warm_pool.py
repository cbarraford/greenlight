"""Persistent warm harness stream worker for Chief (`claude` and `agy`).

Holds a single live `--input-format stream-json --output-format stream-json` child process
per `CHAT_DIR` behind a private `0600` Unix domain socket so consecutive turns skip CLI
bootstrap and `--resume` session reload (~350-450 ms on Claude, ~1.2-4.2 s on Agy).
"""
from __future__ import annotations

from collections.abc import Callable
import codecs
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

IDLE_TIMEOUT = 600.0
CONNECT_TIMEOUT = 1.5
MAX_REQ_BYTES = 16 << 20
WARM_ENGINES = frozenset({"claude", "agy"})
_KEY_SKIP_FLAGS = frozenset({"--resume", "--conversation", "-r", "--system-prompt-snapshot"})
_CHILD_STRIP_ENV = frozenset({"GREENLIGHT_REQUEST", "GREENLIGHT_RUN", "GREENLIGHT_REQUEST_FILE"})
# Intentionally omits SSH_AUTH_SOCK: a new forwarded agent socket path must respawn the child
# so tools inside Chief do not inherit a dead socket.
_KEY_SKIP_ENV = _CHILD_STRIP_ENV | frozenset({
    "SSH_CONNECTION",
    "SSH_CLIENT",
    "SSH_TTY",
    "SHLVL",
    "_",
    "XDG_SESSION_ID",
    "MOTD_SHOWN",
})


def request_path(chat_dir: str) -> str:
    """Return the per-turn request file path read by `greenlight.create_refused`."""
    return os.path.join(os.path.abspath(chat_dir), ".warm_request")


def drain_stderr(
    stream: Any,
    buf: list[str],
    *,
    limit: int = 65536,
    abort_re: re.Pattern[str] | None = None,
    on_abort: Callable[[], None] | None = None,
) -> None:
    """Drain `stream` in available chunks (without waiting for LF or EOF) and trigger `on_abort` on `abort_re`."""
    if not stream:
        return
    total = 0
    aborted = False
    tail = ""

    def _consume(chunk: str) -> None:
        nonlocal total, aborted, tail
        if not chunk:
            return
        if total < limit:
            buf.append(chunk[:limit - total])
        total += len(chunk)
        if abort_re is not None and not aborted:
            window = tail + chunk
            if m := abort_re.search(window):
                aborted = True
                if total > limit:
                    buf.append(f"\n{m.group(0)}")
                if on_abort is not None:
                    on_abort()
            tail = window[-256:]

    raw = getattr(stream, "buffer", None)
    try:
        if raw is not None:
            read_bytes = getattr(raw, "read1", None) or raw.read
            dec = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True)
            while data := read_bytes(4096):
                _consume(dec.decode(data))
            _consume(dec.decode(b"", final=True))
        else:
            while chunk := stream.read(4096):
                _consume(chunk)
    except (OSError, ValueError):
        pass


def _private_tmp_sock_dir() -> str:
    uid = os.getuid()
    d = os.path.join(tempfile.gettempdir(), f"gl-warm-{uid}")
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise PermissionError(f"unsafe warm socket dir: {d}")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def sock_path(chat_dir: str) -> str:
    """Return a <=100-byte Unix socket path for `chat_dir`."""
    direct = os.path.join(chat_dir, "warm.sock")
    if len(direct.encode("utf-8")) <= 98:
        return direct
    digest = hashlib.sha256(os.path.realpath(chat_dir).encode("utf-8")).hexdigest()[:16]
    return os.path.join(_private_tmp_sock_dir(), f"{digest}.sock")


def enabled() -> bool:
    return os.environ.get("GREENLIGHT_WARM_CHIEF") != "0"


def _extract_sid(engine: str, obj: dict[str, Any]) -> str | None:
    if engine == "claude":
        sid = obj.get("session_id")
        return sid if isinstance(sid, str) and sid else None
    if engine == "agy":
        for key in ("conversation_id", "session_id"):
            val = obj.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _is_turn_done(engine: str, obj: dict[str, Any]) -> bool:
    if engine == "claude":
        return obj.get("type") == "result"
    if engine == "agy":
        return obj.get("event") == "result"
    return False


def format_warm_cmd(engine: str, cmd: list[str], text: str) -> tuple[list[str], str]:
    """Ensure `cmd` uses `--input-format stream-json` and `text` is a single NDJSON user line."""
    out_cmd = list(cmd)
    payload = text
    if engine == "claude":
        if "--input-format" not in out_cmd:
            idx = out_cmd.index("--output-format") if "--output-format" in out_cmd else len(out_cmd)
            out_cmd[idx:idx] = ["--input-format", "stream-json"]
        stripped = text.strip()
        already_json = stripped.startswith("{") and '"type"' in stripped and '"user"' in stripped
        if not already_json:
            payload = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
    if not payload.endswith("\n"):
        payload += "\n"
    return out_cmd, payload


def warm_key(engine: str, cmd: list[str], env_subset: dict[str, str]) -> str:
    """Stable key ignoring resume/snapshot flags and per-turn env so turn 2 matches the warm child."""
    filtered: list[str] = []
    skip = False
    for tok in cmd:
        if skip:
            skip = False
            continue
        if tok in _KEY_SKIP_FLAGS:
            skip = True
            continue
        filtered.append(tok)
    stable_env = sorted((k, v) for k, v in env_subset.items() if k not in _KEY_SKIP_ENV)
    blob = json.dumps([engine, filtered, stable_env], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read_req(conn: socket.socket, limit: int = MAX_REQ_BYTES) -> tuple[dict[str, Any] | None, bool]:
    """Read one NDJSON request line from `conn`. Returns `(req_or_None, too_large)`."""
    raw = b""
    while b"\n" not in raw and len(raw) < limit:
        chunk = conn.recv(65536)
        if not chunk:
            break
        raw += chunk
    if b"\n" not in raw and len(raw) >= limit:
        return None, True
    line = raw.split(b"\n", 1)[0]
    req = json.loads(line.decode("utf-8"))
    return (req if isinstance(req, dict) else None), False


class _WarmWorker:
    """Single-child warm stream daemon serving one `CHAT_DIR`."""

    def __init__(self, chat_dir: str) -> None:
        self.chat_dir = chat_dir
        self.proc: subprocess.Popen[str] | None = None
        self.key: str = ""
        self.engine: str = ""
        self.sid: str | None = None
        self.stderr_tail: list[str] = []
        self._stderr_thread: threading.Thread | None = None
        self._pending: bytes = b""
        self._bg_tasks: set[str] = set()
        self._denied = False  # agy repeats a denial in every later result of the same process

    def _write_request(self, text: str) -> None:
        path = request_path(self.chat_dir)
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, text.encode("utf-8", "replace"))
        finally:
            os.close(fd)
        os.replace(tmp, path)

    def _clear_request(self) -> None:
        with contextlib.suppress(OSError):
            os.unlink(request_path(self.chat_dir))

    def kill_child(self) -> None:
        p, t = self.proc, self._stderr_thread
        self.proc, self.key, self.engine, self.sid, self.stderr_tail, self._stderr_thread = None, "", "", None, [], None
        self._pending = b""
        self._bg_tasks.clear()
        self._denied = False
        if p is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(p.pid, signal.SIGTERM)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                p.wait(timeout=1.0)
            if p.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(p.pid, signal.SIGKILL)
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    p.wait(timeout=0.5)
            if t is not None:
                t.join(timeout=0.3)
            for s in (p.stdin, p.stdout, p.stderr):
                with contextlib.suppress(OSError, ValueError):
                    if s:
                        s.close()
        self._clear_request()

    def _drain_stderr(
        self, p: subprocess.Popen[str], buf: list[str], abort_re: re.Pattern[str] | None = None,
    ) -> None:
        def _abort() -> None:
            if p.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(p.pid, signal.SIGKILL)

        drain_stderr(p.stderr, buf, limit=16384, abort_re=abort_re, on_abort=_abort if abort_re is not None else None)

    def stdout_fd(self) -> int | None:
        p = self.proc
        if p is None or p.stdout is None:
            return None
        try:
            return p.stdout.fileno()
        except (ValueError, OSError):
            return None

    def _stdout_dirty(self) -> bool:
        """True when unread or buffered bytes sit on the child's stdout between turns."""
        if self._pending:
            return True
        fd = self.stdout_fd()
        if fd is None:
            return False
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            return True
        return bool(ready)

    def _ensure_child(self, req: dict[str, Any]) -> bool:
        engine = str(req.get("engine") or "")
        key = str(req.get("key") or "")
        want_sid = req.get("sid")
        reusable = (
            self.proc is not None
            and self.proc.poll() is None
            and self.key == key
            and self.engine == engine
            and isinstance(want_sid, str)
            and bool(want_sid)
            and want_sid == self.sid
            and not self._bg_tasks
            and not self._denied
            and not self._stdout_dirty()
        )
        if reusable:
            return True
        self.kill_child()
        cmd = req.get("cmd")
        if not isinstance(cmd, list) or not cmd:
            return False
        extra_env = req.get("env")
        if isinstance(extra_env, dict) and extra_env:
            env = {str(k): str(v) for k, v in extra_env.items() if str(k) not in _CHILD_STRIP_ENV}
        else:
            env = {k: v for k, v in os.environ.items() if k not in _CHILD_STRIP_ENV}
        env["GREENLIGHT_REQUEST_FILE"] = request_path(self.chat_dir)
        try:
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(req.get("cwd") or self.chat_dir),
                env=env,
                start_new_session=True,
            )
        except OSError:
            return False
        abort_re: re.Pattern[str] | None = None
        if isinstance(raw_re := req.get("abort_stderr_re"), str) and raw_re:
            with contextlib.suppress(re.error):
                abort_re = re.compile(raw_re, re.I)
        buf: list[str] = []
        t = threading.Thread(target=self._drain_stderr, args=(p, buf, abort_re), daemon=True)
        t.start()
        self.proc, self.key, self.engine, self.sid, self.stderr_tail, self._stderr_thread = (
            p, key, engine, want_sid if isinstance(want_sid, str) else None, buf, t,
        )
        return True

    def _handle_control_mid_turn(self, srv: socket.socket) -> bool:
        """Service a reset/busy control connection while a turn is active; True means abort turn."""
        try:
            ctrl, _ = srv.accept()
        except OSError:
            return False
        with ctrl:
            ctrl.settimeout(0.2)
            try:
                req, too_large = _read_req(ctrl, limit=65536)
            except (OSError, ValueError):
                return False
            if too_large:
                with contextlib.suppress(OSError):
                    ctrl.sendall(b'{"_warm_err":"busy"}\n')
                return False
            if not req:
                return False
            op = req.get("op")
            if op == "reset":
                self.kill_child()
                with contextlib.suppress(OSError):
                    ctrl.sendall(b'{"ok":true}\n')
                return True
            if op == "turn":
                with contextlib.suppress(OSError):
                    ctrl.sendall(b'{"_warm_err":"busy"}\n')
        return False

    def _track_bg_tasks(self, obj: dict[str, Any]) -> None:
        if self.engine != "claude" or obj.get("type") != "system":
            return
        sub = obj.get("subtype")
        if sub == "task_started" and obj.get("task_id"):
            self._bg_tasks.add(str(obj["task_id"]))
        elif sub == "task_notification" and obj.get("task_id"):
            self._bg_tasks.discard(str(obj["task_id"]))
        elif sub == "background_tasks_changed" and isinstance(obj.get("tasks"), list):
            self._bg_tasks = {
                str(x["task_id"]) for x in obj["tasks"] if isinstance(x, dict) and x.get("task_id")
            }

    def _forward_line(self, conn: socket.socket, line: bytes) -> bool:
        conn.sendall(line)
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return False
        if isinstance(obj, dict):
            self._track_bg_tasks(obj)
            if new_sid := _extract_sid(self.engine, obj):
                self.sid = new_sid
            if _is_turn_done(self.engine, obj):
                result = obj.get("result")
                self._denied = self.engine == "agy" and isinstance(result, dict) and bool(result.get("denied_actions"))
                return True
        return False

    def _finish_eof(self, conn: socket.socket, p: subprocess.Popen[str]) -> None:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            p.wait(timeout=2.0)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.5)
        rc = p.returncode if p.returncode is not None else 1
        err_text = "".join(self.stderr_tail).strip()
        self.kill_child()
        with contextlib.suppress(OSError):
            conn.sendall((json.dumps({"_warm_eof": True, "rc": rc, "stderr": err_text}) + "\n").encode("utf-8"))

    def _drain_bg_turn(
        self,
        conn: socket.socket,
        p: subprocess.Popen[str],
        srv: socket.socket | None,
        wake_fd: int | None,
    ) -> None:
        """Close stdin and drain stdout until a child with active background tasks exits cleanly.

        Keeps background commands alive (matching cold mode) without forwarding post-result
        output to the client or leaving unread bytes for a later turn.
        """
        assert p.stdout is not None
        self._pending = b""
        if p.stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                p.stdin.close()
        stdout_fd = p.stdout.fileno()
        watch: list[Any] = [x for x in (stdout_fd, conn, srv, wake_fd) if x is not None]
        try:
            while True:
                ready, _, _ = select.select(watch, [], [], 1.0)
                if (wake_fd is not None and wake_fd in ready) or (
                    srv is not None and srv in ready and self._handle_control_mid_turn(srv)
                ):
                    return
                if conn in ready and not conn.recv(4096):
                    return
                if stdout_fd not in ready:
                    if p.poll() is not None:
                        return
                    continue
                chunk = os.read(stdout_fd, 65536)
                if not chunk:
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        p.wait(timeout=2.0)
                    return
        finally:
            self.kill_child()

    def _stream_turn(
        self,
        conn: socket.socket,
        p: subprocess.Popen[str],
        srv: socket.socket | None,
        wake_fd: int | None,
    ) -> None:
        assert p.stdout is not None
        stdout_fd = p.stdout.fileno()
        watch: list[Any] = [x for x in (stdout_fd, conn, srv, wake_fd) if x is not None]
        while True:
            ready, _, _ = select.select(watch, [], [], 1.0)
            if (wake_fd is not None and wake_fd in ready) or (
                srv is not None and srv in ready and self._handle_control_mid_turn(srv)
            ):
                self.kill_child()
                with contextlib.suppress(OSError):
                    conn.sendall(b'{"_warm_eof":true,"rc":-15,"stderr":""}\n')
                return
            if conn in ready and not conn.recv(1, socket.MSG_PEEK):
                self.kill_child()
                return
            if stdout_fd not in ready:
                continue
            chunk = os.read(stdout_fd, 65536)
            if not chunk:
                if self._pending:
                    tail = self._pending
                    self._pending = b""
                    if self._forward_line(conn, tail + b"\n"):
                        if self._bg_tasks:
                            self.kill_child()
                        return
                self._finish_eof(conn, p)
                return
            self._pending += chunk
            while b"\n" in self._pending:
                line, self._pending = self._pending.split(b"\n", 1)
                if self._forward_line(conn, line + b"\n"):
                    if self._bg_tasks:
                        self._drain_bg_turn(conn, p, srv, wake_fd)
                    return

    def handle_turn(
        self,
        conn: socket.socket,
        req: dict[str, Any],
        srv: socket.socket | None = None,
        wake_fd: int | None = None,
    ) -> None:
        if not self._ensure_child(req):
            conn.sendall(b'{"_warm_err":"spawn_failed"}\n')
            return
        p = self.proc
        assert p is not None and p.stdin is not None and p.stdout is not None
        payload = str(req.get("payload") or "")
        try:
            self._write_request(str(req.get("request") or ""))
            if req.get("emit_pid"):
                conn.sendall((json.dumps({"_warm_pid": p.pid}) + "\n").encode("utf-8"))
        except OSError:
            self.kill_child()
            return
        try:
            p.stdin.write(payload)
            p.stdin.flush()
        except OSError:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.5)
            if self.stderr_tail:
                self._finish_eof(conn, p)
                return
            self.kill_child()
            with contextlib.suppress(OSError):
                conn.sendall(b'{"_warm_err":"stdin_closed"}\n')
            return
        try:
            self._stream_turn(conn, p, srv, wake_fd)
        except OSError:
            self.kill_child()


def _acquire_daemon_lock(chat_dir: str) -> int | None:
    os.makedirs(chat_dir, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(chat_dir, ".warm.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _serve_loop(srv: socket.socket, wake_r: int, worker: _WarmWorker) -> None:
    last_active = time.monotonic()
    while True:
        if worker._pending or worker._bg_tasks:
            worker.kill_child()
        remaining = max(0.0, IDLE_TIMEOUT - (time.monotonic() - last_active))
        watch: list[Any] = [srv, wake_r]
        child_fd = worker.stdout_fd()
        if child_fd is not None:
            watch.append(child_fd)
        ready, _, _ = select.select(watch, [], [], remaining)
        if not ready or wake_r in ready:
            break
        if child_fd is not None and child_fd in ready:
            # Child exited or emitted unsolicited output between turns (e.g. a background
            # task completing); drop it so late turns can never shift future replies.
            worker.kill_child()
        if srv not in ready:
            continue
        try:
            conn, _ = srv.accept()
        except OSError:
            continue
        with conn:
            _handle_conn(conn, worker, srv, wake_fd=wake_r)
        last_active = time.monotonic()


def serve_forever(chat_dir: str) -> int:
    """Run the warm worker Unix-socket server until idle timeout or SIGTERM."""
    lock_fd = _acquire_daemon_lock(chat_dir)
    if lock_fd is None:
        return 0  # another live warm daemon already owns this chat_dir
    sp: str | None = None
    srv: socket.socket | None = None
    worker = _WarmWorker(chat_dir)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    # The byte comes from the signal itself, not from a Python handler: one that lands just before select() starts
    # would run its handler only after select() returned, up to IDLE_TIMEOUT later.
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGTERM, lambda _sig, _frame: None)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        sp = sock_path(chat_dir)
        with contextlib.suppress(OSError):
            os.unlink(sp)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            srv.bind(sp)
            with contextlib.suppress(OSError):
                os.chmod(sp, 0o600)
            srv.listen(4)
        finally:
            os.umask(old_umask)
        _serve_loop(srv, wake_r, worker)
    finally:
        worker.kill_child()
        if srv is not None:
            srv.close()
        if sp is not None:
            with contextlib.suppress(OSError):
                os.unlink(sp)
        signal.set_wakeup_fd(-1)
        for fd in (wake_r, wake_w):
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    return 0


def _handle_conn(
    conn: socket.socket,
    worker: _WarmWorker,
    srv: socket.socket | None = None,
    wake_fd: int | None = None,
) -> None:
    try:
        req, too_large = _read_req(conn)
    except (OSError, ValueError):
        return
    if too_large:
        with contextlib.suppress(OSError):
            conn.sendall(b'{"_warm_err":"request_too_large"}\n')
        return
    if not req:
        return
    if req.get("op") == "reset":
        worker.kill_child()
        with contextlib.suppress(OSError):
            conn.sendall(b'{"ok":true}\n')
        return
    if req.get("op") == "turn":
        worker.handle_turn(conn, req, srv, wake_fd=wake_fd)


def _connect(chat_dir: str, timeout: float = 0.2) -> socket.socket | None:
    try:
        sp = sock_path(chat_dir)
        st = os.lstat(sp)
    except (OSError, PermissionError):
        return None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sp)
        return s
    except OSError:
        s.close()
        return None


def ensure_worker(chat_dir: str, chat_script: str) -> socket.socket | None:
    """Connect to the warm worker, starting it detached if not running."""
    if s := _connect(chat_dir):
        return s
    try:
        subprocess.Popen(
            [sys.executable, chat_script, "_warm", chat_dir],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=chat_dir,
            start_new_session=True,
        )
    except OSError:
        return None
    deadline = time.monotonic() + CONNECT_TIMEOUT
    while time.monotonic() < deadline:
        if s := _connect(chat_dir, timeout=0.15):
            return s
        time.sleep(0.015)
    return None


def reset(chat_dir: str) -> None:
    """Kill any warm child held for `chat_dir` (called on `chat.py stop` and `chat.py new`)."""
    s = _connect(chat_dir, timeout=0.5)
    if s is None:
        return
    with s, contextlib.suppress(OSError):
        s.sendall(b'{"op":"reset"}\n')
        s.recv(64)


class WarmStreamProc:
    """Minimal Popen-compatible facade over a warm-worker turn socket."""

    def __init__(self, conn: socket.socket) -> None:
        self._conn = conn
        self.stdout = conn.makefile("r", encoding="utf-8", errors="replace")
        self.stdin = None
        self.stderr = None
        self.pid = os.getpid()
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 1 if self.returncode is None else self.returncode

    def abort(self) -> None:
        """Unblock a thread/signal-interrupted reader on `stdout` without touching BufferedReader.close()."""
        with contextlib.suppress(OSError):
            self._conn.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self.stdout.close()
        with contextlib.suppress(OSError):
            self._conn.close()


def start_warm_turn(
    chat_dir: str,
    chat_script: str,
    engine: str,
    cmd: list[str],
    text: str,
    *,
    sid: str | None = None,
    env: dict[str, str] | None = None,
    emit_pid: bool = False,
    abort_stderr_pattern: str | None = None,
) -> WarmStreamProc | None:
    """Submit a turn to the warm worker; returns None to fall back to cold Popen."""
    if engine not in WARM_ENGINES or not enabled():
        return None
    s = ensure_worker(chat_dir, chat_script)
    if s is None:
        return None
    wcmd, payload = format_warm_cmd(engine, cmd, text)
    env_sub = dict(env) if env is not None else dict(os.environ)
    request_text = env_sub.get("GREENLIGHT_REQUEST", "")
    child_env = {k: v for k, v in env_sub.items() if k not in _CHILD_STRIP_ENV}
    req = {
        "op": "turn",
        "engine": engine,
        "key": warm_key(engine, wcmd, child_env),
        "sid": sid,
        "cmd": wcmd,
        "env": child_env,
        "cwd": chat_dir,
        "payload": payload,
        "request": request_text,
        "emit_pid": emit_pid,
        **({"abort_stderr_re": abort_stderr_pattern} if abort_stderr_pattern else {}),
    }
    try:
        s.settimeout(None)
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
    except OSError:
        s.close()
        return None
    return WarmStreamProc(s)
