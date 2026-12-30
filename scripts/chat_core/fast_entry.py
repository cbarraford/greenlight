"""Fast-path CLI entry for `chat.py send` and `chat.py follow` before heavy imports.

Spawns `chat.py _run` and streams `turns/<tid>.jsonl` via `kqueue` (macOS/BSD) or `sleep`
without importing `harness`, `chief_perms`, `decisions`, `tasks`, `attach`, or `chat_norm`.
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import re
import select
import subprocess
import sys
import time
import uuid
from typing import Any

from _gl import proc as _gl_proc

TURNS = "turns"
TURN_ID = re.compile(r"[0-9a-f]{32}")
TURN_GEN = "GREENLIGHT_TURN_GEN"
TURN_STOP = "GREENLIGHT_TURN_STOP"  # the runner's environment: the last Stop before it was started
LAST_STOP = "last.stop"
TURN_KEEP = 86400
TURN_GRACE = 10
GENERATION = "conversation.gen"
END = {"e": "end"}
QUICK = frozenset({"new", "stop", "bg", "bgstop", "allow", "_run", "_check_merge", "_warm"})
HELP_FLAGS = frozenset({"-h", "--help"})
VALUE_FLAGS = frozenset({"--model", "--effort", "--name", "--only", "--done", "--approve", "--fallback"})
_COMPACT_VALUE_FLAGS = frozenset({"--model", "--only"})
_NO_VALUE_COMMANDS = frozenset({"new", "stop", "bg", "bgstop", "allow", "follow"})
_INTERNAL_COMMANDS = frozenset({"_run", "_check_merge", "_warm"})


def wants_help(argv: list[str]) -> bool:
    """True when a public chat CLI invocation asks for usage."""
    if not argv or argv[0] in _INTERNAL_COMMANDS:
        return False
    if argv[0] in _NO_VALUE_COMMANDS:
        return any(arg in HELP_FLAGS for arg in argv)
    value_flags = _COMPACT_VALUE_FLAGS if argv[0] == "compact" else VALUE_FLAGS
    it = iter(argv)
    for arg in it:
        if arg in value_flags:
            next(it, None)
        elif arg in HELP_FLAGS:
            return True
    return False


DISK_FULL_RC = 74  # runner exit code when ENOSPC/EDQUOT escaped and stderr could not be written to disk
DISK_FULL_TEXT = "The disk is full where Greenlight runs. Free some space and send again."
ENDED_TEXT = "This reply stopped before it finished."
ERR_READ_LIMIT = 65536
_DISK_FULL_RE = next(r for c, r in _gl_proc.CLASS_RES if c == "disk_full")


def _chat_dir() -> str:
    return os.path.expanduser(
        os.environ.get("CHAT_DIR") or os.path.join(os.environ.get("GREENLIGHT_HOME") or "~/.greenlight", "chat")
    )


def _turn_paths(chat_dir: str, tid: str) -> tuple[str, str, str]:
    base = os.path.join(chat_dir, TURNS, tid)
    return base + ".jsonl", base + ".json", base + ".in"


def _turn_err_path(chat_dir: str, tid: str) -> str:
    return os.path.join(chat_dir, TURNS, tid + ".err")


def _turn_full_path(chat_dir: str, tid: str) -> str:
    return os.path.join(chat_dir, TURNS, tid + ".full")


def _turn_stopped_path(chat_dir: str, tid: str) -> str:
    return os.path.join(chat_dir, TURNS, tid + ".stopped")  # phone_chief.stop's mark


def _read_turn_err(chat_dir: str, tid: str) -> str:
    path = _turn_err_path(chat_dir, tid)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - ERR_READ_LIMIT))
            return fh.read(ERR_READ_LIMIT).decode("utf-8", "replace")
    except OSError:
        return ""


def _has_disk_full_evidence(chat_dir: str, tid: str) -> bool:
    return os.path.exists(_turn_full_path(chat_dir, tid)) or bool(_DISK_FULL_RE.search(_read_turn_err(chat_dir, tid)))


def ended_text(chat_dir: str, tid: str, child: Any = None) -> str:
    """Message when a turn ends without `done`: report disk full when runner marker, stderr, or exit code shows ENOSPC/EDQUOT."""
    rc = None
    if child is not None:
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            rc = child.wait(timeout=0.5)
    if rc == DISK_FULL_RC or _has_disk_full_evidence(chat_dir, tid):
        return DISK_FULL_TEXT
    return ENDED_TEXT


def _write_private(path: str, content: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        fh.write(content)
    os.replace(tmp, path)


def _runner_alive(chat_dir: str, tid: str, process_start_fn: Any = None) -> bool:
    log, meta, _ = _turn_paths(chat_dir, tid)
    proc_fn = _gl_proc.process_start if process_start_fn is None else process_start_fn
    try:
        with open(meta) as fh:
            rec = json.load(fh)
        if not rec.get("birth"):
            os.kill(int(rec["pid"]), 0)
            return True
        return bool(proc_fn(int(rec["pid"])) == rec["birth"])
    except ProcessLookupError:
        return False
    except (OSError, ValueError, KeyError, TypeError):
        with contextlib.suppress(OSError):
            return time.time() - os.path.getmtime(log) < TURN_GRACE
        return False


def _prune_old_turns(chat_dir: str) -> None:
    now = time.time()
    for log in glob.glob(os.path.join(chat_dir, TURNS, "*.jsonl")):
        tid = os.path.basename(log)[:-6]
        with contextlib.suppress(OSError):
            if TURN_ID.fullmatch(tid) and now - os.path.getmtime(log) > TURN_KEEP and not _runner_alive(chat_dir, tid):
                for f in (*_turn_paths(chat_dir, tid), _turn_err_path(chat_dir, tid), _turn_full_path(chat_dir, tid), _turn_stopped_path(chat_dir, tid)):
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(f)


def last_stop(chat_dir: str) -> str:
    """Which Stop was the last one here; "" before the first. A turn that finds another one than it was started with was stopped too."""
    try:
        with open(os.path.join(chat_dir, LAST_STOP), encoding="utf-8") as fh:
            val = fh.read(65).strip()  # bounded read; a corrupt/NUL file must not crash Popen(env=...)
    except (OSError, ValueError):
        return ""
    return val if len(val) <= 64 and "\x00" not in val else ""


def _read_markers(chat_dir: str) -> tuple[str, str]:
    os.makedirs(chat_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(chat_dir, 0o700)
    lock_path = os.path.join(chat_dir, "conversation.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        gen_path = os.path.join(chat_dir, GENERATION)
        gen = ""
        with contextlib.suppress(OSError), open(gen_path, encoding="utf-8") as fh:
            gen = fh.read().strip()
        if not gen:
            gen = uuid.uuid4().hex
            _write_private(gen_path, gen)
        return gen, last_stop(chat_dir)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class FileWaiter:
    """Wait for writes to an open file using kqueue (macOS/BSD) with sleep fallback."""

    def __init__(self, fh: Any) -> None:
        self._kq: Any = None
        kqueue_fn = getattr(select, "kqueue", None)
        kevent_fn = getattr(select, "kevent", None)
        vnode = getattr(select, "KQ_FILTER_VNODE", None)
        if kqueue_fn is not None and kevent_fn is not None and vnode is not None:
            kq: Any = None
            try:
                kq = kqueue_fn()
                fflags = (
                    getattr(select, "KQ_NOTE_WRITE", 0)
                    | getattr(select, "KQ_NOTE_EXTEND", 0)
                    | getattr(select, "KQ_NOTE_DELETE", 0)
                    | getattr(select, "KQ_NOTE_RENAME", 0)
                )
                ev = kevent_fn(
                    fh.fileno(),
                    filter=vnode,
                    flags=getattr(select, "KQ_EV_ADD", 0) | getattr(select, "KQ_EV_CLEAR", 0),
                    fflags=fflags,
                )
                kq.control([ev], 0, 0)
                self._kq = kq
            except OSError:
                if kq is not None:
                    with contextlib.suppress(OSError):
                        kq.close()
                self._kq = None

    def wait(self, timeout: float) -> None:
        if self._kq is not None:
            try:
                self._kq.control(None, 4, timeout)
                return
            except OSError:
                pass
        time.sleep(timeout)

    def close(self) -> None:
        if self._kq is not None:
            with contextlib.suppress(OSError):
                self._kq.close()
            self._kq = None


def follow_stream(chat_dir: str, tid: str, poll: float = 0.1, child: Any = None, alive_fn: Any = None) -> int:
    """Stream turn events from `turns/<tid>.jsonl` with kernel-wakeup latency."""
    log, _, _ = _turn_paths(chat_dir, tid)
    if not TURN_ID.fullmatch(tid or "") or not os.path.exists(log):
        return 3
    check_alive = (lambda t: _runner_alive(chat_dir, t)) if alive_fn is None else alive_fn
    done, pos, last_look = False, 0, False
    with open(log, "rb") as fh:
        waiter = FileWaiter(fh)
        try:
            while True:
                fh.seek(pos)
                chunk = fh.read()
                lines = chunk.split(b"\n")
                for raw in lines[:-1]:
                    pos += len(raw) + 1
                    try:
                        j = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(j, dict):
                        continue
                    if j == END:
                        return 0 if done else _emit_ended(chat_dir, tid, child=child)
                    done = done or j.get("e") == "done"
                    sys.stdout.write(raw.decode("utf-8", "replace") + "\n")
                    sys.stdout.flush()
                if lines[:-1]:
                    continue
                if last_look:
                    return 0 if done else _emit_ended(chat_dir, tid, child=child)
                if child is not None:
                    child.poll()
                if not check_alive(tid):
                    last_look = True
                    continue
                waiter.wait(poll)
        finally:
            waiter.close()


def _emit_ended(chat_dir: str, tid: str, child: Any = None) -> int:
    print(
        json.dumps({"e": "done", "ok": False, "text": ended_text(chat_dir, tid, child=child), "context": 0, "window": None, "ms": None}),
        flush=True,
    )
    return 0


def maybe_run_fast(chat_script: str, argv: list[str]) -> int | None:
    """Handle `_warm`, `send`, `compact`, and `follow` without importing full `chat.py`."""
    if wants_help(argv):
        return None
    cmd = argv[0] if argv else "send"
    # No stamp means the first layout, which every version reads, so diag's import is only paid once there is one.
    if os.path.exists(os.path.join(os.environ.get("GREENLIGHT_HOME") or os.path.expanduser("~/.greenlight"), "schema.json")):
        import diag  # noqa: PLC0415

        diag.check_state()
    if cmd == "_warm":
        from chat_core import warm_pool  # noqa: PLC0415

        return warm_pool.serve_forever(argv[1] if len(argv) > 1 else _chat_dir())
    if cmd in QUICK:
        return None
    chat_dir = _chat_dir()
    os.makedirs(chat_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(chat_dir, 0o700)
    if cmd == "follow":
        return follow_stream(chat_dir, argv[1] if len(argv) > 1 else "")
    gen, stop = _read_markers(chat_dir)
    turns_dir = os.path.join(chat_dir, TURNS)
    os.makedirs(turns_dir, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(turns_dir, 0o700)
    _prune_old_turns(chat_dir)
    data = "" if cmd == "compact" else sys.stdin.read()
    tid = uuid.uuid4().hex
    log, meta, inp = _turn_paths(chat_dir, tid)
    err_path = _turn_err_path(chat_dir, tid)
    with os.fdopen(os.open(inp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write(data)
    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    err: int | None = None
    try:
        err = os.open(err_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        p = subprocess.Popen(
            [sys.executable, chat_script, "_run", tid, *argv],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            cwd=chat_dir,
            start_new_session=True,
            env=os.environ | {TURN_GEN: gen, TURN_STOP: stop},
        )
    finally:
        os.close(out)
        if err is not None:
            os.close(err)
    _write_private(meta, json.dumps({"pid": p.pid, "birth": _gl_proc.process_start(p.pid)}))
    print(json.dumps({"e": "turn", "id": tid}), flush=True)
    return follow_stream(chat_dir, tid, child=p)
