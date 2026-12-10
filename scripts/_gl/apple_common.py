"""Shared locked workspace record store for Apple targets (`ios.py` & `macos_app.py`).

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any

from _gl import state_io


def canonical_ws_path(ws_path: str | Path) -> str:
    """Resolve symlinks (e.g. macOS /tmp -> /private/tmp) consistently even if leaf worktree was removed."""
    return os.path.normpath(os.path.realpath(os.path.abspath(str(ws_path))))


def workspace_slug(ws_path: str | Path) -> str:
    """The one slug for a worktree: names its data/derived/spm-build folders and simulator, and is the record's `slug`."""
    norm = canonical_ws_path(ws_path)
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(norm).name).strip("-") or "workspace"
    digest = hashlib.sha1(norm.encode()).hexdigest()[:8]
    return f"{base[:36]}-{digest}"


class WorkspaceStore:
    """Locked JSON map of `{canonical_ws_path: record}` backed by `workspaces.json` + `workspaces.lock`."""

    def __init__(self, root_fn):
        self._root_fn = root_fn

    def state_file(self) -> Path:
        return Path(self._root_fn()) / "workspaces.json"

    def lock_file(self) -> Path:
        return Path(self._root_fn()) / "workspaces.lock"

    def lock(self):
        return state_io.file_lock(self.lock_file())

    def load(self) -> dict[str, dict[str, Any]]:
        raw = state_io.read_json(self.state_file(), {})
        return raw if isinstance(raw, dict) else {}

    def save_record(self, ws_path: str | Path, updates: dict[str, Any]) -> dict[str, Any]:
        key = canonical_ws_path(ws_path)
        with self.lock():
            data = self.load()
            rec = dict(data.get(key) or {})
            rec.update(updates)
            rec.setdefault("path", key)
            rec.setdefault("slug", workspace_slug(key))
            rec["updated_at"] = int(time.time())
            data[key] = rec
            state_io.write_json_atomic(self.state_file(), data, indent=2, trailing_newline=True)
            return rec

    def drop_record(self, ws_path: str | Path) -> dict[str, Any] | None:
        key = canonical_ws_path(ws_path)
        with self.lock():
            data = self.load()
            rec = data.pop(key, None)
            if rec is not None:
                state_io.write_json_atomic(self.state_file(), data, indent=2, trailing_newline=True)
            return rec
