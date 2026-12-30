"""Tests for scripts/usage.py: provider parsing, rollout fallback, cache locking, self-healing, and UI block parity."""
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import usage  # noqa: E402

CLAUDE_REC = {
    "five_hour": None,
    "seven_day": {"utilization": 64.0, "resets_at": "2026-11-28T07:00:00.418281+00:00"},
    "seven_day_opus": None,
    "seven_day_sonnet": None,
    "extra_usage": {"is_enabled": False, "utilization": 0.0},
    "limits": [
        {"kind": "weekly_all", "group": "weekly", "percent": 64, "resets_at": "2026-11-28T07:00:00.418281+00:00", "scope": None},
        {
            "kind": "weekly_scoped",
            "group": "weekly",
            "percent": 15,
            "resets_at": "2026-11-28T07:00:00.418439+00:00",
            "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
        },
    ],
}
CLAUDE_NEAR = {
    "five_hour": {"utilization": 92.0, "resets_at": "2026-11-24T23:00:00+00:00"},
    "seven_day": {"utilization": 100.0, "resets_at": "2026-11-28T07:00:00+00:00"},
}
CODEX_REC = {
    "plan_type": "pro",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {"used_percent": 46, "limit_window_seconds": 604800, "reset_after_seconds": 175882, "reset_at": 1795739864},
        "secondary_window": None,
    },
    "additional_rate_limits": None,
}
CODEX_5H = {
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {"used_percent": 81, "limit_window_seconds": 18000, "reset_at": 1795570000},
        "secondary_window": {"used_percent": 30, "limit_window_seconds": 604800, "reset_at": 1795739864},
    },
}


def _rollout_line(resets_at=None, ts="2026-11-24T20:00:00.000Z", pct=46.0):
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": "codex",
                "primary": {"used_percent": pct, "window_minutes": 10080, "resets_at": resets_at or int(time.time()) + 86400},
                "secondary": None,
                "plan_type": "pro",
            },
        },
    }


def _answers(by_url):
    """usage._get with recorded answers by URL (an exception instance is raised), and the calls it got."""
    calls = []

    def get(url, headers, body=None):
        calls.append((url, headers, body))
        a = by_url[url]
        if isinstance(a, Exception):
            raise a
        return a

    return get, calls


AGY_SUMMARY = {"groups": [{
    "displayName": "Claude and GPT models",
    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B",
    "buckets": [
        {"bucketId": "3p-weekly", "window": "weekly", "resetTime": "2026-12-01T05:08:18Z", "remainingFraction": 0.75},
        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1},
    ],
}]}
AGY_QUOTA = {"buckets": [
    {"resetTime": "2026-11-25T20:51:25Z", "tokenType": "WTUS", "modelId": "claude-opus-5-5-high", "remainingFraction": 1},
    {"resetTime": "2026-11-25T20:51:25Z", "tokenType": "WTUS", "modelId": "gpt-oss-120b-medium", "remainingFraction": 1},
    {"resetTime": "2026-11-25T18:40:40Z", "tokenType": "WTUS", "modelId": "gemini-3-flash", "remainingFraction": 0.875},
    {"resetTime": "2026-11-25T18:40:40Z", "tokenType": "WTUS", "modelId": "gemini-4-hydrogen-sonar", "remainingFraction": 0.875},
    {"tokenType": "WTUS", "modelId": "tab_flash_lite_preview", "remainingFraction": 1},
]}
GOOGLE_LCA = {"currentTier": {"id": "free-tier", "name": "Antigravity"}, "paidTier": {"id": "g1-ultra-lite-tier", "name": "Google AI Ultra"},
              "cloudaicompanionProject": "proj-1"}
GEMINI_QUOTA = {"buckets": [
    {"modelId": "gemini-2.5-pro", "tokenType": "REQUESTS", "remainingFraction": 0.4, "resetTime": "2026-11-26T00:00:00Z"},
    {"modelId": "gemini-2.5-pro_vertex", "tokenType": "REQUESTS", "remainingFraction": 0.4, "resetTime": "2026-11-26T00:00:00Z"},
    {"modelId": "gemini-3-pro-preview", "tokenType": "REQUESTS", "remainingFraction": 0.9, "resetTime": "2026-11-26T00:00:00Z"},
    {"modelId": "gemini-2.5-flash", "tokenType": "REQUESTS", "remainingFraction": 1, "resetTime": "2026-11-26T00:00:00Z"},
]}


@pytest.fixture
def provider_home(tmp_path, monkeypatch):
    for d in (".claude", ".codex", "share/opencode", "pi"):
        (tmp_path / d).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setattr(usage.sys, "platform", "linux")
    return tmp_path


def test_providers_happy_near_and_failures(provider_home, monkeypatch):
    future_ms = int((time.time() + 3600) * 1000)
    (provider_home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-c", "expiresAt": future_ms, "subscriptionType": "max"}})
    )
    (provider_home / ".codex" / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "tok-x", "account_id": "acct-1"}})
    )
    (provider_home / "share" / "opencode" / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "k"}}))

    get, calls = _answers({usage.CLAUDE_URL: CLAUDE_REC, usage.CODEX_URL: CODEX_REC})
    monkeypatch.setattr(usage, "_get", get)
    c = usage.fetch("claude")
    assert c["state"] == "ok" and c["plan"] == "Claude Max" and c["src"] == "api"
    assert [(w["label"], w["pct"]) for w in c["windows"]] == [("Week", 64.0), ("Fable", 15.0)]
    assert c["windows"][0]["resets"] == int(datetime(2026, 11, 28, 7, 0, 0, 418281, tzinfo=UTC).timestamp())
    assert calls[-1][1]["Authorization"] == "Bearer tok-c" and calls[-1][1]["anthropic-beta"]
    assert c["next"] - c["tried"] == usage.RATE_WAIT and not usage.due(c, c["tried"] + 20, c["tried"] + 20)  # every 5 min, ↻ or not: 60 s polls hit its 429

    x = usage.fetch("codex")
    assert x["state"] == "ok" and x["plan"] == "ChatGPT Pro"
    assert [(w["label"], w["pct"], w["resets"]) for w in x["windows"]] == [("Week", 46.0, 1795739864)]
    assert calls[-1][1]["ChatGPT-Account-Id"] == "acct-1"

    o = usage.fetch("opencode")
    assert o["state"] == "na" and o["plan"] == "OpenCode Go" and "no usage API" in o["note"]
    assert usage.fetch("agy")["state"] == "out" and usage.fetch("gemini")["state"] == "out"
    assert usage.fetch("cursor")["state"] == "na"
    assert usage.fetch("pi")["state"] == "out"

    monkeypatch.setattr(usage, "_get", _answers({usage.CLAUDE_URL: CLAUDE_NEAR, usage.CODEX_URL: CODEX_5H})[0])
    assert [(w["label"], w["pct"]) for w in usage.fetch("claude")["windows"]] == [("5h", 92.0), ("Week", 100.0)]
    assert [(w["label"], w["pct"]) for w in usage.fetch("codex")["windows"]] == [("5h", 81.0), ("Week", 30.0)]

    # 429 rate limit backs off 5m and merge() keeps prior windows
    monkeypatch.setattr(usage, "_get", _answers({usage.CLAUDE_URL: usage.Failed("rate limited", "rate_limit", usage.RATE_WAIT)})[0])
    f = usage.fetch("claude")
    assert f["state"] == "failed" and f["next"] - f["tried"] == usage.RATE_WAIT
    kept = usage.merge(c, f)
    assert kept["state"] == "failed" and kept["windows"] == c["windows"] and kept["at"] == c["at"] and kept["note"] == "rate limited"
    assert usage.view(kept)["state"] == "failed" and "next" not in usage.view(kept)

    # expired token makes no API call
    (provider_home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-c", "expiresAt": 1000}}))
    get, calls = _answers({})
    monkeypatch.setattr(usage, "_get", get)
    e = usage.fetch("claude")
    assert e["state"] == "failed" and "expired" in e["note"] and not calls

def test_two_credential_directories_are_read_independently(provider_home, monkeypatch):
    """Configured logins read their own token files; a missing Claude file cannot read the default Keychain login."""
    import greenlight

    # Use each temporary directory name as a synthetic marker. No request leaves the test.
    roots = {name: [provider_home / f"{name}-{sub}" for sub in ("a", "b")] for name in ("claude", "codex")}
    for name, locations in roots.items():
        for sub, root in zip(("a", "b"), locations, strict=True):
            root.mkdir()
            if name == "claude":
                (root / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                    "accessToken": root.name, "expiresAt": int((time.time() + 3600) * 1000)}}))
            else:
                (root / "auth.json").write_text(json.dumps({"tokens": {
                    "access_token": root.name, "account_id": f"fixture-account-{sub}"}}))
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {
        "claude": {"subscriptions": [{"id": sub, "config_dir": str(root)} for sub, root in zip(("a", "b"), roots["claude"], strict=True)]},
        "codex": {"subscriptions": [{"id": sub, "home": str(root)} for sub, root in zip(("a", "b"), roots["codex"], strict=True)]},
    })
    tokens = []

    def get(url, headers, body=None):
        tokens.append(headers.get("Authorization"))
        return CLAUDE_REC if url == usage.CLAUDE_URL else CODEX_REC

    monkeypatch.setattr(usage, "_get", get)
    for name in ("claude", "codex"):
        for sub in ("a", "b"):
            assert usage.fetch(f"{name}#{sub}")["state"] == "ok"
    assert tokens == [f"Bearer {root.name}" for root in (*roots["claude"], *roots["codex"])]
    (roots["claude"][1] / ".credentials.json").unlink()
    asked = []
    monkeypatch.setattr(usage, "_keychain", lambda service=usage.CLAUDE_ITEM: asked.append(service))
    assert usage.fetch("claude#b")["state"] == "out"
    assert asked == [usage.claude_service(roots["claude"][1])] and asked != [usage.CLAUDE_ITEM], "never the default login's Keychain item"


def _agy_token(home, expiry="2099-01-01T00:00:00.123456789-05:00"):
    d = home / ".gemini" / "antigravity-cli"
    d.mkdir(parents=True, exist_ok=True)
    (d / "antigravity-oauth-token").write_text(json.dumps(
        {"token": {"access_token": "tok-g", "token_type": "Bearer", "refresh_token": "r", "expiry": expiry}, "auth_method": "consumer"}))


def test_agy_summary_pools_plan_and_failures(provider_home, monkeypatch):
    _agy_token(provider_home)
    monkeypatch.setattr(usage, "_agy_cli_usage", mock.Mock(side_effect=usage.Failed("no cli", "cli")))
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    get, calls = _answers({s: AGY_SUMMARY, q: AGY_QUOTA, lca: GOOGLE_LCA})
    monkeypatch.setattr(usage, "_get", get)
    a = usage.fetch("agy")
    assert a["state"] == "ok" and a["plan"] == "Google AI Ultra" and a["src"] == "api"
    # the card is the Gemini pool alone: no Claude or GPT row, no note about them; the tab models are left out
    assert [(w["label"], w["pct"]) for w in a["windows"]] == [("Gemini", 12.5)] and "note" not in a
    assert a["windows"][0]["resets"] == int(datetime(2026, 11, 25, 18, 40, 40, tzinfo=UTC).timestamp())
    # the summary's 5h and Week count only the Claude and GPT models: kept (with their scope) for routing, 5h before Week
    scope = "Claude and GPT models Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B"
    assert [(w["label"], w["pct"], w["scope"]) for w in a["other"]] == [("5h", 0.0, scope), ("Week", 25.0, scope)]
    assert a["other"][0]["resets"] is None and "other" not in usage.view(a)
    assert all(c[2] is not None and c[1]["Authorization"] == "Bearer tok-g" and "antigravity" in c[1]["User-Agent"] for c in calls)

    # the summary fails: every pool from the per-model buckets; the plan's call failing only drops the plan
    get, _ = _answers({s: usage.Failed("x", "http"), q: AGY_QUOTA, lca: usage.Failed("x", "network")})
    monkeypatch.setattr(usage, "_get", get)
    a = usage.fetch("agy")
    assert a["state"] == "ok" and "plan" not in a and "note" not in a
    assert [(w["label"], w["pct"]) for w in a["windows"]] == [("Gemini", 12.5)]
    assert [(w["label"], w["pct"]) for w in a["other"]] == [("Claude", 0.0)]

    # the per-model quota fails, the summary answers: a failed refresh (the card is the Gemini pools), which keeps the last ones
    good = a
    get, _ = _answers({s: AGY_SUMMARY, q: usage.Failed("rate limited", "rate_limit", usage.RATE_WAIT), lca: GOOGLE_LCA})
    monkeypatch.setattr(usage, "_get", get)
    f = usage.fetch("agy")
    assert f["state"] == "failed" and f["note"] == "rate limited" and "windows" not in f
    kept = usage.merge(good, f)
    assert kept["state"] == "failed" and kept["windows"] == good["windows"] and kept["other"] == good["other"]
    assert [w["label"] for w in kept["windows"]] == ["Gemini"]

    # both fail: the first failure, with its backoff
    get, _ = _answers({s: usage.Failed("rate limited", "rate_limit", usage.RATE_WAIT), q: usage.Failed("y", "http"), lca: GOOGLE_LCA})
    monkeypatch.setattr(usage, "_get", get)
    f = usage.fetch("agy")
    assert f["state"] == "failed" and f["note"] == "rate limited" and f["next"] - f["tried"] == usage.RATE_WAIT

    # an expired token makes no call; a token file without one is signed out
    _agy_token(provider_home, "2020-01-01T00:00:00Z")
    cli_spy = mock.Mock()
    monkeypatch.setattr(usage, "_agy_cli_usage", cli_spy)
    get, calls = _answers({})
    monkeypatch.setattr(usage, "_get", get)
    e = usage.fetch("agy")
    assert e["state"] == "failed" and "expired" in e["note"] and not calls and not cli_spy.called
    (provider_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(json.dumps({"token": {}}))
    assert usage.fetch("agy")["state"] == "out" and not cli_spy.called


def _write_fake_agy(tmp_path, script_body, name="fake-agy"):
    exe = tmp_path / name
    exe.write_text("#!/usr/bin/env python3\n" + script_body)
    exe.chmod(0o755)
    return str(exe)


def test_agy_cli_usage_weekly_and_5h_and_partial_fallback_retention(provider_home, monkeypatch, tmp_path):
    """Official `agy --no-server usage --json` returns both 5h and 1w (weekly) windows for Gemini and Claude + GPT;
    loadCodeAssist provides the plan, HTTP quota endpoints aren't called, and a transient CLI failure retains prior Gemini 1w."""
    import harness_limits
    _agy_token(provider_home)
    week_end = "2099-01-08T18:59:37Z"
    short_end = "2099-01-02T05:59:37Z"
    tp_week = "2099-01-05T21:38:07Z"
    cli_payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Hydrogen",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.403, "reset_time": week_end},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.805, "reset_time": short_end},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": tp_week},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ],
            },
        },
    }
    argv_log = tmp_path / "agy-argv.json"
    fake_bin = _write_fake_agy(tmp_path, f"""
import json, sys
from pathlib import Path
Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]))
print(json.dumps({cli_payload!r}))
""")
    monkeypatch.setattr(usage.harness, "binary", lambda n: fake_bin if n == "agy" else n)
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    get, calls = _answers({lca: GOOGLE_LCA})
    monkeypatch.setattr(usage, "_get", get)

    entry = usage.merge(None, usage.fetch("agy"))
    assert json.loads(argv_log.read_text()) == ["--no-server", "usage", "--json"]
    assert [c[0] for c in calls] == [lca], "only loadCodeAssist is called when CLI covers Gemini"
    assert entry["state"] == "ok" and entry["src"] == "cli" and entry["plan"] == "Google AI Ultra"
    ts = lambda t: int(datetime.fromisoformat(t).timestamp())  # noqa: E731
    assert [(w["label"], w["pct"], w["resets"]) for w in entry["windows"]] == [
        ("5h", 19.5, ts(short_end)),
        ("Week", 59.7, ts(week_end)),
    ]
    assert [(w["label"], w["pct"], w["resets"]) for w in entry["other"]] == [
        ("5h", 0.0, None),
        ("Week", 100.0, ts(tp_week)),
    ]
    v = usage.view(entry)
    assert "other" not in v and v["windows"] == [
        {"label": "5h", "pct": 19.5, "resets": ts(short_end)},
        {"label": "Week", "pct": 59.7, "resets": ts(week_end)},
    ]
    assert v["pools"] == [
        {"label": "5h", "pct": 19.5, "resets": ts(short_end), "family": "Gemini"},
        {"label": "Week", "pct": 59.7, "resets": ts(week_end), "family": "Gemini"},
        {"label": "5h", "pct": 0.0, "resets": None, "family": "Claude + GPT"},
        {"label": "Week", "pct": 100.0, "resets": ts(tp_week), "family": "Claude + GPT"},
    ]

    # Spent Gemini weekly (remaining_fraction == 0, falsy!) + transient CLI failure falling back to v1internal (Claude+GPT only):
    # merge() must retain the spent Gemini Week without duplicating Claude+GPT!
    cli_payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = 0
    fake_bin_spent = _write_fake_agy(tmp_path, f"import json; print(json.dumps({cli_payload!r}))\n", "fake-agy-spent")
    monkeypatch.setattr(usage.harness, "binary", lambda n: fake_bin_spent if n == "agy" else n)
    spent = usage.merge(None, usage.fetch("agy"))
    assert [(w["label"], w["pct"]) for w in spent["windows"]] == [("5h", 19.5), ("Week", 100.0)]

    fail_bin = _write_fake_agy(tmp_path, "import sys; sys.stderr.write('boom\\n'); sys.exit(1)\n", "fake-agy-fail")
    monkeypatch.setattr(usage.harness, "binary", lambda n: fail_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({s: AGY_SUMMARY, q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    partial = usage.merge(spent, usage.fetch("agy"))
    assert partial["state"] == "ok" and partial["src"] == "api" and "_retain_except" not in partial
    assert [(w["label"], w["pct"]) for w in partial["windows"]] == [("Gemini", 12.5)]
    # Retained Gemini 5h & Week (100%) stay beside fresh Claude+GPT 5h & Week, with no duplicate Claude+GPT
    assert [(w["label"], w["pct"], w.get("retained", False)) for w in partial["other"]] == [
        ("5h", 19.5, True),
        ("Week", 100.0, True),
        ("5h", 0.0, False),
        ("Week", 25.0, False),
    ]
    _routing_reads({"agy": partial})
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    assert harness_limits._capped_usage_reset("agy", "gemini-4-neon-high", time.time()) == (True, ts(week_end))
    assert harness_limits._capped_usage_reset("agy", None, time.time()) == (True, ts(week_end))
    assert harness_limits._capped_usage_reset("agy", "claude-opus-5-5-high", time.time()) == (False, None)

    # CLI returns again: fresh windows replace retained ones without piling up
    monkeypatch.setattr(usage.harness, "binary", lambda n: fake_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({lca: GOOGLE_LCA})[0])
    recovered = usage.merge(partial, usage.fetch("agy"))
    assert len(recovered["windows"]) == 2 and len(recovered["other"]) == 2
    assert all(not w.get("retained") for w in recovered["windows"] + recovered["other"])

    # CLI rate-limit variants (HTTP 429, rate_limit_exceeded, Too Many Requests) back off immediately without hitting HTTP fallback
    for idx, msg in enumerate(("HTTP 429 Too Many Requests", "error: rate_limit_exceeded", "429 too many requests", "rate-limited")):
        rl_bin = _write_fake_agy(tmp_path, f"import sys; sys.stderr.write({msg + chr(10)!r}); sys.exit(1)\n", f"fake-agy-429-{idx}")
        monkeypatch.setattr(usage.harness, "binary", lambda n, b=rl_bin: b if n == "agy" else n)
        get, calls = _answers({})
        monkeypatch.setattr(usage, "_get", get)
        rl = usage.fetch("agy")
        assert rl["state"] == "failed" and rl["next"] - rl["tried"] == usage.RATE_WAIT and not calls, msg

    # Bare digits like 429 in PIDs/timestamps/line numbers must NOT false-positive as rate_limit: fall back to HTTP
    fp_bin = _write_fake_agy(tmp_path, "import sys; sys.stderr.write('pid 14290 failed at line 429 after 429ms\\n'); sys.exit(1)\n", "fake-agy-fp")
    monkeypatch.setattr(usage.harness, "binary", lambda n: fp_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({s: AGY_SUMMARY, q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    fp = usage.fetch("agy")
    assert fp["state"] == "ok" and fp["src"] == "api"

    # CLI returns Claude+GPT only (no Gemini group): supplements Gemini pools AND retains prior non-reset Gemini Week cap
    claude_only = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [cli_payload["command"]["data"]["groups"][1]]}}}
    co_bin = _write_fake_agy(tmp_path, f"import json; print(json.dumps({claude_only!r}))\n", "fake-agy-co")
    monkeypatch.setattr(usage.harness, "binary", lambda n: co_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    co = usage.merge(spent, usage.fetch("agy"))
    assert co["state"] == "ok" and co["src"] == "cli" and "_retain_except" not in co
    assert [(w["label"], w["pct"]) for w in co["windows"]] == [("Gemini", 12.5)]
    assert [(w["label"], w["pct"], w.get("retained", False)) for w in co["other"]] == [
        ("5h", 19.5, True),
        ("Week", 100.0, True),
        ("5h", 0.0, False),
        ("Week", 100.0, False),
    ]

    # CLI returns Gemini only (no Claude+GPT group): supplements Claude pool AND retains prior non-reset Claude+GPT Week cap
    gem_only = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [cli_payload["command"]["data"]["groups"][0]]}}}
    go_bin = _write_fake_agy(tmp_path, f"import json; print(json.dumps({gem_only!r}))\n", "fake-agy-go")
    monkeypatch.setattr(usage.harness, "binary", lambda n: go_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    go = usage.merge(spent, usage.fetch("agy"))
    assert go["state"] == "ok" and go["src"] == "cli" and "_retain_except" not in go
    assert [(w["label"], w["pct"]) for w in go["windows"]] == [("5h", 19.5), ("Week", 100.0)]
    assert [(w["label"], w["pct"], w.get("retained", False)) for w in go["other"]] == [
        ("Week", 100.0, True),
        ("Claude", 0.0, False),
    ]
    # Gemini-only CLI still succeeds even if supplementary retrieveUserQuota fails
    monkeypatch.setattr(usage, "_get", _answers({q: usage.Failed("down", "network"), lca: GOOGLE_LCA})[0])
    go_no_q = usage.merge(spent, usage.fetch("agy"))
    assert go_no_q["state"] == "ok" and [(w["label"], w["pct"]) for w in go_no_q["windows"]] == [("5h", 19.5), ("Week", 100.0)]
    assert [(w["label"], w["pct"], w.get("retained", False)) for w in go_no_q["other"]] == [("Week", 100.0, True)]

    # Unscoped all-models summary group: repeated polls must NOT duplicate windows, and a partial Claude+GPT fallback retains it
    unscoped = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "All models", "buckets": [{"window": "weekly", "remaining_fraction": 0, "reset_time": week_end}]},
    ]}}}
    us_bin = _write_fake_agy(tmp_path, f"import json; print(json.dumps({unscoped!r}))\n", "fake-agy-unscoped")
    monkeypatch.setattr(usage.harness, "binary", lambda n: us_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({lca: GOOGLE_LCA})[0])
    u1 = usage.merge(None, usage.fetch("agy"))
    u2 = usage.merge(u1, usage.fetch("agy"))
    u3 = usage.merge(u2, usage.fetch("agy"))
    assert [(w["label"], w["pct"]) for w in u3["windows"]] == [("Week", 100.0)] and u3["other"] == []
    monkeypatch.setattr(usage.harness, "binary", lambda n: co_bin if n == "agy" else n)
    monkeypatch.setattr(usage, "_get", _answers({q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    u_partial = usage.merge(u3, usage.fetch("agy"))
    assert [(w["label"], w["pct"], w.get("retained", False)) for w in u_partial["other"]] == [
        ("Week", 100.0, True),
        ("5h", 0.0, False),
        ("Week", 100.0, False),
    ]

    # CLI bad JSON, non-SUCCESS, missing/empty groups, non-UTF-8 bytes, TimeoutExpired, and missing binary all fall back to HTTP
    bad_cases = [
        ("badjson", "print('not json')\n"),
        ("nonsuccess", "import json; print(json.dumps({'status': 'ERROR', 'command': {'data': {'groups': []}}}))\n"),
        ("emptygroups", "import json; print(json.dumps({'status': 'SUCCESS', 'command': {'data': {'groups': []}}}))\n"),
        ("badutf8", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe\\n'); sys.exit(1)\n"),
    ]
    monkeypatch.setattr(usage, "_get", _answers({s: AGY_SUMMARY, q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
    for tag, body in bad_cases:
        b = _write_fake_agy(tmp_path, body, f"fake-agy-{tag}")
        monkeypatch.setattr(usage.harness, "binary", lambda n, x=b: x if n == "agy" else n)
        fb = usage.fetch("agy")
        assert fb["state"] == "ok" and fb["src"] == "api" and [(w["label"], w["pct"]) for w in fb["windows"]] == [("Gemini", 12.5)], tag

    monkeypatch.setattr(usage.harness, "binary", lambda n: str(tmp_path / "does-not-exist") if n == "agy" else n)
    assert usage.fetch("agy")["src"] == "api"
    with mock.patch.object(usage.subprocess, "run", side_effect=usage.subprocess.TimeoutExpired(["agy"], 15)):
        assert usage.fetch("agy")["src"] == "api"


def test_gemini_cli_pools_project_and_api_key(provider_home, monkeypatch):
    g = provider_home / ".gemini"
    g.mkdir()
    (g / "oauth_creds.json").write_text(json.dumps({"access_token": "tok-m", "expiry_date": int((time.time() + 3600) * 1000)}))
    lca, q = usage.GEMINI_URL + "loadCodeAssist", usage.GEMINI_URL + "retrieveUserQuota"
    get, calls = _answers({lca: {**GOOGLE_LCA, "paidTier": None}, q: GEMINI_QUOTA})
    monkeypatch.setattr(usage, "_get", get)
    m = usage.fetch("gemini")
    assert m["state"] == "ok" and m["plan"] == "Antigravity"
    # two Pro pools are named by their model; the _vertex twin is left out
    assert [(w["label"], w["pct"]) for w in m["windows"]] == [("2.5-pro", 60.0), ("3-pro-prev", 10.0), ("Flash", 0.0)]
    assert calls[-1][2] == {"project": "proj-1"} and calls[-1][1]["User-Agent"].startswith("GeminiCLI/")

    get, calls = _answers({lca: {"cloudaicompanionProject": {"id": "proj-2"}}, q: {"buckets": "junk"}})
    monkeypatch.setattr(usage, "_get", get)
    m = usage.fetch("gemini")
    assert m["state"] == "ok" and m["windows"] == [] and "plan" not in m and calls[-1][2] == {"project": "proj-2"}

    (g / "oauth_creds.json").write_text(json.dumps({"access_token": "tok-m", "expiry_date": 1000}))
    assert "expired" in usage.fetch("gemini")["note"]
    (g / "settings.json").write_text(json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}}}))
    n = usage.fetch("gemini")
    assert n["state"] == "na" and "API key" in n["note"]
    (g / "settings.json").write_text(json.dumps({"security": "junk"}))
    (g / "oauth_creds.json").unlink()
    assert usage.fetch("gemini")["state"] == "out"


def test_google_summary_with_several_groups():
    d = {"groups": [
        {"displayName": "Claude and GPT models", "buckets": [{"window": "weekly", "remainingFraction": 0.5}]},
        {"displayName": "Gemini models", "buckets": [{"window": "daily", "remainingFraction": 0.2}, {"window": "odd", "remainingFraction": 1}, "junk"]},
        "junk",
    ]}
    wins, covered = usage.google_summary(d)
    # Distinct family groups keep clean span labels (scope + view().pools.family distinguish them without redundant prefixes)
    assert [(w["label"], w["pct"]) for w in wins] == [("Week", 50.0), ("Day", 80.0), ("Limit", 0.0)]
    assert covered == {"Claude", "GPT", "Gemini"}
    assert usage.google_pools(AGY_QUOTA["buckets"], covered) == []
    assert usage.google_summary({"groups": None}) == ([], set())
    # a Gemini group of its own sits on the card; the Claude and GPT one stays in `other`
    assert [w["label"] for w in wins if usage.counts_gemini(w)] == ["Day", "Limit"]
    # Colliding same-family groups pick their distinguishing word (even across shared version prefixes); snake_case & aliases normalize
    colliding = {"groups": [
        {"name": "Gemini 3 Flash", "buckets": [{"window": " 1w ", "remaining_fraction": 0.0}, {"window": "5h", "remaining_fraction": 0.5}]},
        {"name": "Gemini 3 Pro", "buckets": [{"window": "7d", "remaining_fraction": 0.25}, {"window": "day", "remaining_fraction": 0.75}]},
        {"name": "Empty Gemini", "buckets": []},
    ]}
    cwins, ccov = usage.google_summary(colliding)
    assert [(w["label"], w["pct"]) for w in cwins] == [("Flash 5h", 50.0), ("Flash Week", 100.0), ("Pro Week", 75.0), ("Pro Day", 25.0)]
    assert ccov == {"Gemini"}


def _routing_reads(entries):
    """usage.json where harness_limits reads it, whatever another test file imported first."""
    import harness_limits
    harness_limits._gl_paths.state_path("usage.json").write_text(json.dumps({"p": entries}))


def test_agy_summary_group_scope_routes_and_stays_off_the_page(provider_home, monkeypatch):
    """A summary group's windows keep its scope (name and description) in usage.json: a group that names its models only in
    the description stays off the card, and a lone Gemini group's 5h is on the card yet holds Gemini models alone."""
    import harness_limits
    _agy_token(provider_home)
    monkeypatch.setattr(usage, "_agy_cli_usage", mock.Mock(side_effect=usage.Failed("no cli", "cli")))
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    buckets = [{"window": "5h", "remainingFraction": 0}]
    for name in ("Premium models", ""):  # the families only in the description
        group = {"displayName": name, "description": "Models within this group: Claude Opus 5.5, GPT-OSS 120B", "buckets": buckets}
        monkeypatch.setattr(usage, "_get", _answers({s: {"groups": [group]}, q: AGY_QUOTA, lca: GOOGLE_LCA})[0])
        a = usage.fetch("agy")
        assert [w["label"] for w in a["windows"]] == ["Gemini"] and [w["label"] for w in a["other"]] == ["5h"], name
    group = {"displayName": "Gemini models", "buckets": [{"window": "5h", "remainingFraction": 0, "resetTime": "2099-01-01T00:00:00Z"}]}
    monkeypatch.setattr(usage, "_get", _answers({s: {"groups": [group]}, q: {"buckets": []}, lca: GOOGLE_LCA})[0])
    a = usage.fetch("agy")
    assert [(w["label"], w["pct"], w["scope"]) for w in a["windows"]] == [("5h", 100.0, "Gemini models")] and a["other"] == []
    assert usage.view(a)["windows"] == [{"label": "5h", "pct": 100.0, "resets": a["windows"][0]["resets"]}]  # the page gets no scope
    # the app's desktop helpers route on `pools`: the card's windows and agy's `other` (its Claude and GPT pools), each with
    # its scope's `family` (the provider's description itself stays off the page)
    b = {"id": "agy", "windows": [{"label": "Gemini", "pct": 10.0, "resets": None}],
         "other": [{"label": "5h", "pct": 100.0, "resets": 2**32, "scope": "Claude models"}]}
    assert "other" not in usage.view(b) and usage.view(b)["windows"] == b["windows"]
    assert usage.view(b)["pools"] == [b["windows"][0], {"label": "5h", "pct": 100.0, "resets": 2**32, "family": "Claude"}]
    assert usage.view(a)["pools"][0] == {"label": "5h", "pct": 100.0, "resets": a["windows"][0]["resets"], "family": "Gemini"}
    _routing_reads({"agy": a})
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = time.time()
    assert harness_limits._capped_usage_reset("agy", "gemini-3-flash", now)[0]
    assert harness_limits._capped_usage_reset("agy", "claude-opus-5-5-high", now) == (False, None)


def test_agy_summary_failing_keeps_the_last_claude_week_for_routing(provider_home, monkeypatch):
    """The per-model Claude pool reads full while the summary's Claude and GPT week is spent (12-09): a refresh whose summary
    call fails keeps the last summary windows that haven't reset, beside the fresh pools, and the card stays fresh."""
    import harness_limits
    _agy_token(provider_home)
    monkeypatch.setattr(usage, "_agy_cli_usage", mock.Mock(side_effect=usage.Failed("no cli", "cli")))
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    week_end = "2099-01-01T00:00:00Z"
    summary = {"groups": [{"displayName": "Claude and GPT models", "buckets": [
        {"window": "weekly", "resetTime": week_end, "remainingFraction": 0}, {"window": "5h", "remainingFraction": 1}]}]}
    quota = {"buckets": [{"modelId": "claude-opus-5-5-high", "remainingFraction": 1, "resetTime": "2099-01-01T06:00:00Z"},
                         {"modelId": "gemini-3-flash", "remainingFraction": 0.5, "resetTime": "2099-01-03T00:00:00Z"}]}
    monkeypatch.setattr(usage, "_get", _answers({s: summary, q: quota, lca: GOOGLE_LCA})[0])
    good = usage.merge(None, usage.fetch("agy"))
    assert [(w["label"], w["pct"]) for w in good["other"]] == [("5h", 0.0), ("Week", 100.0)] and "_retain_except" not in good
    old = {**good, "other": [*good["other"], {"label": "Week", "pct": 100.0, "resets": 1, "scope": "Claude and GPT models"}]}
    quota["buckets"][1]["remainingFraction"] = 0.25
    monkeypatch.setattr(usage, "_get", _answers({s: usage.Failed("rate limited", "rate_limit", usage.RATE_WAIT), q: quota, lca: GOOGLE_LCA})[0])
    new = usage.fetch("agy")
    assert new["state"] == "ok" and [w["label"] for w in new["other"]] == ["Claude"]
    e = usage.merge(old, new)
    # the spent week stays (5h has no reset to outlive, the reset one is gone); the Claude pool beside it; the card is fresh
    assert [(w["label"], w["pct"]) for w in e["other"]] == [("Week", 100.0), ("Claude", 0.0)] and "_retain_except" not in e
    assert e["state"] == "ok" and [(w["label"], w["pct"]) for w in e["windows"]] == [("Flash", 75.0)]
    _routing_reads({"agy": e})
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    assert harness_limits._capped_usage_reset("agy", "claude-opus-5-5-high", time.time())[0]
    assert harness_limits._capped_usage_reset("agy", "gemini-3-flash", time.time()) == (False, None)
    # with no earlier reading there's nothing to keep: the fresh pools alone; a broken one keeps nothing and doesn't crash
    assert [w["label"] for w in usage.merge(None, new)["other"]] == ["Claude"]
    for junk in (5, [None, "x"], [{"label": "Week", "pct": 100, "resets": "soon", "scope": "Claude and GPT models"}]):
        assert [w["label"] for w in usage.merge({**old, "other": junk}, new)["other"]] == ["Claude"]
    # the summary answers again: its windows replace the kept ones, nothing piles up
    monkeypatch.setattr(usage, "_get", _answers({s: summary, q: quota, lca: GOOGLE_LCA})[0])
    back = usage.merge(e, usage.fetch("agy"))
    assert [(w["label"], w["pct"]) for w in back["other"]] == [("5h", 0.0), ("Week", 100.0)]
    # a group naming Gemini sits on the card: a summary failure keeps its spent window for routing too (never on the card)
    gem = {"groups": [{"displayName": "Gemini models", "buckets": [{"window": "weekly", "resetTime": week_end, "remainingFraction": 0}]}]}
    monkeypatch.setattr(usage, "_get", _answers({s: gem, q: quota, lca: GOOGLE_LCA})[0])
    g = usage.merge(None, usage.fetch("agy"))
    assert [(w["label"], w["pct"]) for w in g["windows"]] == [("Week", 100.0)]
    monkeypatch.setattr(usage, "_get", _answers({s: usage.Failed("x", "http"), q: quota, lca: GOOGLE_LCA})[0])
    g2 = usage.merge(g, usage.fetch("agy"))
    assert [w["label"] for w in g2["windows"]] == ["Flash"] and [(w["label"], w["pct"]) for w in g2["other"]] == [("Week", 100.0), ("Claude", 0.0)]
    _routing_reads({"agy": g2})
    assert harness_limits._capped_usage_reset("agy", "gemini-3-flash", time.time())[0]
    assert harness_limits._capped_usage_reset("agy", "claude-opus-5-5-high", time.time()) == (False, None)


def test_agy_card_is_the_gemini_quota_when_claude_week_is_spent(provider_home, monkeypatch):
    """The live shape of 2026-12-09: the Claude and GPT weekly limit spent (its 5h disabled), every Gemini model's pool spent
    until days later. The card shows that one Gemini pool, so its header's reset is the Gemini one, not the Claude week's."""
    _agy_token(provider_home)
    monkeypatch.setattr(usage, "_agy_cli_usage", mock.Mock(side_effect=usage.Failed("no cli", "cli")))
    week_end, gemini_end = "2026-12-10T15:45:22Z", "2026-12-12T22:34:38Z"
    summary = {"groups": [{"displayName": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                           "buckets": [{"window": "weekly", "resetTime": week_end, "remainingFraction": 0},
                                       {"window": "5h", "disabled": True, "remainingFraction": 1}]}]}
    quota = {"buckets": [
        *({"resetTime": "2026-12-10T06:14:03Z", "modelId": f"claude-{m}", "remainingFraction": 1} for m in ("opus-5-5-high", "sonnet-5-5-low")),
        *({"resetTime": gemini_end, "modelId": m, "remainingFraction": 0} for m in ("gemini-2.5-flash", "gemini-3-flash", "gemini-4-hydrogen-sonar")),
        {"modelId": "tab_flash_lite_preview", "remainingFraction": 1},
    ]}
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    monkeypatch.setattr(usage, "_get", _answers({s: summary, q: quota, lca: GOOGLE_LCA})[0])
    a = usage.fetch("agy")
    ts = lambda t: int(datetime.fromisoformat(t).timestamp())  # noqa: E731
    assert [(w["label"], w["pct"], w["resets"]) for w in a["windows"]] == [("Gemini", 100.0, ts(gemini_end))]
    assert [(w["label"], w["pct"]) for w in a["other"]] == [("5h", 0.0), ("Week", 100.0)] and "note" not in a
    # a failed refresh keeps both the card and the routing windows
    kept = usage.merge(a, {**a, "state": "failed", "note": "rate limited", "windows": [], "other": []})
    assert kept["windows"] == a["windows"] and kept["other"] == a["other"]
    no_card = usage.merge({**a, "windows": []}, {"id": "agy", "state": "failed", "note": "timeout"})
    assert no_card["other"] == a["other"] and no_card["windows"] == []


def test_get_posts_json_bodies(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": 1}'

    def fake_open(req, timeout):
        seen.update(method=req.get_method(), data=req.data, ctype=req.get_header("Content-type"), ua=req.get_header("User-agent"))
        return Resp()

    monkeypatch.setattr(usage._OPENER, "open", fake_open)
    assert usage._get(usage.AGY_URL + "retrieveUserQuota", {"User-Agent": "antigravity"}, {}) == {"ok": 1}
    assert seen == {"method": "POST", "data": b"{}", "ctype": "application/json", "ua": "antigravity"}
    usage._get(usage.CLAUDE_URL, {})
    assert seen["method"] == "GET" and seen["data"] is None and seen["ctype"] is None and seen["ua"] == "greenlight-usage"


def test_claude_keychain_fallback_even_with_other_credentials_json(provider_home, monkeypatch):
    monkeypatch.setattr(usage.sys, "platform", "darwin")
    # Non-empty .credentials.json without claudeAiOauth must still fall back to Keychain
    (provider_home / ".claude" / ".credentials.json").write_text(json.dumps({"mcpOAuth": {"server": {"token": "x"}}}))
    future_ms = int((time.time() + 3600) * 1000)
    kc_json = json.dumps({"claudeAiOauth": {"accessToken": "tok-kc", "expiresAt": future_ms, "subscriptionType": "max"}})
    get, calls = _answers({usage.CLAUDE_URL: CLAUDE_REC})
    monkeypatch.setattr(usage, "_get", get)
    with mock.patch.object(usage.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=kc_json)):
        c = usage.fetch("claude")
        assert c["state"] == "ok" and calls[-1][1]["Authorization"] == "Bearer tok-kc"

    (provider_home / ".claude" / ".credentials.json").unlink()
    with mock.patch.object(usage.subprocess, "run", return_value=mock.Mock(returncode=44, stdout="")):
        assert usage.fetch("claude")["state"] == "out"
    with mock.patch.object(usage.subprocess, "run", return_value=mock.Mock(returncode=128, stdout="")):
        kd = usage.fetch("claude")
        assert kd["state"] == "failed" and kd["wait"] == usage.KEYCHAIN_WAIT and kd["next"] - kd["tried"] == usage.KEYCHAIN_WAIT


def test_claude_keychain_wins_over_an_expired_file(provider_home, monkeypatch):
    def login(token, expires):
        return {"claudeAiOauth": {"accessToken": token, "expiresAt": expires, "subscriptionType": "max"}}

    (provider_home / ".claude" / ".credentials.json").write_text(json.dumps(login("tok-old", 1000)))
    get, calls = _answers({usage.CLAUDE_URL: CLAUDE_REC})
    monkeypatch.setattr(usage, "_get", get)
    monkeypatch.setattr(usage, "_keychain", lambda service=usage.CLAUDE_ITEM: login("tok-kc", int((time.time() + 3600) * 1000)))
    assert usage.fetch("claude")["state"] == "ok" and calls[-1][1]["Authorization"] == "Bearer tok-kc"
    monkeypatch.setattr(usage, "_keychain", lambda service=usage.CLAUDE_ITEM: None)
    assert "token expired" in usage.fetch("claude")["note"]  # no Keychain login: the file's own state


def test_codex_api_key_has_no_quota_but_is_signed_in(provider_home):
    (provider_home / ".codex" / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "x", "tokens": None}))
    r = usage.fetch("codex")
    assert r["state"] == "na" and "API key" in r["note"], r


def test_codex_rollout_fallback_and_merge_does_not_regress(provider_home, monkeypatch):
    (provider_home / ".codex" / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "tok-x", "account_id": "acct-1"}})
    )
    day = provider_home / ".codex" / "sessions" / "2026" / "11" / "24"
    day.mkdir(parents=True)
    rl = _rollout_line(ts="2026-11-24T20:00:00.000Z", pct=20.0)
    (day / "rollout-a.jsonl").write_text(json.dumps({"type": "session_meta"}) + "\n" + json.dumps(rl) + "\n" + json.dumps({"type": "x"}) + "\n")

    # API auth error falls back to rollout
    monkeypatch.setattr(usage, "_get", _answers({usage.CODEX_URL: usage.Failed("signed out or the token expired", "auth")})[0])
    r = usage.fetch("codex")
    assert r["state"] == "ok" and r["src"] == "rollout" and r["windows"][0]["pct"] == 20.0
    assert r["at"] == int(datetime(2026, 11, 24, 20, tzinfo=UTC).timestamp()) and "last session" in r["note"]

    # 429 carries RATE_WAIT backoff even on rollout fallback
    monkeypatch.setattr(usage, "_get", _answers({usage.CODEX_URL: usage.Failed("rate limited: trying again in 5 minutes", "rate_limit", usage.RATE_WAIT)})[0])
    r429 = usage.fetch("codex")
    assert r429["state"] == "ok" and r429["src"] == "rollout" and r429["next"] - r429["tried"] == usage.RATE_WAIT and r429["wait"] == usage.RATE_WAIT
    assert not usage.due(r429, r429["tried"] + 20, r429["tried"] + 20) and "wait" not in usage.view(r429)

    # Fresh cached API reading must NOT be clobbered by an older rollout on 429; preserves fresher windows & failed state
    fresher_api = {"id": "codex", "name": "Codex", "state": "ok", "src": "api", "plan": "ChatGPT Pro",
                   "at": r429["at"] + 3600, "windows": [{"label": "Week", "pct": 75.0, "resets": int(time.time()) + 86400}]}
    merged = usage.merge(fresher_api, r429)
    assert merged["state"] == "failed" and merged["src"] == "api" and merged["windows"][0]["pct"] == 75.0
    assert merged["at"] == fresher_api["at"] and merged["wait"] == usage.RATE_WAIT
    assert merged["note"] == "rate limited: trying again in 5 minutes" and "_fail" not in merged

    # A rollout that IS newer than the cached reading wins with state="ok"
    older_api = {**fresher_api, "at": r429["at"] - 3600}
    merged_newer = usage.merge(older_api, r429)
    assert merged_newer["state"] == "ok" and merged_newer["src"] == "rollout" and merged_newer["windows"][0]["pct"] == 20.0
    assert "_fail" not in merged_newer

    # Torn auth.json falls back to rollout (and preserves fresher API via merge too)
    (provider_home / ".codex" / "auth.json").write_text('{"tokens": {"access_')
    torn = usage.fetch("codex")
    assert torn["src"] == "rollout" and "last session" in torn["note"]
    assert usage.merge(fresher_api, torn)["windows"][0]["pct"] == 75.0 and usage.merge(fresher_api, torn)["state"] == "failed"

    (day / "rollout-a.jsonl").rename(day / "rollout-a.off")
    assert usage.fetch("codex")["state"] == "failed"

    # Trailing invalid rate_limits line does not hide an earlier valid line in the same rollout file
    invalid_rl = {"timestamp": "2026-11-24T21:00:00.000Z", "payload": {"rate_limits": {"primary": {"used_percent": None, "window_minutes": 300}}}}
    (day / "rollout-a.jsonl").write_text(json.dumps(rl) + "\n" + json.dumps(invalid_rl) + "\n")
    assert usage.fetch("codex")["windows"][0]["pct"] == 20.0

    # Window with no reset time is unknown, not reset
    (day / "rollout-a.jsonl").write_text(json.dumps({"payload": {"rate_limits": {"primary": {"used_percent": 40, "window_minutes": 300}}}}) + "\n")
    assert usage.fetch("codex")["windows"][0]["pct"] == 40.0

    # API-key-only (no auth.json) reads rollout; long sessions found by mtime across last 7 day folders
    (provider_home / ".codex" / "auth.json").unlink()
    sess = provider_home / ".codex" / "sessions" / "2026" / "11"
    for d in ("18", "22", "23", "24"):
        (sess / d).mkdir(parents=True, exist_ok=True)
    (sess / "18" / "rollout-long.jsonl").write_text(json.dumps(rl) + "\n")
    for i, d in enumerate(("22", "23", "24")):
        (sess / d / f"rollout-{d}.jsonl").write_text(json.dumps({"type": "x"}) + "\n")
        os.utime(sess / d / f"rollout-{d}.jsonl", (time.time() - 3600 * (3 - i), time.time() - 3600 * (3 - i)))
    (day / "rollout-a.jsonl").unlink()
    assert usage.fetch("codex")["windows"][0]["pct"] == 20.0

    # Older rollout whose windows have all reset doesn't hide an older-mtime rollout with live limits
    old = {
        "timestamp": "2026-11-20T08:00:00.000Z",
        "payload": {"rate_limits": {"primary": {"used_percent": 99.0, "window_minutes": 300, "resets_in_seconds": 300}}},
    }
    t = int(datetime(2026, 11, 20, 8, tzinfo=UTC).timestamp())
    assert usage.codex_windows(old["payload"]["rate_limits"], t)[0]["resets"] == t + 300
    (sess / "18" / "rollout-long.jsonl").unlink()
    (day / "rollout-a.jsonl").write_text(json.dumps(old) + "\n")
    assert usage.codex_rollout(provider_home / ".codex") is None and usage.fetch("codex")["state"] == "out"
    (day / "rollout-live.jsonl").write_text(json.dumps(rl) + "\n")
    os.utime(day / "rollout-live.jsonl", (time.time() - 600, time.time() - 600))
    os.utime(day / "rollout-a.jsonl", (time.time(), time.time()))
    assert usage.codex_rollout(provider_home / ".codex")["windows"][0]["pct"] == 20.0


def test_pi_providers_and_plan_preservation(provider_home, monkeypatch):
    future_ms = int((time.time() + 3600) * 1000)
    (provider_home / "pi" / "auth.json").write_text(json.dumps({"anthropic": {"type": "oauth", "access": "tok-p", "expires": future_ms}}))
    get, calls = _answers({usage.CLAUDE_URL: CLAUDE_REC})
    monkeypatch.setattr(usage, "_get", get)
    p = usage.fetch("pi")
    assert p["state"] == "ok" and p["windows"][0]["pct"] == 64.0 and calls[-1][1]["Authorization"] == "Bearer tok-p"
    assert p["next"] - p["tried"] == usage.RATE_WAIT

    (provider_home / "pi" / "settings.json").write_text(json.dumps({"defaultProvider": "openrouter"}))
    p = usage.fetch("pi")
    assert p["state"] == "na" and "openrouter" in p["note"]

    (provider_home / "pi" / "auth.json").write_text(json.dumps({"github-copilot": {"type": "oauth", "access": "old", "expires": 1000}}))
    (provider_home / "pi" / "settings.json").write_text(json.dumps({"defaultProvider": "github-copilot"}))
    assert usage.fetch("pi")["state"] == "na"

    (provider_home / "pi" / "settings.json").unlink()
    (provider_home / "pi" / "auth.json").write_text(json.dumps({
        "anthropic": {"type": "oauth", "access": "old", "expires": 1000},
        "openai-codex": {"type": "oauth", "access": "tok-r", "expires": future_ms},
    }))
    get, calls = _answers({usage.CODEX_URL: CODEX_REC})
    monkeypatch.setattr(usage, "_get", get)
    p = usage.fetch("pi")
    assert p["state"] == "ok" and calls[-1][1]["Authorization"] == "Bearer tok-r" and p["plan"] == "ChatGPT Pro"

    (provider_home / "pi" / "auth.json").write_text(json.dumps({"anthropic": {"type": "oauth", "access": "old", "expires": 1000}}))
    assert "expired" in usage.fetch("pi")["note"]

    # openai-codex keeps specific plan_type from API and falls back to "ChatGPT plan" when omitted
    (provider_home / "pi" / "auth.json").write_text(
        json.dumps({"openai-codex": {"type": "oauth", "access": "tok-q", "accountId": "acct-2", "expires": future_ms}})
    )
    (provider_home / "pi" / "settings.json").write_text(json.dumps({"defaultProvider": "openai-codex"}))
    no_plan = {"rate_limit": CODEX_REC["rate_limit"]}
    get, calls = _answers({usage.CODEX_URL: no_plan})
    monkeypatch.setattr(usage, "_get", get)
    p = usage.fetch("pi")
    assert p["windows"][0]["pct"] == 46.0 and calls[-1][1]["ChatGPT-Account-Id"] == "acct-2" and p["plan"] == "ChatGPT plan"


def test_http_errors_incomplete_read_redirects_and_permission_error(provider_home, monkeypatch):
    for code, want in ((429, "rate_limit"), (401, "auth"), (500, "http"), (302, "http")):
        with mock.patch.object(usage._OPENER, "open", side_effect=urllib.error.HTTPError("u", code, "x", {}, None)):
            with pytest.raises(usage.Failed) as ei:
                usage._get(usage.CLAUDE_URL, {})
            assert ei.value.code == want and (ei.value.wait == usage.RATE_WAIT) == (code == 429)

    rreq = urllib.request.Request(usage.CLAUDE_URL, headers={"Authorization": "Bearer secret"})
    assert usage._NoRedirect().redirect_request(rreq, None, 302, "Found", {}, "https://evil.example/") is None
    with pytest.raises(urllib.error.HTTPError) as ei:
        usage._OPENER.error("http", rreq, None, 302, "Found", {"Location": "https://evil.example/"})
    assert ei.value.code == 302

    for exc in (urllib.error.URLError("down"), http.client.IncompleteRead(b"part"), http.client.BadStatusLine("bad")):
        with mock.patch.object(usage._OPENER, "open", side_effect=exc):
            with pytest.raises(usage.Failed) as ei:
                usage._get(usage.CLAUDE_URL, {})
            assert ei.value.code == "network"

    # IncompleteRead triggers Codex rollout fallback instead of generic unexpected failure
    (provider_home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-x"}}))
    day = provider_home / ".codex" / "sessions" / "2026" / "11" / "24"
    day.mkdir(parents=True)
    (day / "rollout-a.jsonl").write_text(json.dumps(_rollout_line(pct=33.0)) + "\n")
    with mock.patch.object(usage._OPENER, "open", side_effect=http.client.IncompleteRead(b"half")):
        r = usage.fetch("codex")
        assert r["state"] == "ok" and r["src"] == "rollout" and r["windows"][0]["pct"] == 33.0

    # PermissionError on a sign-in file raises Failed("permission"), not SignedOut
    cred = provider_home / ".claude" / ".credentials.json"
    cred.write_text("{}")
    with mock.patch("builtins.open", side_effect=PermissionError("denied")):
        f = usage.fetch("claude")
        assert f["state"] == "failed" and "sign-in file" in f["note"]


def test_boundary_helpers_and_unexpected_exception():
    with mock.patch.dict(usage.SOURCES, {"claude": mock.Mock(side_effect=TypeError("x"))}):
        u = usage.fetch("claude")
        assert u["state"] == "failed" and u["next"] > u["tried"] and "unexpected" in u["note"]

    assert usage._epoch(float("inf")) is None and usage._epoch(True) is None
    assert usage._epoch("2026-11-28T07:00:00") == int(datetime(2026, 11, 28, 7, tzinfo=UTC).timestamp())
    assert usage._epoch("2026-11-28T07:00:00z") == int(datetime(2026, 11, 28, 7, tzinfo=UTC).timestamp())
    assert usage._win("5h", float("nan"), 0) is None
    assert usage._expired(float("inf")) is False and usage._expired(0) is False and usage._expired(1000) is True
    assert usage._expired("2020-01-01T00:00:00Z") is True and usage._expired("2099-01-01T00:00:00Z") is False
    assert usage._span_label(True) == "Limit" and usage._span_label(float("nan")) == "Limit" and usage._span_label(float("inf")) == "Limit"
    assert usage._span_label(900) == "15m" and usage._span_label(1800) == "30m" and usage._span_label(10) == "1m"
    assert usage.codex_windows({"primary": {"used_percent": 12, "window_minutes": {"bad": 1}, "resets_in_seconds": False}}) == [
        {"label": "Limit", "pct": 12.0, "resets": None}
    ]
    assert usage.codex_windows({"primary": {"used_percent": 5, "window_seconds": 18000}})[0]["label"] == "5h"
    assert usage.codex_windows({"primary_window": {"used_percent": 25, "limit_window_seconds": 3600, "reset_after_seconds": 120}}, at=1000) == [
        {"label": "1h", "pct": 25.0, "resets": 1120}
    ]


def test_current_cache_self_healing_and_save_errors(monkeypatch):
    fetched = []

    def fake_fetch(name):
        fetched.append(name)
        now = int(time.time())
        if name == "codex":
            return {"id": name, "name": "Codex", "state": "out", "tried": now, "next": now + 300}
        return {"id": name, "name": name.title(), "state": "ok", "tried": now, "at": now, "windows": [], "next": now + 60}

    monkeypatch.setenv("GREENLIGHT_USAGE", "")
    monkeypatch.setattr(usage, "fetch", fake_fetch)
    monkeypatch.setattr(usage.harness, "installed", lambda n: n != "gemini")

    (usage._state() / "usage.json").unlink(missing_ok=True)
    assert [p["id"] for p in usage.current(["pi", "codex", "claude", "gemini", "claude", "", "  "])] == ["pi", "claude"]
    assert sorted(fetched) == ["claude", "codex", "pi"]

    fetched.clear()
    assert [p["id"] for p in usage.current(["pi", "claude"])] == ["pi", "claude"] and not fetched

    usage.current(["pi", "claude"], since=time.time() + 30)
    assert not fetched

    e = json.loads((usage._state() / "usage.json").read_text())
    for v in e["p"].values():
        v["tried"] -= 20
    (usage._state() / "usage.json").write_text(json.dumps(e))
    usage.current(["pi", "claude"], since=time.time())
    assert sorted(fetched) == ["claude", "pi"]

    fetched.clear()
    usage.current(["claude"], force=True)
    assert fetched == ["claude"]
    assert usage.current(["claude"], refresh_ok=False)[0]["state"] == "ok"

    # Non-list CONFIG["agents"] falls back to defaults instead of splitting characters
    fetched.clear()
    monkeypatch.setitem(usage.CONFIG, "agents", "claude")
    assert [p["id"] for p in usage.current()] == ["claude", "agy"]
    assert usage.current([]) == []

    # Corrupt cache entries in usage.json self-heal instead of bricking meters
    fetched.clear()
    (usage._state() / "usage.json").write_text(json.dumps({"p": {"claude": "bad", "pi": {"next": None, "tried": "x"}}}))
    assert [p["id"] for p in usage.current(["claude", "pi"])] == ["claude", "pi"]
    assert sorted(fetched) == ["claude", "pi"]

    # TOCTOU: another process writing usage.json before we acquire _lock() is seen after reloading inside the lock
    fetched.clear()
    (usage._state() / "usage.json").unlink(missing_ok=True)
    orig_lock = usage._lock

    @usage.contextlib.contextmanager
    def racing_lock():
        with orig_lock() as mine:
            now = int(time.time())
            (usage._state() / "usage.json").write_text(
                json.dumps({"p": {"claude": {"id": "claude", "name": "Claude", "state": "ok", "tried": now, "at": now, "windows": [], "next": now + 60}}})
            )
            yield mine

    with mock.patch.object(usage, "_lock", racing_lock):
        assert usage.current(["claude"])[0]["state"] == "ok" and not fetched

    # _save OSError cleans up temp file and current() still returns freshly fetched data
    fetched.clear()
    with mock.patch.object(usage.os, "replace", side_effect=OSError("rofs")):
        assert usage.current(["claude"], force=True)[0]["state"] == "ok"
    assert not list(usage._state().glob("usage.json.*"))

    # _lock OSError falls back to cached data rather than crashing
    with mock.patch.object(usage, "_lock", side_effect=OSError("rofs")):
        assert usage.current(["claude"])[0]["state"] == "ok"

    # Off switch and backoff due() check
    monkeypatch.setenv("GREENLIGHT_USAGE", "off")
    assert usage.current(["claude"]) == []
    assert not usage.due({"tried": 100, "next": 400, "wait": 300}, 200, 150)
    assert usage.due({"tried": 100, "next": 160}, 200, 150)
    assert usage.due("corrupt", 200, 150) and usage.due({"next": None}, 200, 150)


def test_current_groups_configured_subscriptions_from_cache(monkeypatch):
    import greenlight

    monkeypatch.setenv("GREENLIGHT_USAGE", "")
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": [
        {"id": "a", "label": "Work", "config_dir": "/tmp/claude-a"},
        {"id": "b", "label": "Personal", "config_dir": "/tmp/claude-b"},
    ]}})
    now = int(time.time())
    (usage._state() / "usage.json").write_text(json.dumps({"p": {
        "claude#a": {"id": "claude#a", "name": "Claude", "state": "ok", "at": now,
                     "windows": [{"label": "5h", "pct": 100, "resets": now + 3600}]},
        "claude#b": {"id": "claude#b", "name": "Claude", "state": "out"},
    }}))
    cards = usage.current(["claude"], refresh_ok=False)
    assert len(cards) == 1 and cards[0]["id"] == "claude"
    assert [(s["id"], s["label"], s["state"]) for s in cards[0]["subscriptions"]] == [
        ("a", "Work", "ok"), ("b", "Personal", "out")]
    assert cards[0]["subscriptions"][0]["windows"][0]["resets"] == now + 3600


def test_subscription_credential_paths_are_stable_across_callers(monkeypatch, tmp_path):
    import greenlight
    import subscriptions

    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"claude": {"subscriptions": [
        {"id": "a", "config_dir": "relative/claude"},
    ]}})
    with pytest.raises(ValueError, match="absolute or"):
        subscriptions.for_harness("claude")
    monkeypatch.setitem(greenlight.CONFIG["harnesses"]["claude"], "subscriptions", [
        {"id": "a", "config_dir": str(tmp_path / "claude-a")},
    ])
    before = subscriptions.environment("claude", "a")
    monkeypatch.chdir(tmp_path)
    assert subscriptions.environment("claude", "a") == before


def test_dashboard_and_terminal_usage_blocks_stay_identical():
    """dashboard.html and terminal.html share inline CSS and JS for usage meters; guard against drift."""
    dash = (ROOT / "app" / "dashboard.html").read_text()
    term = (ROOT / "app" / "terminal.html").read_text()
    for start, end in (("/* usage-meters:start */", "/* usage-meters:end */"), ("// usage-meters:start", "// usage-meters:end")):
        assert start in dash and end in dash and start in term and end in term
        d_blk = dash.split(start, 1)[1].split(end, 1)[0]
        t_blk = term.split(start, 1)[1].split(end, 1)[0]
        assert d_blk == t_blk, f"usage-meters block drifted between dashboard.html and terminal.html ({start})"


def test_usage_includes_active_accounts_outside_fallback_order(gl_home, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    monkeypatch.setattr(usage, "STATE", gl_home)
    monkeypatch.setitem(usage.CONFIG, "agents", ["codex"])
    monkeypatch.setitem(usage.harness.CONFIG, "harnesses", {"pi": {"enabled": False}})
    entries = {h: {"id": h, "state": "ok", "windows": []} for h in ("pi", "codex", "agy")}
    entries["agy"]["other"] = [{"label": "5h", "pct": 0, "scope": "Claude and GPT private description"},
                               {"label": "Week", "pct": 100, "scope": "Gemini", "retained": True}]
    usage._save({"p": entries})
    result = usage.current(refresh_ok=False)
    assert [p["id"] for p in result] == ["codex", "agy"]
    monkeypatch.setitem(usage.CONFIG, "agents", None)
    assert usage.current(refresh_ok=False) == result
    assert result[1]["pools"] == [{"label": "5h", "pct": 0, "family": "Claude + GPT"},
                                  {"label": "Week", "pct": 100, "family": "Gemini", "retained": True}]


def test_usage_default_order_combines_subscriptions_and_active_sources(gl_home, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    monkeypatch.setattr(usage, "STATE", gl_home)
    monkeypatch.setitem(usage.CONFIG, "agents", ["claude"])
    monkeypatch.setitem(usage.harness.CONFIG, "harnesses", {
        "claude": {"subscriptions": [
            {"id": "work", "label": "Work", "config_dir": str(gl_home / "claude-work")},
            {"id": "personal", "label": "Personal", "config_dir": str(gl_home / "claude-personal")},
        ]},
    })
    entries = {
        "claude#work": {"id": "claude#work", "name": "Claude", "state": "ok", "windows": [{"label": "Opus", "pct": 50}]},
        "agy": {"id": "agy", "name": "Antigravity", "state": "ok", "windows": [],
                "other": [{"label": "Week", "pct": 100, "scope": "Gemini", "retained": True}]},
    }
    monkeypatch.setattr(usage.harness, "installed", lambda h: h != "claude")
    assert usage.refresh(entries, ["claude#personal"], force=True) is True
    assert entries["claude#personal"]["name"] == "Claude" and entries["claude#personal"]["state"] == "out"
    usage._save({"p": entries})
    result = usage.current(refresh_ok=False)
    assert [p["id"] for p in result] == ["claude", "agy"]
    assert [(s["id"], s["name"], s["state"]) for s in result[0]["subscriptions"]] == [
        ("work", "Claude", "ok"), ("personal", "Claude", "out")]
    assert result[1]["pools"] == [{"label": "Week", "pct": 100, "family": "Gemini", "retained": True}]


def _write_fake_codex(tmp_path, script_body):
    exe = tmp_path / "fake-codex"
    exe.write_text("#!/usr/bin/env python3\n" + script_body)
    exe.chmod(0o755)
    return str(exe)


def test_codex_reset_capability_gated_by_credits_and_cli_support(provider_home, monkeypatch, tmp_path):
    """Reset metadata appears only when Codex reports applicable credits AND codex app-server confirms support;
    rollout fallbacks, failed refreshes, pi, and unsupported providers never expose reset."""
    codex_dir = provider_home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-c", "account_id": "acc-1"}}))
    future_exp = int(time.time()) + 86400 * 5

    # 1. available_count == 0 or applicable_available_count == 0 -> hidden, no app-server spawn
    orig_rpc = usage._codex_rpc
    spawned = []
    monkeypatch.setattr(usage, "_codex_rpc", lambda *a, **kw: spawned.append(a) or ("ok", {}))
    for rlc in (None, {"available_count": 0, "applicable_available_count": 0}, {"available_count": 2, "applicable_available_count": 0}):
        rec = {**CODEX_REC, **({"rate_limit_reset_credits": rlc} if rlc is not None else {})}
        monkeypatch.setattr(usage, "_get", lambda url, hdr, body=None, r=rec: r)
        entry = usage.fetch("codex")
        assert entry["state"] == "ok" and "reset" not in entry and "reset" not in usage.view(entry)
    assert not spawned, "no app-server probe when no applicable credits exist"

    # 2. pi calling _codex_api never inherits reset even if wham/usage returns applicable credits
    (provider_home / "pi" / "auth.json").write_text(json.dumps({"openai-codex": {"type": "oauth", "access": "tok-pi", "expires": int(time.time()) + 3600}}))
    with_credits = {**CODEX_REC, "rate_limit_reset_credits": {"available_count": 2, "applicable_available_count": 1}}
    monkeypatch.setattr(usage, "_get", lambda url, hdr, body=None: with_credits)
    pi_entry = usage.fetch("pi")
    assert pi_entry["state"] == "ok" and "reset" not in pi_entry and not spawned

    # 3. Real fake codex app-server subprocess verifies support and returns disclosure metadata
    fake_bin = _write_fake_codex(tmp_path, f"""
import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"userAgent": "fake"}}}}), flush=True)
    elif m == "account/rateLimits/read":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{
            "rateLimits": {{}},
            "rateLimitResetCredits": {{
                "availableCount": 2,
                "credits": [
                    {{"id": "cred_exp", "resetType": "codexRateLimits", "status": "redeemed", "grantedAt": 1}},
                    {{"id": "cred_ok", "resetType": "codexRateLimits", "status": "available", "grantedAt": 1,
                      "expiresAt": {future_exp}, "title": "Referral reset", "description": "Clears active Codex limits."}}
                ]
            }}
        }}}}), flush=True)
""")
    monkeypatch.setattr(usage, "_codex_rpc", orig_rpc)
    monkeypatch.setattr(usage.harness, "binary", lambda name: fake_bin if name == "codex" else name)
    monkeypatch.setattr(usage, "_get", lambda url, hdr, body=None: with_credits)
    ok_entry = usage.fetch("codex")
    assert ok_entry["state"] == "ok"
    v = usage.view(ok_entry)
    assert v["reset"]["supported"] is True
    assert v["reset"]["available"] == 1 and v["reset"]["total"] == 2
    assert v["reset"]["credit_id"] == "cred_ok" and v["reset"]["title"] == "Referral reset"
    assert v["reset"]["expires_at"] == future_exp
    assert "cannot be undone" in v["reset"]["cost"]

    # 4. Failed refresh drops reset (never keeps stale capability when state is failed)
    failed = usage.merge(ok_entry, {"id": "codex", "name": "Codex", "state": "failed", "note": "network", "tried": int(time.time()), "next": int(time.time()) + 60})
    assert failed["state"] == "failed" and "reset" not in usage.view(failed)

    # 5. Old/unsupported codex CLI hides reset instead of exposing a dead button
    bad_bin = _write_fake_codex(tmp_path, """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "account/rateLimits/read":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Method not found"}}), flush=True)
""")
    monkeypatch.setattr(usage.harness, "binary", lambda name: bad_bin if name == "codex" else name)
    no_cli = usage.fetch("codex")
    assert no_cli["state"] == "ok" and "reset" not in usage.view(no_cli)


def test_reset_subscription_executes_scoped_codex_reset_and_refreshes(provider_home, monkeypatch, tmp_path):
    """Executing a Codex reset runs codex app-server under only the confirmed subscription's CODEX_HOME,
    refreshes only that subscription's usage and next reset time, and leaves sibling subscriptions untouched."""
    import greenlight

    work_dir = tmp_path / "codex-work"
    pers_dir = tmp_path / "codex-personal"
    for d, tok in ((work_dir, "tok-work"), (pers_dir, "tok-pers")):
        d.mkdir()
        (d / "auth.json").write_text(json.dumps({"tokens": {"access_token": tok, "account_id": d.name}}))

    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["codex"])
    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"codex": {"subscriptions": [
        {"id": "work", "label": "Work", "home": str(work_dir)},
        {"id": "personal", "label": "Personal", "home": str(pers_dir)},
    ]}})
    now = int(time.time())
    usage._save({"p": {
        "codex#work": {"id": "codex#work", "name": "Codex", "state": "ok", "at": now - 60, "plan": "ChatGPT Pro",
                       "windows": [{"label": "5h", "pct": 100.0, "resets": now + 1800}],
                       "reset": {"supported": True, "available": 1, "credit_id": "cred_w"}},
        "codex#personal": {"id": "codex#personal", "name": "Codex", "state": "ok", "at": now - 30, "plan": "ChatGPT Plus",
                           "windows": [{"label": "5h", "pct": 42.0, "resets": now + 7200}]},
    }})

    log_file = tmp_path / "rpc-log.json"
    fake_bin = _write_fake_codex(tmp_path, f"""
import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}}), flush=True)
    elif m == "account/rateLimitResetCredit/consume":
        with open({str(log_file)!r}, "w") as f:
            json.dump({{"codex_home": os.environ.get("CODEX_HOME"), "params": msg.get("params")}}, f)
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"outcome": "reset"}}}}), flush=True)
""")
    monkeypatch.setattr(usage.harness, "binary", lambda name: fake_bin if name == "codex" else name)
    fetched_tokens = []
    new_reset = now + 5 * 3600

    def fake_get(url, hdr, body=None):
        fetched_tokens.append(hdr.get("Authorization"))
        return {"plan_type": "pro", "rate_limit": {"primary_window": {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": new_reset}},
                "rate_limit_reset_credits": {"available_count": 0, "applicable_available_count": 0}}

    monkeypatch.setattr(usage, "_get", fake_get)
    res = usage.reset_subscription("codex", "work", credit_id="cred_w", idempotency_key="idem-123")
    assert res["ok"] is True and res["status"] == "reset" and res["refresh_ok"] is True
    assert fetched_tokens == ["Bearer tok-work"], "only the confirmed subscription was refreshed"
    logged = json.loads(log_file.read_text())
    assert logged["codex_home"] == str(work_dir)
    assert logged["params"] == {"idempotencyKey": "idem-123", "creditId": "cred_w"}

    # Verify refreshed usage and untouched sibling subscription
    subs = {s["id"]: s for s in res["usage"][0]["subscriptions"]}
    assert subs["work"]["windows"][0]["pct"] == 0.0 and subs["work"]["windows"][0]["resets"] == new_reset
    assert "reset" not in subs["work"], "credit consumed -> Reset hidden"
    assert subs["personal"]["windows"][0]["pct"] == 42.0 and subs["personal"]["windows"][0]["resets"] == now + 7200
    assert subs["personal"]["at"] == now - 30, "sibling subscription untouched"


def test_reset_subscription_failure_modes_and_dash_wrapper(provider_home, monkeypatch, tmp_path):
    """Distinguishes failed display refresh from failed reset, reports uncertain outcomes,
    handles provider rejections, and rejects unsupported providers without touching state."""
    import dash

    codex_dir = provider_home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-c", "account_id": "acc"}}))
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = int(time.time())
    usage._save({"p": {"codex": {"id": "codex", "name": "Codex", "state": "ok", "at": now - 60,
                                 "windows": [{"label": "5h", "pct": 95.0, "resets": now + 900}],
                                 "reset": {"supported": True, "available": 1}}}})

    # 1. Unsupported providers fail cleanly without spawning anything
    for prov in ("claude", "agy", "gemini", "opencode", "pi"):
        r = usage.reset_subscription(prov)
        assert r["ok"] is False and r["status"] == "unsupported" and r["uncertain"] is False

    # 2. Unknown subscription rejected
    r_bad_sub = usage.reset_subscription("codex", "nope")
    assert r_bad_sub["ok"] is False and r_bad_sub["status"] == "failed" and r_bad_sub["uncertain"] is False

    orig_rpc = usage._codex_rpc
    # 3. Confirmed reset + failed display refresh -> ok: True, status: reset_refresh_failed, refresh_ok: False
    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("ok", {"outcome": "reset"}))
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: (_ for _ in ()).throw(usage.Failed("can't reach the usage API", "network")))
    r_ref_fail = usage.reset_subscription("codex")
    assert r_ref_fail["ok"] is True and r_ref_fail["status"] == "reset_refresh_failed" and r_ref_fail["refresh_ok"] is False
    assert "succeeded" in r_ref_fail["message"] and "refreshing" in r_ref_fail["message"]
    assert "reset" not in usage._load()["codex"], "stale reset capability cleared after confirmed reset"

    # 4. Provider declines: nothingToReset & noCredit
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: CODEX_REC)
    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("ok", {"outcome": "nothingToReset"}))
    r_ntr = usage.reset_subscription("codex")
    assert r_ntr["ok"] is False and r_ntr["status"] == "nothing_to_reset" and r_ntr["uncertain"] is False

    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("ok", {"outcome": "noCredit"}))
    r_nc = usage.reset_subscription("codex")
    assert r_nc["ok"] is False and r_nc["status"] == "no_credit" and r_nc["uncertain"] is False

    # 5. Drop/EOF AFTER sending consume -> uncertain outcome
    eof_bin = _write_fake_codex(tmp_path, """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "account/rateLimitResetCredit/consume":
        sys.exit(1)
""")
    monkeypatch.setattr(usage, "_codex_rpc", orig_rpc)
    monkeypatch.setattr(usage.harness, "binary", lambda name: eof_bin if name == "codex" else name)
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: CODEX_REC)
    r_unc = usage.reset_subscription("codex")
    assert r_unc["ok"] is False and r_unc["status"] == "uncertain" and r_unc["uncertain"] is True
    assert "uncertain" in r_unc["message"].lower()

    # 6. Pre-send failure (initialize fails) -> definite failed, NOT uncertain
    pre_bin = _write_fake_codex(tmp_path, "import sys; sys.exit(1)\n")
    monkeypatch.setattr(usage.harness, "binary", lambda name: pre_bin if name == "codex" else name)
    r_pre = usage.reset_subscription("codex")
    assert r_pre["ok"] is False and r_pre["status"] == "failed" and r_pre["uncertain"] is False

    # 7. RPC deterministic vs transient error classification + dash.usage_reset JSON wrapper
    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("rpc_error", {"code": -32601, "message": "Method not found"}))
    r_det = dash.usage_reset("codex", "default", json.dumps({"idempotency_key": "k-1"}))
    assert r_det["ok"] is False and r_det["status"] == "failed" and r_det["uncertain"] is False

    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("rpc_error", {"code": -32000, "message": "HTTP 503 service unavailable"}))
    r_tr = dash.usage_reset("codex", "default", "{}")
    assert r_tr["ok"] is False and r_tr["status"] == "uncertain" and r_tr["uncertain"] is True


def test_codex_rpc_handles_coalesced_notifications_and_post_reset_skips_stale_rollout(provider_home, monkeypatch, tmp_path):
    """Coalesced notification + response frames in one pipe write do not hang select(), and a post-reset API
    failure never falls back to a stale pre-reset rollout file to falsely claim refresh_ok."""
    codex_dir = provider_home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-c", "account_id": "acc"}}))
    # Write a fresh local rollout file with pre-reset 98% usage
    rdir = codex_dir / "sessions" / "2026" / "12" / "16"
    rdir.mkdir(parents=True)
    now = int(time.time())
    (rdir / "rollout-recent.jsonl").write_text(json.dumps(_rollout_line(resets_at=now + 3600, ts=datetime.fromtimestamp(now, UTC).isoformat(), pct=98.0)) + "\n")
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)

    # Fake codex writes an async notification AND the id:2 response in a single write() call
    burst_bin = _write_fake_codex(tmp_path, """
import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        os.write(1, (json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}) + "\\n").encode())
    elif m == "account/rateLimitResetCredit/consume":
        payload = (
            json.dumps({"jsonrpc": "2.0", "method": "account/rateLimits/updated", "params": {}}) + "\\n"
            + json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": "reset"}}) + "\\n"
        ).encode()
        os.write(1, payload)
""")
    monkeypatch.setattr(usage.harness, "binary", lambda name: burst_bin if name == "codex" else name)
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: (_ for _ in ()).throw(usage.Failed("can't reach the usage API", "network")))

    t0 = time.monotonic()
    res = usage.reset_subscription("codex")
    assert time.monotonic() - t0 < 5.0, "coalesced notification + response must not block until timeout"
    assert res["ok"] is True and res["status"] == "reset_refresh_failed" and res["refresh_ok"] is False
    assert "succeeded, but refreshing displayed usage failed" in res["message"]


def test_codex_rpc_kills_sigterm_ignoring_child_and_handles_unterminated_eof(monkeypatch, tmp_path):
    """_codex_rpc suppresses TimeoutExpired in finally so proc.kill() runs and a confirmed result is preserved,
    and _codex_rpc_read parses a trailing frame without a final newline on EOF."""
    stubborn_bin = _write_fake_codex(tmp_path, """
import json, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif m == "account/rateLimitResetCredit/consume":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": "reset"}}), flush=True)
        time.sleep(30)
""")
    monkeypatch.setattr(usage.harness, "binary", lambda name: stubborn_bin if name == "codex" else name)
    kind, res = usage._codex_rpc(os.environ.copy(), "account/rateLimitResetCredit/consume", {"idempotencyKey": "k-term"}, timeout=5)
    assert kind == "ok" and res == {"outcome": "reset"}

    no_nl_bin = _write_fake_codex(tmp_path, """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif m == "account/rateLimits/read":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"rateLimitResetCredits": {"availableCount": 1}}}))
        sys.stdout.flush()
        sys.exit(0)
""")
    monkeypatch.setattr(usage.harness, "binary", lambda name: no_nl_bin if name == "codex" else name)
    kind2, res2 = usage._codex_rpc(os.environ.copy(), "account/rateLimits/read", {}, timeout=5)
    assert kind2 == "ok" and res2 == {"rateLimitResetCredits": {"availableCount": 1}}

    # Oversized frame exceeding _CODEX_RPC_MAX_BUF is rejected as bad_reply -> uncertain post-send
    huge_bin = _write_fake_codex(tmp_path, """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif m == "account/rateLimitResetCredit/consume":
        sys.stdout.write("x" * 200)
        sys.stdout.flush()
""")
    monkeypatch.setattr(usage, "_CODEX_RPC_MAX_BUF", 64)
    monkeypatch.setattr(usage.harness, "binary", lambda name: huge_bin if name == "codex" else name)
    kind3, note3 = usage._codex_rpc(os.environ.copy(), "account/rateLimitResetCredit/consume", {"idempotencyKey": "k-big"}, timeout=5)
    assert kind3 == "uncertain" and "unreadable reply" in note3


def test_refresh_single_waits_for_held_usage_lock_and_persists(provider_home, monkeypatch):
    """_refresh_single serializes behind an in-flight usage.current() holding usage.lock >2s and persists to usage.json."""
    import fcntl
    import threading

    codex_dir = provider_home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-c", "account_id": "acc"}}))
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = int(time.time())
    usage._save({"p": {"codex": {"id": "codex", "name": "Codex", "state": "ok", "at": now - 60,
                                 "windows": [{"label": "5h", "pct": 95.0, "resets": now + 900}]}}})
    fresh_rec = {
        "plan_type": "pro",
        "rate_limit": {"primary_window": {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": now + 18000}},
    }
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: fresh_rec)

    usage._state().mkdir(parents=True, exist_ok=True)
    lock_held = threading.Event()

    def hold_lock():
        with open(usage._state() / "usage.lock", "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            lock_held.set()
            time.sleep(2.2)  # exceeds the old 1.9s retry limit

    holder = threading.Thread(target=hold_lock)
    holder.start()
    lock_held.wait(timeout=2.0)
    try:
        entry, _ = usage._refresh_single("codex", "default", require_live=True)
    finally:
        holder.join(timeout=5.0)
    assert entry["state"] == "ok" and entry["windows"][0]["pct"] == 0.0
    saved = usage._load()["codex"]
    assert saved["windows"][0]["pct"] == 0.0, "post-reset usage must be persisted to usage.json after lock release"


def test_uncertain_reset_skips_stale_rollout_and_normalizes_reset_edge_cases(provider_home, monkeypatch, capsys):
    """Uncertain resets skip stale rollout fallback, normalize null counts & ISO/ms expiry, classify -32603/word-boundary HTTP errors, and work via dash CLI."""
    import io

    import dash

    codex_dir = provider_home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok-c", "account_id": "acc"}}))
    rdir = codex_dir / "sessions" / "2026" / "12" / "16"
    rdir.mkdir(parents=True)
    now = int(time.time())
    (rdir / "rollout-recent.jsonl").write_text(json.dumps(_rollout_line(resets_at=now + 3600, ts=datetime.fromtimestamp(now, UTC).isoformat(), pct=98.0)) + "\n")
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)

    # 1. Uncertain RPC error classification: reqwest/HTTP/codex-rs 5xx vs 4xx + false-positive guards
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "upstream failure"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "upstream timed out after 400 ms"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "HTTP 502 upstream error (req-404)"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "HTTP status server error (502 Bad Gateway) for url (https://chatgpt.com/x)"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "HTTP/1.1 502 Bad Gateway"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "status code 502"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "POST http://400.local/consume failed: 502 Bad Gateway"}) is True
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "HTTP 404 resource missing"}) is False
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "HTTP status client error (400 Bad Request) for url (https://chatgpt.com/x)"}) is False
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "POST https://chatgpt.com/consume failed: 400 Bad Request; body={}"}) is False
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "POST https://chatgpt.com/consume failed: 422 Unprocessable Entity"}) is False
    assert usage._is_uncertain_rpc_error({"code": -32603, "message": "HTTP/1.1 409 Conflict"}) is False
    assert usage._is_uncertain_rpc_error({"code": -32000, "message": "failed fetching http://500.example.com/x"}) is False

    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=20: ("rpc_error", {"code": -32603, "message": "upstream failure"}))
    monkeypatch.setattr(usage, "_get", lambda *a, **kw: (_ for _ in ()).throw(usage.Failed("can't reach the usage API", "network")))
    res_unc = usage.reset_subscription("codex")
    assert res_unc["ok"] is False and res_unc["status"] == "uncertain" and res_unc["refresh_ok"] is False
    assert "Display refresh also failed" in res_unc["message"]

    # 2. null applicable_available_count falls back to available_count; ISO & ms expiresAt normalize to epoch seconds
    assert usage._codex_reset_counts({"rate_limit_reset_credits": {"available_count": 2, "applicable_available_count": None}}) == (2, 2)
    iso_exp = datetime.fromtimestamp(now + 86400, UTC).isoformat()
    monkeypatch.setattr(usage, "_codex_rpc", lambda env, m, p, timeout=10: ("ok", {
        "rateLimitResetCredits": {"availableCount": 2, "credits": [
            {"id": "c-ms", "status": "available", "resetType": "codexRateLimits", "expiresAt": (now + 172800) * 1000},
            {"id": "c-iso", "status": "available", "resetType": "codexRateLimits", "expiresAt": iso_exp},
        ]},
    }))
    meta = usage._codex_reset_meta(None, 2, 2)
    assert meta is not None and meta["credit_id"] == "c-iso" and meta["expires_at"] == now + 86400

    # 3. dash._cli_misc(['usage-reset', ...]) dispatches cleanly and returns uncertain JSON on uncaught error
    monkeypatch.setattr(dash.sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(usage, "reset_subscription", lambda prov, sub_id="default", **kw: {"ok": True, "status": "reset", "provider": prov, "subscription": sub_id})
    assert dash._cli_misc(["usage-reset", "codex", "default"]) is True
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["ok"] is True and cli_out["status"] == "reset"

    monkeypatch.setattr(dash.sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(usage, "reset_subscription", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert dash._cli_misc(["usage-reset", "codex", "default"]) is True
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False and err_out["status"] == "uncertain" and err_out["uncertain"] is True


def test_default_ttl_300s_config_override_and_lca_plan_cache(provider_home, monkeypatch):
    """codex and agy default to 300s TTL (matching Claude), honor config['usage'] overrides,
    and agy caches loadCodeAssist plan tier across refreshes until expired or token rotates."""
    import greenlight

    (provider_home / ".codex" / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "tok-x", "account_id": "acct-1"}})
    )
    _agy_token(provider_home)
    monkeypatch.setattr(usage, "_agy_cli_usage", mock.Mock(side_effect=usage.Failed("no cli", "cli")))
    q, s, lca = (usage.AGY_URL + m for m in ("retrieveUserQuota", "retrieveUserQuotaSummary", "loadCodeAssist"))
    get, calls = _answers({usage.CODEX_URL: CODEX_REC, s: AGY_SUMMARY, q: AGY_QUOTA, lca: GOOGLE_LCA})
    monkeypatch.setattr(usage, "_get", get)

    cx = usage.fetch("codex")
    assert cx["next"] - cx["tried"] == usage.RATE_WAIT and cx["wait"] == usage.RATE_WAIT
    ag = usage.fetch("agy")
    assert ag["next"] - ag["tried"] == usage.RATE_WAIT and ag["wait"] == usage.RATE_WAIT
    assert ag["plan"] == "Google AI Ultra" and "plan_at" in ag and "plan_fp" in ag

    # Explicit user config override is respected for both provider-specific and global ttl
    monkeypatch.setitem(greenlight.CONFIG, "usage", {"ttl": 120, "codex_ttl": 90})
    assert usage.fetch("codex")["wait"] == 90
    assert usage.fetch("agy")["wait"] == 120
    monkeypatch.setitem(greenlight.CONFIG, "usage", {"providers": {"agy": {"ttl": 45}}})
    ag_fast = usage.fetch("agy")
    assert ag_fast["next"] - ag_fast["tried"] == 45

    # Cached plan avoids loadCodeAssist HTTP call on subsequent refresh within PLAN_CACHE_TTL
    calls.clear()
    monkeypatch.setattr(usage.harness, "installed", lambda n: True)
    entries = {"agy": ag}
    assert usage.refresh(entries, ["agy"], force=True) is True
    assert lca not in [c[0] for c in calls], "cached loadCodeAssist plan should skip HTTP call"
    assert entries["agy"]["plan"] == "Google AI Ultra"

    # Expired plan_at triggers a fresh loadCodeAssist call
    calls.clear()
    entries["agy"]["plan_at"] = int(time.time()) - usage.PLAN_CACHE_TTL - 10
    assert usage.refresh(entries, ["agy"], force=True) is True
    assert lca in [c[0] for c in calls], "expired plan cache should refresh loadCodeAssist"


def test_current_stale_while_revalidate_nonblocking_deduplicated(gl_home, monkeypatch):
    """usage.current(..., blocking=False) and usage.nonblocking() return cached usage.json immediately,
    deduplicate concurrent background refreshes, and persist updated entries without blocking callers."""
    import threading

    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    monkeypatch.setattr(usage, "STATE", gl_home)
    monkeypatch.setattr(usage.harness, "installed", lambda n: True)
    stale_ts = int(time.time()) - 600
    usage._save({"p": {
        "claude": {"id": "claude", "name": "Claude", "state": "ok", "tried": stale_ts, "at": stale_ts,
                   "next": stale_ts + 300, "windows": [{"label": "5h", "pct": 10.0, "resets": None}]},
    }})

    started = threading.Event()
    release = threading.Event()
    fetch_calls: list[str] = []

    def slow_fetch(name):
        fetch_calls.append(name)
        started.set()
        release.wait(timeout=5.0)
        now = int(time.time())
        return {"id": name, "name": "Claude", "state": "ok", "tried": now, "at": now,
                "next": now + 300, "windows": [{"label": "5h", "pct": 55.0, "resets": None}]}

    monkeypatch.setattr(usage, "fetch", slow_fetch)
    try:
        t0 = time.monotonic()
        with usage.nonblocking():
            r1 = usage.current(["claude"])
            r2 = usage.current(["claude"])
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"stale-while-revalidate blocked for {elapsed:.2f}s"
        assert r1[0]["windows"][0]["pct"] == 10.0 and r2[0]["windows"][0]["pct"] == 10.0
        assert started.wait(timeout=2.0), "background refresh should have started"
        release.set()
        assert usage.wait_background(timeout=3.0) is True
        assert fetch_calls == ["claude"], "concurrent stale calls must deduplicate to one refresh"
        r3 = usage.current(["claude"], refresh_ok=False)
        assert r3[0]["windows"][0]["pct"] == 55.0
    finally:
        release.set()
        usage.wait_background(timeout=3.0)


def test_nonblocking_does_not_stall_process_exit(tmp_path):
    """usage.nonblocking() background refresh must not stall interpreter exit via ThreadPoolExecutor atexit."""
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    gl_home = tmp_path / "gl"
    gl_home.mkdir()
    stale = int(time.time()) - 600
    (gl_home / "usage.json").write_text(json.dumps({"p": {
        "claude": {"id": "claude", "name": "Claude", "state": "ok", "tried": stale, "at": stale,
                   "next": stale + 300, "windows": [{"label": "5h", "pct": 10.0, "resets": None}]},
        "codex": {"id": "codex", "name": "Codex", "state": "ok", "tried": stale, "at": stale,
                  "next": stale + 300, "windows": [{"label": "5h", "pct": 20.0, "resets": None}]},
    }}))
    code = (
        f"import sys, time; sys.path.insert(0, {str(scripts_dir)!r}); "
        "import usage; "
        "usage.harness.installed = lambda n: True; "
        "usage.fetch = lambda name: (time.sleep(1.5), {'id': name, 'state': 'ok', 'tried': int(time.time()), 'next': int(time.time()) + 300, 'windows': []})[1]; "
        "t0 = time.monotonic(); "
        "ctx = usage.nonblocking(); "
        "ctx.__enter__(); "
        "res = usage.current(['claude', 'codex']); "
        "ctx.__exit__(None, None, None); "
        "time.sleep(0.1); "
        "print(f'DONE:{len(res)}:{time.monotonic() - t0:.3f}', flush=True)"
    )
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home)}
    env.pop("GREENLIGHT_USAGE", None)
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10, check=True)
    wall = time.monotonic() - t0
    assert p.stdout.strip().startswith("DONE:2:"), p.stdout
    assert wall < 0.9, f"interpreter exit stalled waiting for background usage refresh ({wall:.2f}s)"


def test_nonblocking_detached_exits_fast_and_refreshes_usage_json(tmp_path):
    """usage.nonblocking(detached=True) exits immediately without leaking pipes, and refreshes usage.json asynchronously."""
    import hashlib

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    fake_home = tmp_path / "home"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gl_home = tmp_path / "gl"
    gl_home.mkdir()

    token = "detached-test-token-1"
    tok_dir = fake_home / ".gemini" / "antigravity-cli"
    tok_dir.mkdir(parents=True)
    (tok_dir / "antigravity-oauth-token").write_text(json.dumps({
        "token": {"access_token": token, "expiry": "2099-01-01T00:00:00Z"},
    }))
    cli_payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Neon",
                        "buckets": [
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.65, "reset_time": "2099-01-01T05:00:00Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5",
                        "buckets": [
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.80, "reset_time": "2099-01-01T05:00:00Z"},
                        ],
                    },
                ],
            },
        },
    }
    fake_agy = fake_bin / "agy"
    fake_agy.write_text(f"#!{sys.executable}\nimport json, time\ntime.sleep(0.6)\nprint(json.dumps({cli_payload!r}))\n")
    fake_agy.chmod(0o755)

    now = int(time.time())
    stale = now - 600
    fp = hashlib.sha256(token.encode()).hexdigest()[:12]
    (gl_home / "config.json").write_text(json.dumps({"agents": ["agy"]}))
    (gl_home / "usage.json").write_text(json.dumps({"p": {
        "agy": {
            "id": "agy", "name": "Antigravity", "state": "ok", "tried": stale, "at": stale,
            "next": stale + 300, "wait": 300, "plan": "Pro", "plan_at": now, "plan_fp": fp,
            "windows": [{"label": "5h", "pct": 10.0, "resets": None}],
        },
    }}))

    code = (
        f"import json, sys; sys.path.insert(0, {str(scripts_dir)!r}); "
        "import usage; "
        "ctx = usage.nonblocking(detached=True); "
        "ctx.__enter__(); "
        "res = usage.current(); "
        "ctx.__exit__(None, None, None); "
        "print(json.dumps(res), flush=True)"
    )
    env = {
        **os.environ,
        "GREENLIGHT_HOME": str(gl_home),
        "HOME": str(fake_home),
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
    }
    env.pop("GREENLIGHT_USAGE", None)

    t0 = time.monotonic()
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10, check=True)
    wall = time.monotonic() - t0
    cards = json.loads(p.stdout)
    assert cards and cards[0]["windows"][0]["pct"] == 10.0
    assert wall < 0.55, f"detached nonblocking caller stalled for {wall:.2f}s"

    # Wait for the detached worker to finish updating usage.json
    deadline = time.monotonic() + 5.0
    updated_pct = None
    while time.monotonic() < deadline:
        try:
            saved = json.loads((gl_home / "usage.json").read_text())
            pct = saved["p"]["agy"]["windows"][0]["pct"]
            if pct == 35.0:
                updated_pct = pct
                break
        except (OSError, ValueError, KeyError, IndexError):
            pass
        time.sleep(0.05)
    assert updated_pct == 35.0, "detached background worker should finish and persist refreshed usage.json"


def test_refresh_runs_providers_concurrently_without_thread_pool(gl_home, monkeypatch):
    """usage.refresh() still fetches multiple providers in parallel without concurrent.futures.ThreadPoolExecutor."""
    monkeypatch.setattr(usage, "STATE", gl_home)
    monkeypatch.setattr(usage.harness, "installed", lambda n: True)
    now = int(time.time())

    def slow(name):
        time.sleep(0.25)
        return {"id": name, "name": name.title(), "state": "ok", "tried": now, "at": now,
                "next": now + 300, "windows": [{"label": "5h", "pct": 12.0, "resets": None}]}

    monkeypatch.setattr(usage, "fetch", slow)
    entries = {}
    t0 = time.monotonic()
    assert usage.refresh(entries, ["claude", "codex"], force=True) is True
    elapsed = time.monotonic() - t0
    assert set(entries) == {"claude", "codex"}
    assert elapsed < 0.45, f"providers should fetch concurrently, took {elapsed:.2f}s"


def test_detached_refresh_skips_spawn_when_lock_busy_and_nested_mode_preserved(gl_home, monkeypatch):
    """Detached refresh skips spawning a second process when usage.lock is already held,
    and inner usage.nonblocking() preserves an outer detached=True scope."""
    monkeypatch.setattr(usage, "STATE", gl_home)
    monkeypatch.setattr(usage, "_BG_PROC", None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(usage.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))

    with usage._lock() as mine:
        assert mine is True
        assert usage._trigger_detached_refresh(0, False) is False
    assert spawned == [], "must not spawn detached refresh while usage.lock is held"

    with usage.nonblocking(detached=True):
        assert usage._NONBLOCKING.get() == "detached"
        with usage.nonblocking():
            assert usage._NONBLOCKING.get() == "detached"
        with usage.nonblocking(detached=False):
            assert usage._NONBLOCKING.get() == "thread"
        assert usage._NONBLOCKING.get() == "detached"


def test_parallel_run_propagates_worker_exception():
    """_parallel_run surfaces worker exceptions to the caller."""
    def boom():
        raise RuntimeError("fetch failed")

    with pytest.raises(RuntimeError, match="fetch failed"):
        usage._parallel_run([lambda: 1, boom])


