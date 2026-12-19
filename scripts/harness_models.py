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
  gemini    `gemini models -o json` (with text fallback); fallback: stale cache -> GEMINI_FALLBACK_MODELS
  opencode  `opencode models` (`--refresh` when refresh=True); fallback: stale cache -> unavailable
  pi        `pi --list-models`; fallback: stale cache -> unavailable
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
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

GEMINI_FALLBACK_MODELS: list[tuple[str, str]] = [
    ("auto", "Auto"),
    ("pro", "Pro"),
    ("flash", "Flash"),
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_GEMINI_TEXT_ROW_RE = re.compile(r"^([A-Za-z0-9][\w.:/-]{0,79})\s+\(([^)]+)\)\s*$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward Authorization or API-key headers across HTTP 3xx redirects."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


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


def _read_cache(state_dir: Path, h: str, model_re: re.Pattern[str]) -> tuple[list[tuple[str, str]], float]:
    """Return `(rows, timestamp)` from `models-<h>.json`, or `([], 0.0)`."""
    cache = state_dir / f"models-{h}.json"
    try:
        with cache.open() as f:
            d = json.load(f)
        rows = valid_rows(d.get("models"), model_re) if isinstance(d, dict) else []
        ts = float(d.get("t", 0.0)) if isinstance(d, dict) and isinstance(d.get("t"), int | float) else 0.0
        return rows, ts
    except (OSError, ValueError, TypeError):
        return [], 0.0


def _write_cache(state_dir: Path, h: str, rows: list[tuple[str, str]]) -> None:
    cache = state_dir / f"models-{h}.json"
    with contextlib.suppress(OSError):
        state_io.write_json_atomic(cache, {"t": time.time(), "models": [list(r) for r in rows]})


def _is_fresh(ts: float, now: float | None = None) -> bool:
    t = time.time() if now is None else now
    return 0 <= t - ts < MODEL_CACHE_TTL


def _oauth_expired(expires_at: Any) -> bool:
    if not isinstance(expires_at, int | float) or isinstance(expires_at, bool):
        return False
    secs = expires_at / 1000.0 if expires_at > 1e12 else float(expires_at)
    return secs > 0 and secs < time.time()


def _claude_headers() -> dict[str, str] | None:
    """Resolve read-only Anthropic API or Claude Code OAuth headers without refreshing tokens."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        return {"x-api-key": api_key, "anthropic-version": _ANTHROPIC_VERSION}
    env_oauth = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if env_oauth:
        return {
            "Authorization": f"Bearer {env_oauth}",
            "anthropic-beta": _ANTHROPIC_OAUTH_BETA,
            "anthropic-version": _ANTHROPIC_VERSION,
        }
    token = _claude_oauth_token()
    if not token:
        return None
    return {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": _ANTHROPIC_OAUTH_BETA,
        "anthropic-version": _ANTHROPIC_VERSION,
    }


def _claude_oauth_token() -> str | None:
    """Read Claude Code's OAuth access token from .credentials.json or macOS Keychain."""
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    oauth = _read_json_dict(root / ".credentials.json").get("claudeAiOauth")
    if isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str) and oauth["accessToken"].strip():
        if not _oauth_expired(oauth.get("expiresAt")):
            return oauth["accessToken"].strip()
    if sys.platform != "darwin":
        return None
    import usage  # noqa: PLC0415

    service = usage.claude_service(root)
    try:
        p = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    with contextlib.suppress(ValueError):
        data = json.loads(p.stdout)
        kc_oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
        if isinstance(kc_oauth, dict) and isinstance(kc_oauth.get("accessToken"), str):
            tok = kc_oauth["accessToken"].strip()
            if tok and not _oauth_expired(kc_oauth.get("expiresAt")):
                return tok
    return None


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        with path.open() as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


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
    previous, ts = _read_cache(state_dir, "claude", model_re)
    if not refresh and previous and _is_fresh(ts):
        return previous, "cached"
    live = valid_rows(_fetch_claude_api(), model_re)
    if live:
        _write_cache(state_dir, "claude", live)
        return live, "live"
    if previous:
        return previous, "stale cache"
    return list(bundled), "bundled"


def _fetch_codex_rpc() -> list[tuple[str, str]]:
    """Query `codex app-server` `model/list` JSON-RPC for the latest visible models."""
    import usage  # noqa: PLC0415

    env = usage._codex_env(None)
    rows: list[tuple[str, str]] = []
    cursor: str | None = None
    for _ in range(_CODEX_MAX_PAGES):
        params: dict[str, Any] = {"includeHidden": False}
        if cursor:
            params["cursor"] = cursor
        kind, res = usage._codex_rpc(env, "model/list", params, timeout=10)
        if kind != "ok" or not isinstance(res, dict):
            return rows
        items = res.get("data")
        if not isinstance(items, list):
            return rows
        for item in items:
            if not isinstance(item, dict) or item.get("hidden") is True:
                continue
            slug = item.get("model") if isinstance(item.get("model"), str) else item.get("id")
            if not isinstance(slug, str) or not slug.strip():
                continue
            label = item.get("displayName") or item.get("display_name") or slug
            rows.append((slug.strip(), str(label).strip() or slug.strip()))
        next_cursor = res.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        cursor = next_cursor
    return rows


def discover_codex(
    state_dir: Path,
    model_re: re.Pattern[str],
    codex_cache_fn: Callable[[], list[dict[str, Any]]],
    codex_path_fn: Callable[[], Path],
    *,
    refresh: bool = False,
) -> tuple[list[tuple[str, str]], str]:
    """Discover Codex models from ~/.codex/models_cache.json when fresh, else `codex app-server`."""
    raw_cache = codex_cache_fn()
    cache_rows = valid_rows(
        [(m["slug"], m.get("display_name") or m["slug"]) for m in raw_cache if m.get("visibility", "list") == "list"],
        model_re,
    )
    try:
        cache_mtime = codex_path_fn().stat().st_mtime
    except OSError:
        cache_mtime = 0.0
    if not refresh and raw_cache and _is_fresh(cache_mtime):
        return cache_rows, "cached" if cache_rows else "unavailable"

    previous, ts = _read_cache(state_dir, "codex", model_re)
    if not refresh and previous and _is_fresh(ts):
        return previous, "cached"

    live = valid_rows(_fetch_codex_rpc(), model_re)
    if live:
        _write_cache(state_dir, "codex", live)
        return live, "live"
    if cache_rows:
        return cache_rows, "stale cache"
    if previous:
        return previous, "stale cache"
    return [], "unavailable"


def parse_gemini_models(text: str) -> list[tuple[str, str]]:
    """Parse `gemini models -o json` output, with fallback for text output."""
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        return []
    with contextlib.suppress(ValueError):
        data = json.loads(cleaned)
        if isinstance(data, list):
            out: list[tuple[str, str]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                slug = item.get("id") or item.get("modelId")
                if not isinstance(slug, str) or not slug.strip():
                    continue
                label = item.get("displayName") or item.get("name") or slug
                out.append((slug.strip(), str(label).strip() or slug.strip()))
            if out:
                return out
    out = []
    for line in cleaned.splitlines():
        if m := _GEMINI_TEXT_ROW_RE.match(line.strip()):
            out.append((m.group(1), m.group(2).strip() or m.group(1)))
    return out


def discover_gemini(
    state_dir: Path,
    model_re: re.Pattern[str],
    binary_fn: Callable[[str], str],
    *,
    refresh: bool = False,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[list[tuple[str, str]], str]:
    """Discover Gemini CLI models via `gemini models -o json`, falling back to cache then bundled."""
    previous, ts = _read_cache(state_dir, "gemini", model_re)
    if not refresh and previous and _is_fresh(ts):
        return previous, "cached"
    rows: list[tuple[str, str]] = []
    try:
        result = run_fn(
            [binary_fn("gemini"), "models", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=_CLI_TIMEOUT,
            cwd=Path.home(),
        )
        if result.returncode == 0:
            rows = valid_rows(parse_gemini_models(result.stdout), model_re)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        rows = []
    if rows:
        _write_cache(state_dir, "gemini", rows)
        return rows, "live"
    if previous:
        return previous, "stale cache"
    return list(GEMINI_FALLBACK_MODELS), "bundled"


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
    previous, ts = _read_cache(state_dir, h, model_re)
    if not refresh and previous and _is_fresh(ts):
        return previous, "cached"
    b = binary_fn(h)
    cmds = (
        [[b, "models", "--refresh"], [b, "models"]]
        if h == "opencode" and refresh
        else [[b, "--list-models" if h == "pi" else "models"]]
    )
    rows: list[tuple[str, str]] = []
    for cmd in cmds:
        try:
            result = run_fn(cmd, capture_output=True, text=True, timeout=_CLI_TIMEOUT, cwd=Path.home())
            if result.returncode == 0:
                rows = valid_rows(cli_rows(h, result.stdout), model_re)
                if rows:
                    break
        except (OSError, UnicodeError, subprocess.SubprocessError):
            rows = []
    if not rows:
        return previous, "stale cache" if previous else "unavailable"
    _write_cache(state_dir, h, rows)
    return rows, "live"
