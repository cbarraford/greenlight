"""Atomic state file I/O, fcntl advisory locking, and atomic directory slot locks.

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

_JSON_CACHE: dict[Path, tuple[tuple[int, int, int, int], Any]] = {}
_JSON_CACHE_LOCK = threading.Lock()
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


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
        os.replace(str(tmp_path), str(dest))
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def write_private_atomic(path: str | Path, text: str, *, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text with private permissions (`0600` default) using `O_NOFOLLOW`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    try:
        fd: int | None = None
        for _ in range(16):
            candidate = dest.parent / f".{dest.name}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(candidate, flags, mode)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"could not allocate unique temp file for {dest}")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, mode)
        os.replace(str(tmp_path), str(dest))
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def read_jsonl(path: str | Path) -> list[Any]:
    """Read newline-delimited JSON values from `path`, skipping blank or corrupt lines."""
    p = Path(path)
    if not p.is_file():
        return []
    out: list[Any] = []
    try:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    out.append(json.loads(s))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def append_jsonl_locked(
    path: str | Path,
    record: Any,
    *,
    mode: int = 0o600,
    lock_path: str | Path | None = None,
) -> None:
    """Append one JSONL record under an exclusive `fcntl.flock`, refusing symlinks via `O_NOFOLLOW`."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":")) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW
    if lock_path is not None:
        with file_lock(lock_path, mode=mode):
            fd = os.open(dest, flags, mode)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
            with contextlib.suppress(OSError):
                os.chmod(dest, mode)
        return
    for _ in range(32):
        fd = os.open(dest, flags, mode)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                try:
                    fst, dst = os.fstat(fh.fileno()), os.lstat(dest)
                    same_inode = (fst.st_dev, fst.st_ino) == (dst.st_dev, dst.st_ino)
                except OSError:
                    same_inode = False
                if not same_inode:
                    continue
                fh.write(line)
                fh.flush()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.chmod(dest, mode)
        return
    raise OSError(f"append_jsonl_locked: target rotated repeatedly: {dest}")


def clear_json_cache(path: str | Path | None = None) -> None:
    """Evict one entry or all entries from `stat_cached_json`'s in-process cache."""
    with _JSON_CACHE_LOCK:
        if path is None:
            _JSON_CACHE.clear()
        else:
            _JSON_CACHE.pop(Path(path), None)


def stat_cached_json(
    path: str | Path,
    default: Any = None,
    *,
    copy_result: bool = True,
) -> Any:
    """Read JSON from `path` with an `(st_dev, st_ino, st_mtime_ns, st_size)` cache; returns `default` on missing/corrupt."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        with _JSON_CACHE_LOCK:
            _JSON_CACHE.pop(p, None)
        return default
    sig = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _JSON_CACHE_LOCK:
        hit = _JSON_CACHE.get(p)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1]) if copy_result else hit[1]
    try:
        with open(p, encoding="utf-8") as fh:
            fst = os.fstat(fh.fileno())
            sig = (fst.st_dev, fst.st_ino, fst.st_mtime_ns, fst.st_size)
            val = json.loads(fh.read())
    except (OSError, ValueError):
        with _JSON_CACHE_LOCK:
            _JSON_CACHE.pop(p, None)
        return default
    with _JSON_CACHE_LOCK:
        _JSON_CACHE[p] = (sig, val)
    return copy.deepcopy(val) if copy_result else val


def read_json(path: str | Path, default: Any = None) -> Any:
    """Read JSON from `path`, returning `default` on missing/corrupt files."""
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else default
    except (OSError, ValueError):
        return default


def _is_object(data: Any) -> bool:
    return isinstance(data, dict)


def set_aside(path: str | Path, whole: Callable[[Any], bool] = _is_object) -> Path | None:
    """Keep a copy of a state file its reader can't use in full (torn by a crash, broken by hand) as `<name>.unreadable-<ns>`.

    For a writer whose reader sees such a file, or a part of it, as empty: call it under the writer's lock, before
    the replacement. `whole` is the shape the reader needs. A file that can't be read at all raises: replacing it is no better.
    """
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return None
    if not raw.strip():
        return None
    with contextlib.suppress(ValueError):
        data = json.loads(raw.decode("utf-8"))
        if data in ({}, []) or whole(data):
            return None
    kept = p.with_name(f"{p.name}.unreadable-{time.time_ns()}")
    shutil.copy2(p, kept)
    return kept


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
    except (ProcessLookupError, OverflowError):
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
    cancel_event: Any = None,
):
    """Acquire one of `max_slots` atomic lock directories with atomic metadata & PID-checked release."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.01, wait_secs)
    held: Path | None = None
    my_pid = os.getpid()
    while held is None:
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError("slot wait cancelled")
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
        if cancel_event is not None:
            if cancel_event.wait(min(poll_secs, 0.25)):
                raise TimeoutError("slot wait cancelled")
        else:
            time.sleep(poll_secs)
    try:
        yield held
    finally:
        release_slot_if_owned(held, my_pid)
