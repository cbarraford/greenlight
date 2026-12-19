"""Dynamic model catalog discovery for every coding-agent harness.

Each provider is queried live (or from its own fresh cache) and cached in
`$GREENLIGHT_HOME/models-<harness>.json` for `MODEL_CACHE_TTL` seconds so new
provider releases appear in ModelSelector without a code change. Passing
`refresh=True` (`harness.py models --refresh`) bypasses the disk cache.

  claude    GET api.anthropic.com/v1/models (ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN,
            ~/.claude/.credentials.json, or macOS Keychain); fallback: stale cache -> CLAUDE_MODELS
  codex     ~/.codex/models_cache.json when fresh, else `codex app-server` JSON-RPC `model/list`
            (also used on refresh=True); fallback: stale cache -> unavailable
  agy       `agy models` (tab-separated slug/label); fallback: stale cache -> unavailable
  gemini    `gemini models -o json` (with text fallback, gated on `--help`); fallback: stale cache -> GEMINI_FALLBACK_MODELS
  opencode  `opencode models` (`--refresh` when refresh=True); fallback: stale cache -> unavailable
  pi        `pi --list-models`; fallback: stale cache -> unavailable
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from _gl import state_io

MODEL_CACHE_TTL = 3600  # 1 hour: fast on repeat opens, picks up new models promptly
_ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=100"
_ANTHROPIC_VERSION = "2023-06-01"
_ANTHROPIC_OAUTH_BETA = "oauth-2025-04-20"
_HTTP_TIMEOUT = 8
_CLI_TIMEOUT = 15
_CODEX_MAX_PAGES = 5
_KEYCHAIN_WAIT = 6 * 3600  # match usage.KEYCHAIN_WAIT so denied/locked macOS Keychain never nags

_CLAUDE_CLOUD_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_FALSY_ENV = frozenset({"", "0", "false", "no", "off"})

GEMINI_FALLBACK_MODELS: list[tuple[str, str]] = [
    ("auto", "Auto"),
    ("pro", "Pro"),
    ("flash", "Flash"),
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()#][A-Za-z0-9]")
_GEMINI_TEXT_ROW_RE = re.compile(r"^([A-Za-z0-9][\w.:/-]{0,79})\s+\(([^)]+)\)\s*$")
_GEMINI_MODELS_HELP_RE = re.compile(
    r"(?m)^[ \t]{0,4}(?:gemini[ \t]+)?models(?:[ \t]+(?:\[[^\]\s]+\]|<[^>\s]+>))?(?:[ \t]{2,}|\t|[ \t]*$)"
)

_ACTIVE_STATE_DIR: contextvars.ContextVar[Path | None] = contextvars.ContextVar("_ACTIVE_STATE_DIR", default=None)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward Authorization or API-key headers across HTTP 3xx redirects."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def clear_caches() -> None:
    """Clear in-process CLI capability caches (for tests)."""
    _cached_gemini_has_models.cache_clear()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from CLI output before parsing."""
    return _ANSI_RE.sub("", text)


def valid_rows(rows: Any, model_re: re.Pattern[str]) -> list[tuple[str, str]]:
    """Keep only validated `(slug, label)` pairs whose slug matches `model_re`."""
    if not isinstance(rows, list):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for r in rows:
        if (
            isinstance(r, tuple | list)
            and len(r) == 2
            and isinstance(r[0], str)
            and model_re.fullmatch(r[0])
            and isinstance(r[1], str)
            and r[1].strip()
            and r[0] not in seen
        ):
            seen.add(r[0])
            out.append((r[0], r[1].strip()))
    return out


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def _read_cache(state_dir: Path, h: str, model_re: re.Pattern[str]) -> tuple[list[tuple[str, str]], float]:
    """Return `(rows, timestamp)` from `models-<h>.json`, or `([], 0.0)`."""
    d = _read_json_dict(state_dir / f"models-{h}.json")
    rows = valid_rows(d.get("models"), model_re)
    raw_t = d.get("t")
    ts = float(raw_t) if isinstance(raw_t, int | float) and not isinstance(raw_t, bool) and math.isfinite(raw_t) else 0.0
    return rows, ts


def _write_cache(state_dir: Path, h: str, rows: list[tuple[str, str]]) -> None:
    cache = state_dir / f"models-{h}.json"
    with contextlib.suppress(OSError):
        state_io.write_json_atomic(cache, {"t": time.time(), "models": [list(r) for r in rows]})


def _is_fresh(ts: float, now: float | None = None) -> bool:
    t = time.time() if now is None else now
    return 0 <= t - ts < MODEL_CACHE_TTL


def _discover_cached(
    state_dir: Path,
    h: str,
    model_re: re.Pattern[str],
    fetch: Callable[[], list[tuple[str, str]]],
    *,
    refresh: bool = False,
    fallback: list[tuple[str, str]] | None = None,
) -> tuple[list[tuple[str, str]], str]:
    """Shared cache -> live -> stale cache -> fallback state machine for provider model discovery."""
    previous, ts = _read_cache(state_dir, h, model_re)
    if not refresh and previous and _is_fresh(ts):
        return previous, "cached"
    live = valid_rows(fetch(), model_re)
    if live:
        _write_cache(state_dir, h, live)
        return live, "live"
    if previous:
        return previous, "stale cache"
    if fallback is not None:
        return list(fallback), "bundled"
    return [], "unavailable"


def _oauth_expired(expires_at: Any) -> bool:
    if not isinstance(expires_at, int | float) or isinstance(expires_at, bool):
        return False
    secs = expires_at / 1000.0 if expires_at > 1e12 else float(expires_at)
    return secs > 0 and secs < time.time()


def _extract_oauth_token(data: Any) -> str | None:
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not isinstance(oauth.get("accessToken"), str):
        return None
    tok = oauth["accessToken"].strip()
    if tok and not _oauth_expired(oauth.get("expiresAt")):
        return tok
    return None


def _claude_api_blocked() -> bool:
    """True when offline tests disable usage/API calls or env routes Claude through a cloud/custom gateway."""
    if os.environ.get("GREENLIGHT_USAGE", "").strip().lower() == "off":
        return True
    if any(os.environ.get(v, "").strip().lower() not in _FALSY_ENV for v in _CLAUDE_CLOUD_VARS):
        return True
    base = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    if base:
        try:
            host = (urllib.parse.urlparse(base).hostname or "").lower()
        except ValueError:
            return True
        if host != "api.anthropic.com":
            return True
    return False


def _keychain_wait_file() -> Path:
    state_dir = _ACTIVE_STATE_DIR.get() or Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight")
    return state_dir / "models-claude-keychain-wait.json"


def _keychain_key(service: str) -> str:
    return hashlib.sha256(service.encode("utf-8")).hexdigest()[:16]


def _valid_cooldown_until(until: Any, now: float) -> bool:
    return (
        isinstance(until, int | float)
        and not isinstance(until, bool)
        and math.isfinite(until)
        and 0 < until - now <= _KEYCHAIN_WAIT
    )


def _keychain_cooled_down(service: str) -> bool:
    data = _read_json_dict(_keychain_wait_file())
    return _valid_cooldown_until(data.get(_keychain_key(service)), time.time())


def _record_keychain_cooldown(service: str) -> None:
    path = _keychain_wait_file()
    data = _read_json_dict(path)
    now = time.time()
    kept = {k: v for k, v in data.items() if _valid_cooldown_until(v, now)}
    kept[_keychain_key(service)] = now + _KEYCHAIN_WAIT
    with contextlib.suppress(OSError):
        state_io.write_json_atomic(path, kept)


def _claude_headers() -> dict[str, str] | None:
    """Resolve read-only Anthropic API or Claude Code OAuth headers without refreshing tokens."""
    if _claude_api_blocked():
        return None
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        return {"x-api-key": api_key, "anthropic-version": _ANTHROPIC_VERSION}
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip() or _claude_oauth_token()
    if not token:
        return None
    return {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": _ANTHROPIC_OAUTH_BETA,
        "anthropic-version": _ANTHROPIC_VERSION,
    }


def _claude_oauth_token() -> str | None:
    """Read Claude Code's OAuth access token from .credentials.json or macOS Keychain."""
    if os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip():
        return None
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if tok := _extract_oauth_token(_read_json_dict(root / ".credentials.json")):
        return tok
    if sys.platform != "darwin":
        return None
    import usage  # noqa: PLC0415

    service = usage.claude_service(root)
    if _keychain_cooled_down(service):
        return None
    try:
        p = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        _record_keychain_cooldown(service)
        return None
    if p.returncode == 44:  # errSecItemNotFound: no Keychain item
        return None
    if p.returncode != 0:  # Deny (128), locked (36), auth failed (51): back off 6h so macOS doesn't nag
        _record_keychain_cooldown(service)
        return None
    with contextlib.suppress(ValueError):
        return _extract_oauth_token(json.loads(p.stdout))
    return None


def _fetch_claude_api() -> list[tuple[str, str]]:
    """Fetch Anthropic's active models from /v1/models (newest first)."""
    headers = _claude_headers()
    if not headers:
        return []
    req = urllib.request.Request(  # noqa: S310 - fixed https URL
        _ANTHROPIC_MODELS_URL,
        headers={"Accept": "application/json", "User-Agent": "greenlight-models", **headers},
    )
    try:
        with _OPENER.open(req, timeout=_HTTP_TIMEOUT) as r:
            payload = json.loads(r.read())
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return []
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    out: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        mid = item["id"].strip()
        raw_label = item.get("display_name")
        label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else mid
        out.append((mid, label))
    return out


def discover_claude(
    state_dir: Path,
    model_re: re.Pattern[str],
    bundled: list[tuple[str, str]],
    *,
    refresh: bool = False,
) -> tuple[list[tuple[str, str]], str]:
    """Discover Claude models live via Anthropic's /v1/models, falling back to cache then bundled."""
    def _fetch() -> list[tuple[str, str]]:
        tok = _ACTIVE_STATE_DIR.set(state_dir)
        try:
            return _fetch_claude_api()
        finally:
            _ACTIVE_STATE_DIR.reset(tok)

    return _discover_cached(state_dir, "claude", model_re, _fetch, refresh=refresh, fallback=bundled)


def _first_nonblank_str(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _fetch_codex_rpc() -> list[tuple[str, str]]:
    """Query `codex app-server` `model/list` JSON-RPC for the latest visible models.

    Returns `[]` on any mid-pagination error or cursor loop so callers preserve a complete stale cache
    instead of overwriting it with truncated partial pages.
    """
    import usage  # noqa: PLC0415

    env = usage._codex_env(None)
    rows: list[tuple[str, str]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_CODEX_MAX_PAGES):
        params: dict[str, Any] = {"includeHidden": False}
        if cursor:
            params["cursor"] = cursor
        kind, res = usage._codex_rpc(env, "model/list", params, timeout=10)
        if kind != "ok" or not isinstance(res, dict):
            return []
        items = res.get("data")
        if not isinstance(items, list):
            return []
        for item in items:
            if not isinstance(item, dict) or item.get("hidden") is True:
                continue
            slug = _first_nonblank_str(item, "model", "id")
            if not slug:
                continue
            label = _first_nonblank_str(item, "displayName", "display_name") or slug
            rows.append((slug, label))
        next_cursor = res.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return rows
        if next_cursor in seen_cursors:
            return []
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return []


def discover_codex(
    state_dir: Path,
    model_re: re.Pattern[str],
    codex_cache_fn: Callable[[], list[dict[str, Any]]],
    codex_path_fn: Callable[[], Path],
    *,
    refresh: bool = False,
) -> tuple[list[tuple[str, str]], str]:
    """Discover Codex models from ~/.codex/models_cache.json or cached RPC when fresh, else `codex app-server`."""
    raw_cache = codex_cache_fn()
    cache_rows = valid_rows(
        [(m["slug"], _first_nonblank_str(m, "display_name") or m["slug"])
         for m in raw_cache if m.get("visibility", "list") == "list"],
        model_re,
    )
    try:
        cache_mtime = codex_path_fn().stat().st_mtime
    except OSError:
        cache_mtime = 0.0
    previous, ts = _read_cache(state_dir, "codex", model_re)

    if not refresh:
        fresh: list[tuple[float, list[tuple[str, str]]]] = []
        if cache_rows and _is_fresh(cache_mtime):
            fresh.append((cache_mtime, cache_rows))
        if previous and _is_fresh(ts):
            fresh.append((ts, previous))
        if fresh:
            return max(fresh, key=lambda item: item[0])[1], "cached"
        if raw_cache and not cache_rows and _is_fresh(cache_mtime):
            return [], "unavailable"

    live = valid_rows(_fetch_codex_rpc(), model_re)
    if live:
        _write_cache(state_dir, "codex", live)
        return live, "live"
    stale = [(t, rows) for t, rows in ((cache_mtime, cache_rows), (ts, previous)) if rows]
    if stale:
        return max(stale, key=lambda item: item[0])[1], "stale cache"
    return [], "unavailable"


def _extract_gemini_json_rows(data: Any) -> list[tuple[str, str]]:
    if isinstance(data, dict):
        data = data.get("models") if isinstance(data.get("models"), list) else data.get("data")
    if not isinstance(data, list):
        return []
    out: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        slug = _first_nonblank_str(item, "id", "modelId")
        if not slug:
            continue
        label = _first_nonblank_str(item, "displayName", "name") or slug
        out.append((slug, label))
    return out


def parse_gemini_models(text: str) -> list[tuple[str, str]]:
    """Parse `gemini models -o json` output, with fallback for text output."""
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        return []
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(cleaned):
        next_arr = cleaned.find("[", pos)
        next_obj = cleaned.find("{", pos)
        starts = [i for i in (next_arr, next_obj) if i != -1]
        if not starts:
            break
        idx = min(starts)
        try:
            data, end = decoder.raw_decode(cleaned, idx)
        except ValueError:
            pos = idx + 1
            continue
        if rows := _extract_gemini_json_rows(data):
            return rows
        pos = end
    return [
        (m.group(1), m.group(2).strip() or m.group(1))
        for line in cleaned.splitlines()
        if (m := _GEMINI_TEXT_ROW_RE.match(line.strip()))
    ]


def _probe_gemini_has_models(
    binary_path: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    try:
        result = run_fn(
            [binary_path, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_CLI_TIMEOUT,
            cwd=Path.home(),
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and bool(_GEMINI_MODELS_HELP_RE.search(strip_ansi(result.stdout or "")))


@functools.lru_cache(maxsize=8)
def _cached_gemini_has_models(binary_path: str) -> bool:
    return _probe_gemini_has_models(binary_path, subprocess.run)


def discover_gemini(
    state_dir: Path,
    model_re: re.Pattern[str],
    binary_fn: Callable[[str], str],
    *,
    refresh: bool = False,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[list[tuple[str, str]], str]:
    """Discover Gemini CLI models via `gemini models -o json` when `--help` advertises `models`."""
    def _fetch() -> list[tuple[str, str]]:
        b = binary_fn("gemini")
        has_subcmd = _cached_gemini_has_models(b) if run_fn is subprocess.run else _probe_gemini_has_models(b, run_fn)
        if not has_subcmd:
            return []
        for cmd in ([b, "models", "-o", "json"], [b, "models"]):
            try:
                result = run_fn(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_CLI_TIMEOUT,
                    cwd=Path.home(),
                )
            except (OSError, UnicodeError, subprocess.SubprocessError):
                return []
            if result.returncode == 0:
                rows = valid_rows(parse_gemini_models(result.stdout), model_re)
                if rows:
                    return rows
        return []

    return _discover_cached(state_dir, "gemini", model_re, _fetch, refresh=refresh, fallback=GEMINI_FALLBACK_MODELS)


def cli_rows(h: str, text: str) -> list[tuple[str, str]]:
    """Parse stdout of `agy models`, `opencode models`, or `pi --list-models`."""
    out: list[tuple[str, str]] = []
    for line in strip_ansi(text).splitlines():
        if h == "agy":
            slug, sep, label = line.partition("\t")
            if sep:
                out.append((slug.strip(), label.strip() or slug.strip()))
        elif h == "opencode":
            if "/" in line:
                tok = line.strip()
                out.append((tok, tok))
        else:  # pi --list-models: provider, model, context, ...
            cols = line.split()
            if len(cols) >= 3 and cols[0].lower() != "provider" and cols[2][:1].isdigit():
                slug = "/".join(cols[:2])
                out.append((slug, slug))
    return out


def discover_cli(
    h: str,
    state_dir: Path,
    model_re: re.Pattern[str],
    binary_fn: Callable[[str], str],
    *,
    refresh: bool = False,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[list[tuple[str, str]], str]:
    """Discover models via a harness's own CLI subcommand (`agy`, `opencode`, `pi`)."""
    def _fetch() -> list[tuple[str, str]]:
        b = binary_fn(h)
        cmds = (
            [[b, "models", "--refresh"], [b, "models"]]
            if h == "opencode" and refresh
            else [[b, "--list-models" if h == "pi" else "models"]]
        )
        for cmd in cmds:
            try:
                result = run_fn(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_CLI_TIMEOUT,
                    cwd=Path.home(),
                )
            except subprocess.TimeoutExpired:
                continue
            except (OSError, UnicodeError, subprocess.SubprocessError):
                return []
            if result.returncode == 0:
                rows = valid_rows(cli_rows(h, result.stdout), model_re)
                if rows:
                    return rows
        return []

    return _discover_cached(state_dir, h, model_re, _fetch, refresh=refresh)
