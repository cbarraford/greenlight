"""Shared data-source seam and lightweight stat-cached I/O for ``dash_rpc``."""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[\w .@+~(),/#=%-]{1,200}\Z")  # a workspace, spaces and all; the app's isValidWorkspaceName
_TREE_PATH_PUNCT = " ./@+~(),#=%'&[]-"
_TREE_PATH_EXTRA = frozenset(_TREE_PATH_PUNCT + "\u200c\u200d")
TREE_PATH_RE = re.compile(rf"^/[\w\u0300-\u036f{re.escape(_TREE_PATH_PUNCT)}]{{1,300}}\Z")  # its folder; the app's isValidPosixPath
SESSION_RE = re.compile(r"^mc-[\w-]{1,64}\Z")  # a Basement pane's tmux session (the page names them mc-…)
TASK_ID_RE = re.compile(r"^t-[0-9a-f]{4,32}\Z")
HIST_RE = re.compile(r"^- (\d{4}-\d\d-\d\d \d\d:\d\d) (.*)")


def valid_tree_path(path: str) -> bool:
    """Return True when ``path`` is a safe absolute POSIX tree path (matches Swift ``isValidPosixPath``)."""
    if not isinstance(path, str) or len(path) < 2 or len(path) > 301 or not path.startswith("/"):
        return False
    if ".." in path.split("/"):
        return False
    if TREE_PATH_RE.match(path):
        return True
    for ch in path[1:]:
        if ch in _TREE_PATH_EXTRA:
            continue
        cat = unicodedata.category(ch)
        if cat[0] not in ("L", "M", "N") and cat != "Pc":
            return False
    return True

_CACHE_LOCK = threading.Lock()
_LAST_JSON_CACHE: dict[str, tuple[tuple[int, ...], dict[str, Any]]] = {}
_JSON_FILE_CACHE: dict[str, tuple[tuple[int, ...], str]] = {}
_CACHE_MAX = 256


class DashDataSource:
    """Injectable hook table for ``dash_rpc`` domain functions.

    Any non-``None`` keyword argument overrides default resolution for that hook
    name (for example ``live_agents``, ``waiting_term``, ``board``, ``DASH``).
    """

    def __init__(self, **hooks: Any) -> None:
        self.hooks: dict[str, Any] = {k: v for k, v in hooks.items() if v is not None}

    def get(self, name: str, default: Any = None) -> Any:
        return self.hooks.get(name, default)

    def with_overrides(self, **hooks: Any) -> DashDataSource:
        merged = {**self.hooks, **{k: v for k, v in hooks.items() if v is not None}}
        return DashDataSource(**merged)


_ACTIVE_SOURCE: contextvars.ContextVar[DashDataSource | None] = contextvars.ContextVar(
    "dash_rpc_active_source",
    default=None,
)
_DEFAULT_SOURCE = DashDataSource()


def default_source() -> DashDataSource:
    """Return the empty default ``DashDataSource`` (resolves live implementations)."""
    return _DEFAULT_SOURCE


def current_source() -> DashDataSource | None:
    """Return the context-local ``DashDataSource`` if one is active."""
    return _ACTIVE_SOURCE.get()


@contextlib.contextmanager
def use_source(source: DashDataSource):
    """Temporarily bind ``source`` as the active ``DashDataSource`` in this context."""
    tok = _ACTIVE_SOURCE.set(source)
    try:
        yield source
    finally:
        _ACTIVE_SOURCE.reset(tok)


def bind_source(source: DashDataSource | None):
    """Context manager that binds ``source`` (merging over any active source), else is a no-op."""
    if source is None:
        return contextlib.nullcontext()
    active = _ACTIVE_SOURCE.get()
    if active is source:
        return contextlib.nullcontext()
    effective = active.with_overrides(**source.hooks) if active is not None else source
    return use_source(effective)


def resolve(name: str, fallback: Any = None, *, source: DashDataSource | None = None) -> Any:
    """Resolve a hook or attribute by name.

    Precedence:
      1. Explicit ``source`` passed to the caller.
      2. Context-local source bound via ``use_source(...)``.
      3. An attribute explicitly set on ``sys.modules['dash'].__dict__``
         (preserves legacy ``monkeypatch.setattr(dash, ...)`` tests).
      4. ``fallback``.
    """
    if source is not None and name in source.hooks:
        return source.hooks[name]
    active = _ACTIVE_SOURCE.get()
    if active is not None and name in active.hooks:
        return active.hooks[name]
    dash_mod = sys.modules.get("dash")
    if dash_mod is not None and name in dash_mod.__dict__:
        return dash_mod.__dict__[name]
    return fallback


def sync_dash_attr(name: str, value: Any) -> None:
    """Mirror a mutable state attribute onto ``dash.__dict__`` when ``dash`` is loaded."""
    dash_mod = sys.modules.get("dash")
    if dash_mod is not None:
        if value is None:
            dash_mod.__dict__.pop(name, None)
        else:
            dash_mod.__dict__[name] = value


def safe(name: str) -> str:
    return re.sub(r"[^\w.@+-]", "_", name)


def same_path(a: str | None, b: str | None) -> bool:
    """True when two non-empty paths refer to the same location (exact or realpath match)."""
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))
    except (OSError, ValueError):
        return False


def dash_dir(*, source: DashDataSource | None = None) -> Path:
    from _gl.paths import state_path  # noqa: PLC0415

    override = resolve("DASH", None, source=source)
    return Path(override) if override else state_path("dash")


def clear_caches() -> None:
    """Clear in-process stat-keyed caches (used by tests and explicit resets)."""
    import dashboard_thumbs  # noqa: PLC0415

    with _CACHE_LOCK:
        _LAST_JSON_CACHE.clear()
        _JSON_FILE_CACHE.clear()
    dashboard_thumbs.clear_cache()


def _stat_key(p: Path) -> tuple[int, ...] | None:
    import diag  # noqa: PLC0415

    try:
        return diag.stat_key(p, p.stat())
    except OSError:
        return None


def _clone_last_json(data: dict[str, Any]) -> dict[str, Any]:
    """Fast shallow clone of last.json and its mutable row/agent/next dicts."""
    if not isinstance(data, dict):
        return data
    raw_rows = data.get("rows")
    if not isinstance(raw_rows, list):
        return dict(data)
    rows = [
        {
            **r,
            **({"agent": dict(r["agent"])} if isinstance(r.get("agent"), dict) else {}),
            **({"next": dict(r["next"])} if isinstance(r.get("next"), dict) else {}),
        }
        for r in raw_rows
        if isinstance(r, dict)
    ]
    return {**data, "rows": rows}


def _load_last_json(*, copy_data: bool = True) -> dict[str, Any]:
    """Stat-cached reader for ``$GREENLIGHT_HOME/last.json``."""
    import diag  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    p = greenlight.STATE / "last.json"
    st = p.stat()  # raises FileNotFoundError when absent, matching callers
    skey = diag.stat_key(p, st)
    pk = str(p)
    with _CACHE_LOCK:
        hit = _LAST_JSON_CACHE.get(pk)
        if hit and hit[0] == skey:
            return _clone_last_json(hit[1]) if copy_data else hit[1]
    try:
        data = json.loads(p.read_text())
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise FileNotFoundError(f"{p} is damaged; the next scan writes it again")  # as if no scan had run yet
    data = {**data, "rows": [r for r in data["rows"] if isinstance(r, dict)]}
    with _CACHE_LOCK:
        if len(_LAST_JSON_CACHE) >= 8:
            _LAST_JSON_CACHE.clear()
        _LAST_JSON_CACHE[pk] = (skey, data)
    return _clone_last_json(data) if copy_data else data


def _last_rows() -> list[dict[str, Any]]:
    """Read valid dict rows from ``$GREENLIGHT_HOME/last.json``, or [] when missing or damaged."""
    import greenlight  # noqa: PLC0415

    try:
        snap = json.loads((greenlight.STATE / "last.json").read_text())
    except (OSError, ValueError):
        return []
    rows = snap.get("rows") if isinstance(snap, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _read_cached_json_file(
    p: Path,
    *,
    max_bytes: int | None = None,
    no_symlink: bool = False,
) -> dict[str, Any] | None:
    if no_symlink and p.is_symlink():
        return None
    skey = _stat_key(p)
    if skey is None or (max_bytes is not None and skey[2] > max_bytes):
        return None
    pk = str(p)
    with _CACHE_LOCK:
        hit = _JSON_FILE_CACHE.get(pk)
        if hit and hit[0] == skey:
            return json.loads(hit[1])
    try:
        text = p.read_text()
        raw = json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    with _CACHE_LOCK:
        if len(_JSON_FILE_CACHE) >= _CACHE_MAX:
            _JSON_FILE_CACHE.clear()
        _JSON_FILE_CACHE[pk] = (skey, text)
    return raw


def _is_keyable_row(r: Any) -> bool:
    """True when ``r`` has the string id/name and optional string card needed by ``ws_state.keyed``."""
    return isinstance(r, dict) and isinstance(r.get("id"), str) and bool(r["id"]) and isinstance(r.get("name"), str) and bool(r["name"]) and (r.get("card") is None or isinstance(r.get("card"), str))


def _scanned_row_for(*, worktree_id: str | None = None, path: str | None = None) -> dict[str, Any]:
    """Look up a keyed row from last.json by worktree id or path (empty dict if unavailable)."""
    import ws_state  # noqa: PLC0415

    valid = [r for r in _last_rows() if _is_keyable_row(r)]
    keyed = ws_state.keyed(valid, migrate=False) if valid else []
    if worktree_id:
        return next((r for r in keyed if r.get("id") == worktree_id), {})
    if path:
        return next((r for r in keyed if r.get("path") == path), {})
    return {}
