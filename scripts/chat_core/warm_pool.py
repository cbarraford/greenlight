"""Persistent warm harness stream worker for Chief (`claude` and `agy`).

Holds a single live `--input-format stream-json --output-format stream-json` child process
per `CHAT_DIR` behind a private `0600` Unix domain socket so consecutive turns skip CLI
bootstrap and `--resume` session reload (~350-450 ms on Claude, ~1.2-4.2 s on Agy).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

IDLE_TIMEOUT = 600.0
CONNECT_TIMEOUT = 1.5
WARM_ENGINES = frozenset({"claude", "agy"})


def sock_path(chat_dir: str) -> str:
    """Return a <=100-byte Unix socket path for `chat_dir`."""
    direct = os.path.join(chat_dir, "warm.sock")
    if len(direct.encode("utf-8")) <= 98:
        return direct
    digest = hashlib.sha256(os.path.realpath(chat_dir).encode("utf-8")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"gl-warm-{digest}.sock")


def enabled() -> bool:
    flag = os.environ.get("GREENLIGHT_WARM_CHIEF")
    if flag == "0":
        return False
    if flag == "1":
        return True
    return not os.environ.get("PYTEST_CURRENT_TEST")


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
    """Stable key ignoring `--resume`/`--conversation` so turn 2 matches the warm child."""
    filtered: list[str] = []
    skip = False
    for tok in cmd:
        if skip:
            skip = False
            continue
        if tok in ("--resume", "--conversation", "-r"):
            skip = True
            continue
        filtered.append(tok)
    blob = json.dumps([engine, filtered, sorted(env_subset.items())], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class _WarmWorker:
    """Single-child warm stream daemon serving one `CHAT_DIR`."""

    def __init__(self, chat_dir: str) -> None:
        self.chat_dir = chat_dir
        self.proc: subprocess.Popen[str] | None = None
        self.key: str = ""
        self.engine: str = ""
        self.sid: str | None = None
        self.stderr_tail: list[str] = []

    def kill_child(self) -> None:
        p = self.proc
        self.proc, self.key, self.engine, self.sid, self.stderr_tail = None, "", "", None, []
        if p is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(p.pid, signal.SIGTERM)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            p.wait(timeout=1.0)
        if p.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(p.pid, signal.SIGKILL)
        for s in (p.stdin, p.stdout, p.stderr):
            with contextlib.suppress(OSError, ValueError):
                if s:
                    s.close()

    def _drain_stderr(self, p: subprocess.Popen[str], buf: list[str]) -> None:
        if not p.stderr:
            return
        total = 0
        try:
            while chunk := p.stderr.read(4096):
                if total < 16384:
                    buf.append(chunk[:16384 - total])
                    total += len(chunk)
        except (OSError, ValueError):
            pass

    def _ensure_child(self, req: dict[str, Any]) -> bool:
        engine = str(req.get("engine") or "")
        key = str(req.get("key") or "")
        want_sid = req.get("sid")
        reusable = (
            self.proc is not None
            and self.proc.poll() is None
            and self.key == key
            and self.engine == engine
            and (not want_sid or want_sid == self.sid)
        )
        if reusable:
            return True
        self.kill_child()
        cmd = req.get("cmd")
        if not isinstance(cmd, list) or not cmd:
            return False
        env = dict(os.environ)
        extra_env = req.get("env")
        if isinstance(extra_env, dict):
            env.update({str(k): str(v) for k, v in extra_env.items()})
        try:
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=str(req.get("cwd") or self.chat_dir),
                env=env,
                start_new_session=True,
            )
        except OSError:
            return False
        buf: list[str] = []
        threading.Thread(target=self._drain_stderr, args=(p, buf), daemon=True).start()
        self.proc, self.key, self.engine, self.sid, self.stderr_tail = p, key, engine, want_sid, buf
        return True

    def handle_turn(self, conn: socket.socket, req: dict[str, Any]) -> None:
        if not self._ensure_child(req):
            conn.sendall(b'{"_warm_err":"spawn_failed"}\n')
            return
        p = self.proc
        assert p is not None and p.stdin is not None and p.stdout is not None
        payload = str(req.get("payload") or "")
        try:
            p.stdin.write(payload)
            p.stdin.flush()
        except OSError:
            self.kill_child()
            conn.sendall(b'{"_warm_err":"stdin_closed"}\n')
            return
        try:
            for line in p.stdout:
                conn.sendall(line.encode("utf-8", "replace"))
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    if new_sid := _extract_sid(self.engine, obj):
                        self.sid = new_sid
                    if _is_turn_done(self.engine, obj):
                        return
        except OSError:
            self.kill_child()
            return
        # Child hit EOF before emitting a terminal result event.
        err_text = "".join(self.stderr_tail).strip()
        rc = p.poll()
        self.kill_child()
        with contextlib.suppress(OSError):
            conn.sendall((json.dumps({"_warm_eof": True, "rc": rc, "stderr": err_text}) + "\n").encode("utf-8"))


def serve_forever(chat_dir: str) -> int:
    """Run the warm worker Unix-socket server until idle timeout or SIGTERM."""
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
    worker = _WarmWorker(chat_dir)
    stop = False

    def _on_term(_sig: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        while not stop:
            ready, _, _ = select.select([srv], [], [], IDLE_TIMEOUT)
            if not ready:
                break
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            with conn:
                _handle_conn(conn, worker)
    finally:
        worker.kill_child()
        srv.close()
        with contextlib.suppress(OSError):
            os.unlink(sp)
    return 0


def _handle_conn(conn: socket.socket, worker: _WarmWorker) -> None:
    try:
        raw = b""
        while b"\n" not in raw and len(raw) < 4 << 20:
            chunk = conn.recv(65536)
            if not chunk:
                break
            raw += chunk
        line = raw.split(b"\n", 1)[0]
        req = json.loads(line.decode("utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(req, dict):
        return
    if req.get("op") == "reset":
        worker.kill_child()
        with contextlib.suppress(OSError):
            conn.sendall(b'{"ok":true}\n')
        return
    if req.get("op") == "turn":
        worker.handle_turn(conn, req)


def _connect(chat_dir: str, timeout: float = 0.2) -> socket.socket | None:
    sp = sock_path(chat_dir)
    if not os.path.exists(sp):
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
    s = _connect(chat_dir, timeout=0.2)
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
        self.returncode: int | None = 0

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return 0 if self.returncode is None else self.returncode

    def close(self) -> None:
        with contextlib.suppress(OSError):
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
) -> WarmStreamProc | None:
    """Submit a turn to the warm worker; returns None to fall back to cold Popen."""
    if engine not in WARM_ENGINES or not enabled():
        return None
    s = ensure_worker(chat_dir, chat_script)
    if s is None:
        return None
    wcmd, payload = format_warm_cmd(engine, cmd, text)
    env_sub = dict(env or {})
    req = {
        "op": "turn",
        "engine": engine,
        "key": warm_key(engine, wcmd, env_sub),
        "sid": sid,
        "cmd": wcmd,
        "env": env_sub,
        "cwd": chat_dir,
        "payload": payload,
    }
    try:
        s.settimeout(None)
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
    except OSError:
        s.close()
        return None
    return WarmStreamProc(s)
