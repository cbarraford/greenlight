"""Tests for dynamic per-provider model discovery (`scripts/harness_models.py`)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CODEX_API_KEY",
        "GREENLIGHT_USAGE",
        "OPENAI_API_KEY",
    ):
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


def test_no_redirect_refuses_3xx() -> None:
    import harness_models

    handler = harness_models._NoRedirect()
    req = urllib.request.Request("https://api.anthropic.com/v1/models", headers={"x-api-key": "secret"})
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/v1/models") is None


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


def test_claude_blocks_non_anthropic_base_url_and_cloud_providers(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness
    import harness_models

    opened: list[object] = []

    def fake_open(req: object, timeout: float = 0) -> _FakeHTTPResp:
        opened.append(req)
        return _FakeHTTPResp({"data": [{"id": "claude-opus-6", "display_name": "Claude Opus 6"}]})

    monkeypatch.setattr(harness_models._OPENER, "open", fake_open)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-gateway-secret")

    # Corporate gateway / LiteLLM base URL must never leak ANTHROPIC_API_KEY to api.anthropic.com
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.internal.example/anthropic")
    rows, src = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src == "bundled" and rows == harness.CLAUDE_MODELS and not opened

    # Cloud provider auth (Bedrock / Vertex / Foundry) skips api.anthropic.com too
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    rows2, src2 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src2 == "bundled" and rows2 == harness.CLAUDE_MODELS and not opened

    # Malformed ANTHROPIC_BASE_URL (with cloud vars cleared) hits urlparse ValueError and fails closed
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://[bad")
    rows_bad, src_bad = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_bad == "bundled" and rows_bad == harness.CLAUDE_MODELS and not opened

    # Explicit api.anthropic.com base URL is still permitted
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    rows3, src3 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src3 == "live" and rows3 == [("claude-opus-6", "Claude Opus 6")] and len(opened) == 1


def test_claude_oauth_env_credentials_keychain_and_backoff(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness
    import harness_models

    seen_headers: list[dict[str, str]] = []

    def fake_open(req: object, timeout: float = 0) -> _FakeHTTPResp:
        seen_headers.append(dict(req.header_items()))  # type: ignore[attr-defined]
        return _FakeHTTPResp({"data": [{"id": "claude-fable-6", "display_name": "Claude Fable 6"}]})

    monkeypatch.setattr(harness_models._OPENER, "open", fake_open)

    # 1. CLAUDE_CODE_OAUTH_TOKEN env var sends OAuth Bearer headers
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "env-oauth-tok")
    rows, src = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src == "live" and rows == [("claude-fable-6", "Claude Fable 6")]
    assert seen_headers[-1].get("Authorization") == "Bearer env-oauth-tok"
    assert seen_headers[-1].get("Anthropic-beta") == "oauth-2025-04-20"
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    (isolated / "models-claude.json").unlink()

    # 2. .credentials.json OAuth token
    claude_dir = isolated / "claude"
    claude_dir.mkdir()
    future_ms = int((time.time() + 3600) * 1000)
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "oauth-live-tok", "expiresAt": future_ms}
    }))
    rows2, src2 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS)
    assert src2 == "live" and rows2 == [("claude-fable-6", "Claude Fable 6")]
    assert seen_headers[-1].get("Authorization") == "Bearer oauth-live-tok"

    # ANTHROPIC_AUTH_TOKEN skips consumer .credentials.json and Keychain consistently
    (isolated / "models-claude.json").unlink()
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "enterprise-bearer-tok")
    rows_ent, src_ent = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_ent == "bundled" and rows_ent == harness.CLAUDE_MODELS
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN")

    # 3. Expired .credentials.json + darwin Keychain fallback (valid, expired, rc=44 no-cooldown, rc=128 cooldown)
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "expired-tok", "expiresAt": 1000}
    }))
    monkeypatch.setattr(harness_models.sys, "platform", "darwin")
    kc_calls: list[list[str]] = []
    kc_responses = [
        subprocess.CompletedProcess(
            ["security"], 0,
            stdout=json.dumps({"claudeAiOauth": {"accessToken": "kc-live-tok", "expiresAt": future_ms}}),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["security"], 0,
            stdout=json.dumps({"claudeAiOauth": {"accessToken": "kc-expired", "expiresAt": 1000}}),
            stderr="",
        ),
        subprocess.CompletedProcess(["security"], 44, stdout="", stderr="SecKeychainSearchCopyNext: item not found"),
        subprocess.CompletedProcess(["security"], 128, stdout="", stderr="User interaction is not allowed"),
    ]

    def fake_security(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        assert kw.get("stdin") == subprocess.DEVNULL
        kc_calls.append(cmd)
        return kc_responses[len(kc_calls) - 1]

    monkeypatch.setattr(harness_models.subprocess, "run", fake_security)
    rows_kc, src_kc = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_kc == "live" and rows_kc == [("claude-fable-6", "Claude Fable 6")]
    assert seen_headers[-1].get("Authorization") == "Bearer kc-live-tok"

    # Expired Keychain token falls back to bundled when no cache exists
    (isolated / "models-claude.json").unlink()
    rows_exp, src_exp = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_exp == "bundled" and rows_exp == harness.CLAUDE_MODELS

    # rc=44 (not found) does NOT record cooldown, so the next call still probes `security`
    rows_44, src_44 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_44 == "bundled" and rows_44 == harness.CLAUDE_MODELS and len(kc_calls) == 3

    # rc=128 Deny records 6h cooldown so subsequent calls don't re-invoke `security`
    rows_deny1, src_deny1 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_deny1 == "bundled" and rows_deny1 == harness.CLAUDE_MODELS and len(kc_calls) == 4
    rows_deny2, src_deny2 = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src_deny2 == "bundled" and rows_deny2 == harness.CLAUDE_MODELS and len(kc_calls) == 4

    # Far-future (clock-skewed) or non-finite cooldown and non-finite cache timestamps are ignored safely
    (isolated / "models-claude-keychain-wait.json").write_text(json.dumps({
        harness_models._keychain_key(kc_calls[0][3]): time.time() + harness_models._KEYCHAIN_WAIT + 3600
    }))
    assert not harness_models._keychain_cooled_down(kc_calls[0][3])
    (isolated / "models-claude.json").write_text('{"t": Infinity, "models": [["claude-opus-6", "Opus 6"]]}')
    assert harness_models._read_cache(isolated, "claude", harness.MODEL_RE) == ([("claude-opus-6", "Opus 6")], 0.0)


def test_codex_rpc_refresh_cache_precedence_and_partial_pagination(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness
    import harness_models
    import usage

    codex_dir = isolated / "codex"
    codex_dir.mkdir()
    cache = codex_dir / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-6-old", "display_name": "GPT-6 Old"}]}))
    # Fresh models_cache.json (30s ago) must still be bypassed on refresh=True
    cache_t = time.time() - 30
    os.utime(cache, (cache_t, cache_t))

    pages: list[tuple[str, object]] = [
        ("ok", {"data": [{"model": "gpt-7-nova", "displayName": "GPT-7 Nova", "hidden": False},
                         {"model": "gpt-secret", "displayName": "Secret", "hidden": True}], "nextCursor": "p2"}),
        ("ok", {"data": [{"model": "", "id": "gpt-7-mini", "displayName": "GPT-7 Mini"}], "nextCursor": None}),
    ]
    rpc_calls: list[dict[str, object]] = []

    def fake_rpc(env: object, method: str, params: dict[str, object] | None = None, timeout: int = 10) -> tuple[str, object]:
        assert method == "model/list"
        rpc_calls.append(dict(params or {}))
        return pages.pop(0)

    monkeypatch.setattr(usage, "_codex_rpc", fake_rpc)
    rows, src = harness_models.discover_codex(
        isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path, refresh=True
    )
    assert src == "live"
    assert rows == [("gpt-7-nova", "GPT-7 Nova"), ("gpt-7-mini", "GPT-7 Mini")]
    assert len(rpc_calls) == 2 and rpc_calls[1].get("cursor") == "p2"

    # Non-refresh call prefers newer models-codex.json over older (still-fresh) models_cache.json
    rows2, src2 = harness_models.discover_codex(isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path)
    assert src2 == "cached" and rows2 == rows and len(rpc_calls) == 2

    # Mid-pagination failure must NOT overwrite models-codex.json with truncated page-1 rows,
    # and stale fallback must prefer newer models-codex.json over older models_cache.json
    pages.extend([
        ("ok", {"data": [{"model": "gpt-8-partial", "displayName": "Partial Only"}], "nextCursor": "p2"}),
        ("error", "timeout"),
    ])
    rows3, src3 = harness_models.discover_codex(
        isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path, refresh=True
    )
    assert src3 == "stale cache" and rows3 == rows

    # Repeated nextCursor loop aborts cleanly instead of overwriting disk cache
    pages.extend([
        ("ok", {"data": [{"model": "gpt-8-loop", "displayName": "Loop"}], "nextCursor": "same"}),
        ("ok", {"data": [{"model": "gpt-8-loop2", "displayName": "Loop2"}], "nextCursor": "same"}),
    ])
    rows4, src4 = harness_models.discover_codex(
        isolated, harness.MODEL_RE, harness._codex_cache, harness._codex_path, refresh=True
    )
    assert src4 == "stale cache" and rows4 == rows


def test_gemini_discovers_json_text_wrappers_and_gates_on_help(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness
    import harness_models

    payload = json.dumps({
        "models": [
            {"id": "auto", "displayName": "Auto"},
            {"id": "gemini-4.5-pro", "displayName": "gemini-4.5-pro"},
            {"modelId": "gemini-4.5-flash", "name": "Gemini 4.5 Flash"},
        ]
    })
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        assert kw.get("stdin") == subprocess.DEVNULL
        calls.append(cmd)
        if cmd[-1] == "--help":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Commands:\n"
                    "  gemini extensions <command>  Manage Gemini CLI extensions.\n"
                    "  gemini models [command]      Manage or list Gemini models.\n"
                    "  gemini [query..]             Launch Gemini CLI  [default]\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f'[INFO] Loading credentials...\n{{"level":"info"}}\n\x1b[32m{payload}\x1b(B\x1b[0m\nUpdate available\n',
            stderr="",
        )

    rows, src = harness_models.discover_gemini(isolated, harness.MODEL_RE, lambda _: "gemini", run_fn=fake_run)
    assert src == "live"
    assert rows == [("auto", "Auto"), ("gemini-4.5-pro", "gemini-4.5-pro"), ("gemini-4.5-flash", "Gemini 4.5 Flash")]
    assert calls == [["gemini", "--help"], ["gemini", "models", "-o", "json"]]

    # Text fallback when `-o json` exits non-zero (also accepts `<command>` arg form in --help)
    text_calls: list[list[str]] = []
    text_out = "Available Gemini Models:\n\nauto (Auto)\n  Description: x\n\ngemini-5-pro (Gemini 5 Pro)\n"

    def fake_text_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        text_calls.append(cmd)
        if cmd[-1] == "--help":
            return subprocess.CompletedProcess(cmd, 0, stdout="Commands:\n  models <command>  List models\n", stderr="")
        if "-o" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="unknown option -o")
        return subprocess.CompletedProcess(cmd, 0, stdout=text_out, stderr="")

    rows_txt, src_txt = harness_models.discover_gemini(
        isolated, harness.MODEL_RE, lambda _: "gemini", refresh=True, run_fn=fake_text_run
    )
    assert src_txt == "live" and rows_txt == [("auto", "Auto"), ("gemini-5-pro", "Gemini 5 Pro")]
    assert text_calls == [["gemini", "--help"], ["gemini", "models", "-o", "json"], ["gemini", "models"]]

    # Older gemini CLI without `models` subcommand (even with wrapped option prose starting with `models`)
    # must NOT run `gemini models` (avoiding a headless LLM turn)
    (isolated / "models-gemini.json").unlink()
    old_calls: list[list[str]] = []

    def fake_old_gemini(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        old_calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="Usage: gemini [query..]\nOptions:\n  -m, --model  Select model.\n               models include pro and flash.\n",
            stderr="",
        )

    rows_old, src_old = harness_models.discover_gemini(
        isolated, harness.MODEL_RE, lambda _: "gemini", refresh=True, run_fn=fake_old_gemini
    )
    assert src_old == "bundled" and rows_old == harness_models.GEMINI_FALLBACK_MODELS
    assert old_calls == [["gemini", "--help"]]

    # Non-zero `--help` exit rejects `models` even if stdout mentions it
    err_calls: list[list[str]] = []

    def fake_help_err(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        err_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="  gemini models  List available models\n", stderr="err")

    rows_err, src_err = harness_models.discover_gemini(
        isolated, harness.MODEL_RE, lambda _: "gemini", refresh=True, run_fn=fake_help_err
    )
    assert src_err == "bundled" and rows_err == harness_models.GEMINI_FALLBACK_MODELS
    assert err_calls == [["gemini", "--help"]]

    # harness.models() labels gemini-* models with " · gemini" so they stay distinct from agy in the Google tab
    (isolated / "models-gemini.json").write_text(json.dumps({
        "t": time.time(),
        "models": [["auto", "Auto"], ["gemini-4.5-pro", "gemini-4.5-pro"]],
    }))
    monkeypatch.setattr(harness, "installed", lambda h: h == "gemini")
    ms = {m["id"]: m for m in harness.models()}
    assert ms["gemini:gemini-4.5-pro"]["name"] == "gemini-4.5-pro · gemini"
    assert ms["gemini:auto"]["name"] == "Auto"


def test_opencode_refresh_falls_back_when_flag_unsupported(isolated: Path) -> None:
    import harness
    import harness_models

    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        assert kw.get("stdin") == subprocess.DEVNULL
        seen.append(cmd)
        if "--refresh" in cmd:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="unknown flag")
        return subprocess.CompletedProcess(cmd, 0, stdout="\x1b[1mvendor/new-model\x1b(B\x1b[0m\n", stderr="")

    rows, src = harness_models.discover_cli("opencode", isolated, harness.MODEL_RE, lambda _: "opencode", refresh=True, run_fn=fake_run)
    assert src == "live" and rows == [("vendor/new-model", "vendor/new-model")]
    assert seen == [["opencode", "models", "--refresh"], ["opencode", "models"]]

    # Timeout on `--refresh` falls back to plain `opencode models` even with no prior cache
    (isolated / "models-opencode.json").unlink()
    seen_refresh_timeout: list[list[str]] = []

    def fake_refresh_timeout(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_refresh_timeout.append(cmd)
        if "--refresh" in cmd:
            raise subprocess.TimeoutExpired(cmd, 15)
        return subprocess.CompletedProcess(cmd, 0, stdout="vendor/cached-local\n", stderr="")

    rows_rt, src_rt = harness_models.discover_cli(
        "opencode", isolated, harness.MODEL_RE, lambda _: "opencode", refresh=True, run_fn=fake_refresh_timeout
    )
    assert src_rt == "live" and rows_rt == [("vendor/cached-local", "vendor/cached-local")]
    assert seen_refresh_timeout == [["opencode", "models", "--refresh"], ["opencode", "models"]]

    # If both `--refresh` and plain `opencode models` time out, fall back to stale cache
    seen_both_timeout: list[list[str]] = []

    def fake_both_timeout(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_both_timeout.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 15)

    rows_bt, src_bt = harness_models.discover_cli(
        "opencode", isolated, harness.MODEL_RE, lambda _: "opencode", refresh=True, run_fn=fake_both_timeout
    )
    assert src_bt == "stale cache" and rows_bt == rows_rt
    assert seen_both_timeout == [["opencode", "models", "--refresh"], ["opencode", "models"]]

    # OSError (e.g. missing binary) stops immediately without retrying plain `opencode models`
    seen_oserr: list[list[str]] = []

    def fake_oserr(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_oserr.append(cmd)
        raise FileNotFoundError("opencode")

    rows_oe, src_oe = harness_models.discover_cli(
        "opencode", isolated, harness.MODEL_RE, lambda _: "opencode", refresh=True, run_fn=fake_oserr
    )
    assert src_oe == "stale cache" and rows_oe == rows_rt and seen_oserr == [["opencode", "models", "--refresh"]]


def test_parallel_models_preserves_order_and_isolates_provider_crash(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness

    monkeypatch.setattr(harness, "installed", lambda h: h in ("claude", "codex", "gemini"))

    def fake_catalog(h: str, *, refresh: bool = False) -> tuple[list[tuple[str, str]], str]:
        if h == "codex":
            raise RuntimeError("boom")
        return [(f"{h}-m1", f"{h} M1")], "live" if refresh else "cached"

    monkeypatch.setattr(harness, "_catalog", fake_catalog)
    out = harness.models(refresh=True)
    harnesses_order = [m["harness"] for m in out if m["id"] in harness.H]
    assert harnesses_order == ["claude", "codex", "gemini"]
    by_id = {m["id"]: m for m in out}
    assert by_id["claude"]["source"] == "live"
    assert by_id["gemini"]["source"] == "live"
    assert by_id["codex"]["source"] == "unavailable"


def test_claude_respects_greenlight_usage_off(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import harness
    import harness_models

    monkeypatch.setenv("GREENLIGHT_USAGE", "off")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-sent")
    claude_dir = isolated / "claude"
    claude_dir.mkdir()
    future_ms = int((time.time() + 3600) * 1000)
    (claude_dir / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "oauth-should-not-be-used", "expiresAt": future_ms}
    }))
    opened: list[object] = []
    sec_calls: list[object] = []
    monkeypatch.setattr(harness_models._OPENER, "open", lambda *a, **kw: opened.append(a))
    monkeypatch.setattr(harness_models.subprocess, "run", lambda *a, **kw: sec_calls.append(a))

    rows, src = harness_models.discover_claude(isolated, harness.MODEL_RE, harness.CLAUDE_MODELS, refresh=True)
    assert src == "bundled" and rows == harness.CLAUDE_MODELS
    assert not opened and not sec_calls


def test_codex_rpc_page_cap_returns_empty_and_preserves_stale_cache(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness
    import harness_models
    import usage

    stale_rows = [("gpt-5.4", "GPT-5.4")]
    harness_models._write_cache(isolated, "codex", stale_rows)

    page = 0

    def endless_rpc(env: dict[str, str], method: str, params: dict[str, object], timeout: int = 10) -> tuple[str, object]:
        nonlocal page
        page += 1
        return "ok", {
            "data": [{"model": f"gpt-5.{page}", "displayName": f"GPT-5.{page}"}],
            "nextCursor": f"cursor-{page}",
        }

    monkeypatch.setattr(usage, "_codex_env", lambda _: {})
    monkeypatch.setattr(usage, "_codex_rpc", endless_rpc)

    rows, src = harness_models.discover_codex(
        isolated, harness.MODEL_RE, list, lambda: isolated / "codex" / "models_cache.json", refresh=True
    )
    assert page == harness_models._CODEX_MAX_PAGES
    assert src == "stale cache" and rows == stale_rows


def test_safe_catalog_records_diag_span_on_success_and_error(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import diag
    import harness

    def fake_catalog(h: str, *, refresh: bool = False) -> tuple[list[tuple[str, str]], str]:
        if h == "codex":
            raise RuntimeError("rpc timeout")
        return [("claude-opus-6", "Claude Opus 6")], "stale cache"

    monkeypatch.setattr(harness, "_catalog", fake_catalog)
    rows_ok, src_ok = harness._safe_catalog("claude", refresh=True)
    rows_err, src_err = harness._safe_catalog("codex", refresh=False)
    assert src_ok == "stale cache" and len(rows_ok) == 1
    assert src_err == "unavailable" and rows_err == []

    events = [e for e in diag.read() if e.get("kind") == "models"]
    by_h = {e["harness"]: e for e in events}
    assert by_h["claude"]["ok"] is True
    assert by_h["claude"]["source"] == "stale_cache"
    assert by_h["claude"]["rows"] == 1
    assert by_h["claude"]["refresh"] is True
    assert "dropped" not in by_h["claude"]
    assert by_h["codex"]["ok"] is False
    assert by_h["codex"]["err"] == "RuntimeError"
    assert by_h["codex"]["source"] == "unavailable"
    assert "dropped" not in by_h["codex"]


def test_harness_cli_models_refresh_flag(isolated: Path) -> None:
    import harness

    # Point every harness binary at a nonexistent absolute path and isolate HOME so
    # bins.ensure_path() / bins._lookup() can never execute real CLIs on a developer Mac.
    missing = isolated / "missing-bins"
    (isolated / "config.json").write_text(json.dumps({
        "harnesses": {name: {"bin": str(missing / name)} for name in harness.H}
    }))
    env = os.environ | {
        "HOME": str(isolated),
        "GREENLIGHT_HOME": str(isolated),
        "GREENLIGHT_USAGE": "off",
        "CODEX_HOME": str(isolated / "codex"),
        "CLAUDE_CONFIG_DIR": str(isolated / "claude"),
        "PATH": "",
    }
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "harness.py"), "models", "--refresh"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []
