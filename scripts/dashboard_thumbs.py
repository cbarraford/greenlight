"""Verification thumbnails for one dashboard refresh and the bounded encoder cache."""
import base64
from collections import OrderedDict
import contextlib
from functools import cached_property
import hashlib
import json
import os
from pathlib import Path
import stat
import threading

import diag
from _gl import apple_common

_MAX_BYTES = 512 * 1024
_CACHE_LIMIT = 128
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_Encoded = tuple[dict[str, str], str]
_CACHE: OrderedDict[Path, tuple[tuple[int, ...], _Encoded]] = OrderedDict()
_LOCK = threading.Lock()


def clear_cache():
    with _LOCK:
        _CACHE.clear()


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _encode(path: Path, mime: str) -> _Encoded | None:
    st = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
        return None
    key = (*diag.stat_key(path, st), st.st_ctime_ns, st.st_dev)
    with _LOCK:
        hit = _CACHE.get(path)
        if hit and hit[0] == key:
            _CACHE.move_to_end(path)
            return hit[1]
    # Bound the actual read as well. A screenshot can be replaced between stat and open.
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
        if not os.path.samestat(st, os.fstat(handle.fileno())):
            return None
        data = handle.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        return None
    # The board revision uses this identity in place of serializing the base64 again on every tick.
    digest = hashlib.sha256(json.dumps([path.stem, mime]).encode())
    digest.update(data)
    b64 = base64.b64encode(data).decode("ascii")
    result = ({"label": path.stem, "data_uri": f"data:{mime};base64,{b64}"}, digest.hexdigest())
    with _LOCK:
        _CACHE[path] = (key, result)
        _CACHE.move_to_end(path)
        if len(_CACHE) > _CACHE_LIMIT:
            _CACHE.popitem(last=False)
    return result


class Thumbnails:
    """Resolve and validate each candidate once per frame. Recheck files on the next refresh."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._files: dict[Path, tuple[Path, _Encoded] | None] = {}

    @cached_property
    def platforms(self):
        roots = (self.root / name for name in ("ios", "macos", "web"))
        return [p for p in roots if os.path.isdir(p)]

    def _candidates(self, workspace, record):
        paths = record.get("screenshots") if isinstance(record, dict) else None
        if isinstance(paths, list):
            for name in paths:
                if isinstance(name, str) and name.strip():
                    yield Path(name.strip())
        if workspace and self.platforms:
            slug = apple_common.workspace_slug(workspace)
            for platform in self.platforms:
                folder = platform / slug
                with contextlib.suppress(OSError):
                    if folder.is_dir():
                        yield from sorted(folder.glob("*.png"), key=_mtime, reverse=True)

    def _load(self, candidate: Path):
        try:
            path = candidate.resolve()
            mime = _MIME.get(path.suffix.lower())
            if mime and path.is_relative_to(self.root) and (encoded := _encode(path, mime)):
                return path, encoded
        except (OSError, RuntimeError, ValueError):  # unreadable file, symlink loop, or malformed path
            pass
        return None

    def read(self, workspace, record=None, limit=4) -> tuple[list[dict[str, str]], str]:
        out = []
        signatures = []
        seen = set()
        if limit <= 0:
            return [], ""
        for candidate in self._candidates(workspace, record):
            if candidate not in self._files:
                self._files[candidate] = self._load(candidate)
            entry = self._files[candidate]
            if not entry or entry[0] in seen:
                continue
            path, (item, signature) = entry
            seen.add(path)
            out.append(item.copy())
            signatures.append(signature)
            if len(out) >= limit:
                break
        key = hashlib.sha256("".join(signatures).encode()).hexdigest()[:32] if signatures else ""
        return out, key
