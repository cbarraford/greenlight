"""Tests for dynamic per-provider model discovery (`scripts/harness_models.py`)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    import greenlight
    import harness

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setattr(harness, "CONFIG", {"harnesses": {}})
    harness.clear_caches()
    return tmp_path


class _FakeHTTPResp:
    def __init__(self, payload: object) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode())

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_claude_discovers_live_models_via_api_and_caches(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness
    import harness_models

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    seen_headers: list[dict[str, str]] = []

    def fake_open(req: object, timeout: float = 0) -> _FakeHTTPResp:
        seen_headers.append(dict(req.header_items()))  # type: ignore[attr-defined]
        return _FakeHTTPResp({
            "data": [
                {"id": "claude-opus-6", "display_name": "Claude Opus 6"},
                {"id": "claude-sonnet-6", "display_name": "Claude Sonnet 6"},
                {"id": "--bad-flag", "display_name": "Bad"},
            ]
        })

    monkeypatch.setattr(harness_models._OPENER, "open", fake_open)
    rows, src = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS)
    assert src == "live"
    assert rows == [("claude-opus-6", "Claude Opus 6"), ("claude-sonnet-6", "Claude Sonnet 6")]
    assert seen_headers[0].get("X-api-key") == "sk-ant-test-key"

    # Second call uses fresh disk cache without hitting the API again
    rows2, src2 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS)
    assert src2 == "cached" and rows2 == rows and len(seen_headers) == 1

    # refresh=True bypasses the disk cache
    rows3, src3 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src3 == "live" and rows3 == rows and len(seen_headers) == 2

    # When API fails after a prior cache, falls back to stale cache
    monkeypatch.setattr(harness_models._OPENER, "open", lambda *a, **kw: (_ for _ in ()).throw(OSError("offline")))
    rows4, src4 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src4 == "stale cache" and rows4 == rows


def test_claude_oauth_credentials_and_bundled_fallback(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness
    import harness_models

    claude_dir = isolated / "claude"
    claude_dir.mkdir()
    future_ms = int((time.time() + 3600) * 1000)
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "oauth-live-tok", "expiresAt": future_ms}
    }))
    seen_headers: list[dict[str, str]] = []

    def fake_open(req: object, timeout: float = 0) -> _FakeHTTPResp:
        seen_headers.append(dict(req.header_items()))  # type: ignore[attr-defined]
        return _FakeHTTPResp({"data": [{"id": "claude-fable-6", "display_name": "Claude Fable 6"}]})

    monkeypatch.setattr(harness_models._OPENER, "open", fake_open)
    rows, src = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS)
    assert src == "live" and rows == [("claude-fable-6", "Claude Fable 6")]
    assert seen_headers[0].get("Authorization") == "Bearer oauth-live-tok"
    assert seen_headers[0].get("Anthropic-beta") == "oauth-2025-04-20"

    # Expired token + no cache -> falls back to bundled CLAUDE_MODELS
    (isolated / "models-claude.json").unlink()
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "expired-tok", "expiresAt": 1000}
    }))
    monkeypatch.setattr(harness_models.sys, "platform", "linux")  # skip macOS Keychain in test
    rows_fb, src_fb = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS)
    assert src_fb == "bundled" and rows_fb == harness.CLAUDE_MODELS


def test_codex_refreshes_via_rpc_when_cache_stale_or_refresh(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness
    import harness_models
    import usage

    codex_dir = isolated / "codex"
    codex_dir.mkdir()
    cache = codex_dir / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-6-old", "display_name": "GPT-6 Old"}]}))
    os.utime(cache, (1, 1))  # stale

    pages = [
        ("ok", {"data": [{"model": "gpt-7-nova", "displayName": "GPT-7 Nova", "hidden": False},
                         {"model": "gpt-secret", "displayName": "Secret", "hidden": True}], "nextCursor": "p2"}),
        ("ok", {"data": [{"id": "gpt-7-mini", "displayName": "GPT-7 Mini"}], "nextCursor": None}),
    ]
    rpc_calls: list[dict[str, object]] = []

    def fake_rpc(env: object, method: str, params: dict[str, object] | None = None, timeout: int = 10) -> tuple[str, object]:
        assert method == "model/list"
        rpc_calls.append(dict(params or {}))
        return pages[len(rpc_calls) - 1]

    monkeypatch.setattr(usage, "_codex_rpc", fake_rpc)
    rows, src = harness_models.discover_codex(isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path)
    assert src == "live"
    assert rows == [("gpt-7-nova", "GPT-7 Nova"), ("gpt-7-mini", "GPT-7 Mini")]
    assert len(rpc_calls) == 2 and rpc_calls[1].get("cursor") == "p2"

    # Cached result returned on next call without RPC
    rows2, src2 = harness_models.discover_codex(isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path)
    assert src2 == "cached" and rows2 == rows and len(rpc_calls) == 2


def test_gemini_discovers_json_and_text_models(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness
    import harness_models

    payload = json.dumps([
        {"id": "auto", "displayName": "Auto"},
        {"id": "gemini-4.5-pro", "displayName": "gemini-4.5-pro"},
        {"modelId": "gemini-4.5-flash", "name": "Gemini 4.5 Flash"},
    ])
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"\x1b[32m{payload}\x1b[0m", stderr="")

    rows, src = harness_models.discover_gemini(isolated, harness.MODEL_RE, lambda _: "gemini", run_fn=fake_run)
    assert src == "live"
    assert rows == [("auto", "Auto"), ("gemini-4.5-pro", "gemini-4.5-pro"), ("gemini-4.5-flash", "Gemini 4.5 Flash")]
    assert calls == [["gemini", "models", "-o", "json"]]

    # Text fallback parser works too
    text_out = "Available Gemini Models:\n\nauto (Auto)\n  Description: x\n\ngemini-5-pro (Gemini 5 Pro)\n"
    assert harness_models.parse_gemini_models(text_out) == [("auto", "Auto"), ("gemini-5-pro", "Gemini 5 Pro")]

    # harness.models() labels gemini-* models with " · gemini" so they stay distinct from agy in the Google tab
    monkeypatch.setattr(harness, "installed", lambda h: h == "gemini")
    ms = {m["id"]: m for m in harness.models()}
    assert ms["gemini:gemini-4.5-pro"]["name"] == "gemini-4.5-pro · gemini"
    assert ms["gemini:auto"]["name"] == "Auto"


def test_opencode_refresh_falls_back_when_flag_unsupported(isolated: Path) -> None:
    import harness
    import harness_models

    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        if "--refresh" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="unknown flag")
        return subprocess.CompletedProcess(cmd, 0, stdout="\x1b[1mvendor/new-model\x1b[0m\n", stderr="")

    rows, src = harness_models.discover_cli("opencode", isolated, harness.MODEL_RE, lambda _: "opencode", refresh=True, run_fn=fake_run)
    assert src == "live" and rows == [("vendor/new-model", "vendor/new-model")]
    assert seen == [["opencode", "models", "--refresh"], ["opencode", "models"]]


def test_parallel_models_preserves_canonical_order(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness

    monkeypatch.setattr(harness, "installed", lambda h: h in ("claude", "codex", "gemini"))
    monkeypatch.setattr(
        harness,
        "_catalog",
        lambda h, *, refresh=False: ([(f"{h}-m1", f"{h} M1")], "live" if refresh else "cached"),
    )
    out = harness.models(refresh=True)
    harnesses_order = [m["harness"] for m in out if m["id"] in harness.H]
    assert harnesses_order == ["claude", "codex", "gemini"]
    assert all(m["source"] == "live" for m in out)
