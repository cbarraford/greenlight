"""Mtime-cached config.json reader, atomic validated updater, and schema validator.

Stdlib-only leaf module (Tier 0): must not import any top-level `scripts/*.py` module.
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import paths, state_io
from .harnesses_gen import ALIASES, HARNESS_IDS

DEFAULT_AGENTS: tuple[str, ...] = ("claude", "codex", "agy")

DEFAULTS: dict[str, Any] = {
    "me": None,
    "review_bot": None,
    "agents": list(DEFAULT_AGENTS),
    "bins": {},
    "harnesses": {},
    "model_fallbacks": {},
    "llm_harness": "claude",
    "merge_method": "merge",
    "auto_ready": False,
    "auto_merge": False,
    "auto_stack": False,
    "require_human_approval": True,
    "adopt": {"cap": 10, "roles": ["author", "reviewer"]},
    "intake": None,
    "blocking": None,
    "suggest_rules": [],
    "name": "greenlight",
    "scan_fresh_secs": 0,
    "mr_cache_ttl": 600,
    "mr_cache_full_every": 6,
    "forge_concurrency": 8,
    "forges": {},
    "delivery": {},
}

_NONE_TYPE = type(None)

# Known top-level config.json keys and their accepted runtime types.
# Used by validate_config() to warn on unknown or mistyped keys while keeping runtime forward-compatible.
SCHEMA: dict[str, tuple[type[Any], ...]] = {
    "me": (str, _NONE_TYPE),
    "review_bot": (str, _NONE_TYPE),
    "agents": (list,),
    "bins": (dict,),
    "harnesses": (dict,),
    "model_fallbacks": (dict,),
    "llm_harness": (str,),
    "merge_method": (str,),
    "auto_ready": (bool,),
    "auto_merge": (bool,),
    "auto_stack": (bool,),
    "require_human_approval": (bool,),
    "adopt": (dict,),
    "intake": (dict, _NONE_TYPE),
    "blocking": (dict, _NONE_TYPE),
    "suggest_rules": (list,),
    "name": (str,),
    "scan_fresh_secs": (int, float),
    "mr_cache_ttl": (int, float),
    "mr_cache_full_every": (int,),
    "forge_concurrency": (int,),
    "forges": (dict,),
    "delivery": (dict,),
    # Optional subsystem sections across scripts/
    "ade": (str, _NONE_TYPE),
    "ade_set_because": (str, _NONE_TYPE),
    "audit": (dict,),
    "auto": (dict,),
    "autonomy": (dict,),
    "away": (dict,),
    "bughunt": (dict,),
    "by_branch_cache_ttl": (int, float),
    "chat_context": (dict, int, _NONE_TYPE),
    "ci_intel": (dict,),
    "conflict_radar": (dict,),
    "context_k": (int,),
    "finish_first": (bool, dict),
    "full_send": (dict,),
    "hook_relay": (dict,),
    "host_metrics": (dict,),
    "hosts": (dict, list),
    "ios": (dict,),
    "local_gates": (dict,),
    "macos": (dict,),
    "microticks": (dict,),
    "orchestrator": (dict,),
    "peers": (list,),
    "phone": (dict,),
    "routing": (dict,),
    "scrollback_lines": (int,),
    "self_update": (dict,),
    "stale_forge_max_secs": (int, float),
    "subscriptions": (dict,),
    "system_one": (str, dict, _NONE_TYPE),
    "tryout": (dict,),
    "usage": (dict,),
    "verify": (dict,),
    "web": (dict,),
}


def config_path(path: str | Path | None = None) -> Path:
    """Return the active `config.json` path."""
    return Path(path) if path is not None else paths.state_path("config.json")


def _matches_types(val: Any, expected: tuple[type[Any], ...]) -> bool:
    if isinstance(val, bool):
        return bool in expected
    return isinstance(val, expected)


def _format_types(expected: tuple[type[Any], ...]) -> str:
    names = ["null" if t is _NONE_TYPE else t.__name__ for t in expected]
    return " | ".join(names)


PEER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")  # an ssh alias: never an option (-o…), a user@ or a path
_CAPS = ("max_dispatch", "max_forge_actions", "max_concurrent_agents")  # orchestrator's whole numbers


def whole(val: Any) -> int | None:
    """`val` as a whole number of 0 or more, however a hand edit wrote it (3, 3.0, "3"); None for anything else."""
    if isinstance(val, str) and val.strip().isdecimal():
        return int(val)
    if isinstance(val, bool) or not isinstance(val, int | float) or val < 0 or val != val // 1:  # nan and inf fail the last
        return None
    return int(val)


def orchestrator_opts(raw: Any) -> dict[str, Any]:
    """config.json's `orchestrator` settings for a tick: a cap that isn't a whole number is left out, for its default."""
    opts = dict(raw) if isinstance(raw, dict) else {}
    for k in _CAPS:
        if k in opts and (n := whole(opts.pop(k))) is not None:
            opts[k] = n
    return opts


def validate_config(cfg: Any) -> list[str]:
    """Validate a raw `config.json` object, returning warning strings for unknown or mistyped top-level keys."""
    if not isinstance(cfg, dict):
        return [f"config must be a JSON object, got {type(cfg).__name__}"]
    warnings: list[str] = []
    for key, val in cfg.items():
        if not isinstance(key, str):
            warnings.append(f"non-string key {key!r}")
            continue
        expected = SCHEMA.get(key)
        if expected is None:
            warnings.append(f"unknown key {key!r}")
        elif not _matches_types(val, expected):
            warnings.append(f"key {key!r}: expected {_format_types(expected)}, got {type(val).__name__}")
        elif key == "orchestrator":
            warnings += [f"key 'orchestrator': {k!r} must be a whole number of 0 or more, so it's ignored"
                         for k in _CAPS if val.get(k) is not None and whole(val[k]) is None]
        elif key == "harnesses":
            warnings += [f"key 'harnesses': {name!r} must hold an object" for name, entry in val.items() if not isinstance(entry, dict)]
        elif key == "agents":
            warnings += [f"key 'agents': no agent called {a!r}" for a in val if a not in (*HARNESS_IDS, *ALIASES)]
        elif key == "peers":
            warnings += [f"key 'peers': {p!r} isn't an ssh host alias, so it's ignored (a user or a port goes in ~/.ssh/config)"
                         for p in val if not (isinstance(p, str) and PEER_RE.fullmatch(p))]
    return warnings


def usable(cfg: dict[str, Any]) -> dict[str, Any]:
    """The settings whose value has a type SCHEMA accepts, and the unknown ones: a mistyped one falls back to its default."""
    return {k: v for k, v in cfg.items() if k not in SCHEMA or _matches_types(v, SCHEMA[k])}


def has_explicit(key: str, *, path: str | Path | None = None) -> bool:
    """Whether `config.json` explicitly sets a schema-usable value for `key`."""
    raw = state_io.stat_cached_json(config_path(path), default=None, copy_result=False)
    return isinstance(raw, dict) and key in usable(raw)


def config(
    *,
    path: str | Path | None = None,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return mtime-cached effective config (`defaults` merged with `config.json`)."""
    base = copy.deepcopy(DEFAULTS if defaults is None else defaults)
    raw = state_io.stat_cached_json(config_path(path), default=None, copy_result=False)
    if not isinstance(raw, dict):
        return base
    merged = {**base, **copy.deepcopy(usable(raw))}
    return merged


_SHARED_CONFIG: dict[str, Any] | None = None


def shared_config() -> dict[str, Any]:
    """Return the process-wide shared mutable config dict without importing `greenlight`."""
    global _SHARED_CONFIG
    if _SHARED_CONFIG is None:
        _SHARED_CONFIG = config()
    return _SHARED_CONFIG


def active_config() -> dict[str, Any]:
    """Return the active CONFIG dict, honoring runtime overrides on `greenlight.CONFIG` or `harness.CONFIG`."""
    import sys  # noqa: PLC0415

    for mod_name in ("greenlight", "harness"):
        mod = sys.modules.get(mod_name)
        if mod is not None and isinstance(getattr(mod, "CONFIG", None), dict):
            return mod.CONFIG  # type: ignore[no-any-return]
    return shared_config()


def get_section(
    name: str,
    default: Any = None,
    *,
    path: str | Path | None = None,
) -> Any:
    """Return a single top-level config section (or `default` when absent)."""
    cfg = config(path=path)
    if name in cfg:
        return cfg[name]
    return copy.deepcopy(default)


def update(
    patch_or_fn: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    path: str | Path | None = None,
    mode: int = 0o600,
    propagate_read_errors: bool = False,
) -> dict[str, Any]:
    """Atomically read-modify-write `config.json` under `config.lock` with `0600` permissions.

    Accepts either a dict patch (shallow-merged into the on-disk JSON object) or a mutator
    callable `fn(raw) -> dict | None`. Set `propagate_read_errors=True` to re-raise raw
    `OSError`/`ValueError` read failures instead of wrapping them in `ValueError`. Returns
    the merged effective config.
    """
    p = config_path(path)
    lock = p.parent / "config.lock"
    with state_io.file_lock(lock, mode=mode):
        raw: dict[str, Any] = {}
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            if propagate_read_errors:
                raise
            raise ValueError(f"cannot update invalid {p}: {exc}") from exc
        else:
            if not isinstance(loaded, dict):
                raise ValueError(f"cannot update {p}: expected a JSON object")
            raw = loaded
        if callable(patch_or_fn):
            res = patch_or_fn(raw)
            updated = raw if res is None else res
        elif isinstance(patch_or_fn, dict):
            updated = {**raw, **patch_or_fn}
        else:
            raise TypeError("patch_or_fn must be a dict or callable")
        if not isinstance(updated, dict):
            raise ValueError("updated config must be a JSON object")
        text = json.dumps(updated, indent=2) + "\n"
        state_io.write_private_atomic(p, text, mode=mode)
        state_io.clear_json_cache(p)
    return {**copy.deepcopy(DEFAULTS), **copy.deepcopy(updated)}
