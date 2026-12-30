"""Private atomic file persistence, seen-board state, and continuation store for chat.

Uses Tier-0 `_gl.state_io.write_private_atomic` instead of hand-rolled atomic
file writers. Never imports top-level `scripts/*.py` modules directly.
"""
from __future__ import annotations

import contextlib
import json
import os
from typing import Any

from _gl.state_io import write_private_atomic

from .scope import SEEN, ensure_chat_dir


def write_private(chat_dir: str, path: str, text: str) -> None:
    """Atomically write sensitive local chat state with mode `0600` using `O_NOFOLLOW`."""
    ensure_chat_dir(chat_dir)
    write_private_atomic(path, text, mode=0o600)


def write_json_private(chat_dir: str, path: str, obj: Any) -> None:
    """Serialize `obj` to JSON and write atomically with mode `0600`."""
    write_private(chat_dir, path, json.dumps(obj))


def seen_load(chat_dir: str, key: str) -> dict[str, Any]:
    """Load `seen.json` for session `key`, returning a fresh state dict on mismatch/missing."""
    try:
        with open(os.path.join(chat_dir, SEEN), encoding="utf-8") as fh:
            s = json.load(fh)
    except (OSError, ValueError):
        s = {}
    if isinstance(s, dict) and s.get("key") == key and isinstance(s.get("lines"), dict):
        return s
    return {"key": key, "board": None, "lines": {}, "context": {}}


def seen_save(chat_dir: str, s: dict[str, Any], *, write_private_fn: Any = None) -> None:
    """Persist `seen.json` when it carries a session key."""
    if not s.get("key"):
        return
    writer = write_private_fn or (lambda p, t: write_private(chat_dir, p, t))
    with contextlib.suppress(OSError):
        writer(os.path.join(chat_dir, SEEN), json.dumps(s))


def seen_forget(chat_dir: str) -> None:
    """Remove `seen.json` if present."""
    with contextlib.suppress(OSError):
        os.remove(os.path.join(chat_dir, SEEN))


def session_owner(chat_dir: str, engine: str, suffix: str, *, valid_ids: set[str]) -> str | None:
    """Return the subscription that last completed a turn for this provider and window."""
    try:
        with open(os.path.join(chat_dir, f"session_owner_{engine}{suffix}"), encoding="utf-8") as fh:
            sub = fh.read().strip()
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    return sub if sub in valid_ids else None


def load_continuation(path: str, expected_scope: str) -> dict[str, Any] | None:
    """Load the compact/restart continuation state if it matches `expected_scope`."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("scope") != expected_scope:
        return None
    return data


__all__ = [
    "load_continuation",
    "seen_forget",
    "seen_load",
    "seen_save",
    "session_owner",
    "write_json_private",
    "write_private",
]
