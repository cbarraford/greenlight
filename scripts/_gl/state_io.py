"""Atomic state file I/O, fcntl advisory locking, and atomic directory slot locks.

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any


def atomic_write_text(path: str | Path, text: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via a unique same-directory temp file + `os.replace`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def read_json(path: str | Path, default: Any = None) -> Any:
    """Read JSON from `path`, returning `default` on missing/corrupt files."""
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else default
    except (OSError, ValueError):
        return default


def write_json_atomic(
    path: str | Path,
    obj: Any,
    *,
    indent: int | None = None,
    mode: int | None = None,
    trailing_newline: bool = False,
) -> None:
    """Serialize `obj` to JSON and write atomically via `atomic_write_text`."""
    text = json.dumps(obj, indent=indent) + ("\n" if trailing_newline else "")
    atomic_write_text(path, text, mode=mode)


@contextlib.contextmanager
def file_lock(path: str | Path, *, nonblock: bool = False, mode: int | None = None):
    """Advisory exclusive `fcntl.flock` using non-truncating `"a+"` open mode."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a+", encoding="utf-8") as fh:
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(p, mode)
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblock else 0)
        fcntl.flock(fh, flags)
        try:
            yield fh
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def pid_alive(pid: int) -> bool:
    """Return True if process `pid` appears alive on this machine."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_slot_pid(slot_dir: Path) -> int | None:
    """Read owner PID from `slot_dir/meta.json` (or legacy `pid` file), returning None when absent/invalid."""
    meta = slot_dir / "meta.json"
    if meta.is_file():
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
            if isinstance(info, dict):
                raw = info.get("pid")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
        except (OSError, ValueError):
            return None
    pid_file = slot_dir / "pid" if slot_dir.is_dir() else slot_dir
    try:
        val = int(pid_file.read_text(encoding="utf-8").strip())
        return val if val > 0 else None
    except (OSError, ValueError):
        return None


def reclaim_slot_if_dead(slot_dir: Path, *, orphan_secs: float = 30.0) -> bool:
    """Reclaim `slot_dir` when its owner PID is dead or it is an orphaned empty dir."""
    old_pid = read_slot_pid(slot_dir)
    if old_pid is not None:
        if pid_alive(old_pid):
            return False
        shutil.rmtree(slot_dir, ignore_errors=True)
        with contextlib.suppress(OSError):
            slot_dir.unlink(missing_ok=True)
        return True
    try:
        if (time.time() - slot_dir.stat().st_mtime) > orphan_secs:
            shutil.rmtree(slot_dir, ignore_errors=True)
            with contextlib.suppress(OSError):
                slot_dir.unlink(missing_ok=True)
            return True
    except OSError:
        pass
    return False


def release_slot_if_owned(slot_dir: Path, owner_pid: int | None = None) -> bool:
    """Remove `slot_dir` only if its `meta.json` still belongs to `owner_pid` (default: self)."""
    expected = os.getpid() if owner_pid is None else owner_pid
    if read_slot_pid(slot_dir) != expected:
        return False
    shutil.rmtree(slot_dir, ignore_errors=True)
    return True


@contextlib.contextmanager
def try_acquire_slot_dir(target: Path, *, label: str = "", orphan_secs: float = 30.0):
    """Non-blocking single-slot lock acquire with atomic meta.json, dead-PID reclaim, and PID-checked release."""
    target.parent.mkdir(parents=True, exist_ok=True)
    acquired = False
    my_pid = os.getpid()
    for _ in range(2):
        try:
            target.mkdir(mode=0o700)
            write_json_atomic(target / "meta.json", {"pid": my_pid, "ts": int(time.time()), "label": label[:80]})
            acquired = True
            break
        except FileExistsError:
            if not reclaim_slot_if_dead(target, orphan_secs=orphan_secs):
                break
    try:
        yield acquired
    finally:
        if acquired:
            release_slot_if_owned(target, my_pid)


@contextlib.contextmanager
def acquire_slot(
    lock_dir: Path,
    max_slots: int = 1,
    wait_secs: float = 1800,
    label: str = "",
    poll_secs: float = 2.0,
):
    """Acquire one of `max_slots` atomic lock directories with atomic metadata & PID-checked release."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.01, wait_secs)
    held: Path | None = None
    my_pid = os.getpid()
    while held is None:
        for slot in range(1, max(1, max_slots) + 1):
            d = lock_dir / f"slot-{slot}.lock"
            try:
                d.mkdir()
                write_json_atomic(d / "meta.json", {"pid": my_pid, "ts": int(time.time()), "label": label[:80]})
                held = d
                break
            except FileExistsError:
                reclaim_slot_if_dead(d)
        if held is not None:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"all {max_slots} slot(s) busy in {lock_dir} after {wait_secs}s")
        time.sleep(poll_secs)
    try:
        yield held
    finally:
        release_slot_if_owned(held, my_pid)
