"""Unit tests for Track D production diagnostic-trail & .ips crash seeder (`scripts/bughunt_diag.py`)."""
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import bughunt_diag
import diag

REQUIRED_KEYS = {"oracle", "track", "fixture", "title", "summary", "details", "where", "reproducible"}
VALID_ORACLES = {"crash", "hang", "python_exception", "js_error"}


def _write_jsonl(path: Path, events: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write((ev if isinstance(ev, str) else json.dumps(ev)) + "\n")


def _write_ips(
    path: Path,
    *,
    signing_id: str = "dev.greenlight.app",
    build_version: str = "191d9a3",
    exc_type: str = "EXC_BAD_ACCESS",
    signal: str = "SIGSEGV",
    images: list[dict[str, Any]] | None = None,
    frames: list[dict[str, Any]] | None = None,
    mtime: float | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {"app_name": "Greenlight", "build_version": build_version}
    body = {
        "codeSigningID": signing_id,
        "exception": {"type": exc_type, "signal": signal},
        "usedImages": images
        or [
            {"name": "libsystem_kernel.dylib"},
            {"name": "Greenlight"},
        ],
        "faultingThread": 0,
        "threads": [
            {
                "frames": frames
                or [
                    {"imageIndex": 0, "symbol": "__pthread_kill"},
                    {"imageIndex": 1, "symbol": "App.tick"},
                    {"imageIndex": 1, "imageOffset": 0x1A2B},
                ]
            }
        ],
    }
    path.write_text(json.dumps(head) + "\n" + json.dumps(body) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _assert_finding_contract(findings: list[dict[str, Any]]) -> None:
    for f in findings:
        assert set(f.keys()) == REQUIRED_KEYS
        assert f["oracle"] in VALID_ORACLES
        assert f["track"] == "diag"
        assert f["fixture"] == "prod_diag"
        assert f["reproducible"] is False
        assert f["title"]
        assert f["summary"]
        assert f["where"]


def test_rotated_events_jsonl_and_window_filtering(gl_home: Path, tmp_path: Path) -> None:
    now = time.time()
    stale = now - 100 * 3600  # outside 72h window
    diag_dir = gl_home / "diag"

    _write_jsonl(
        diag_dir / "events.jsonl.2",
        [
            {
                "ts": stale,
                "comp": "greenlight",
                "kind": "uncaught",
                "err": "OldError",
                "msg_class": "other",
                "where": ["greenlight.py:10:old"],
                "run": "stale001",
            },
            {
                "ts": now - 3600,
                "comp": "dash",
                "kind": "dash_error",
                "err": "RuntimeError",
                "msg_class": "other",
                "where": ["ade_basement.py:303:worktrees", "ade_basement.py:64:tmux"],
                "run": "runrot02",
            },
            "{corrupt json line",
        ],
    )
    _write_jsonl(
        diag_dir / "events.jsonl.1",
        [
            {
                "ts": now - 1800,
                "comp": "dash",
                "kind": "dash_error",
                "err": "RuntimeError",
                "msg_class": "other",
                "where": ["ade_basement.py:64:tmux"],
                "run": "runrot01",
            }
        ],
    )
    _write_jsonl(
        diag_dir / "events.jsonl",
        [
            {
                "ts": now - 60,
                "comp": "greenlight",
                "kind": "uncaught",
                "err": "ValueError",
                "msg_class": "other",
                "where": ["greenlight.py:190:orca", "ade.py:150:dispatch"],
                "run": "runcur01",
            }
        ],
    )

    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=72,
        greenlight_home=gl_home,
        app_log=tmp_path / "missing-app.jsonl",
        ips_dir=tmp_path / "missing-ips",
    )
    _assert_finding_contract(findings)
    assert len(findings) == 2
    assert len(ctx) == 2

    # Uncaught sorts before non-uncaught python_exception
    assert findings[0]["where"] == "ade.py:150:dispatch"
    assert "ValueError" in findings[0]["title"]
    assert "runcur01" in findings[0]["details"]

    # Rotated .2 and .1 clustered together with count=2 and full stack preserved
    assert findings[1]["where"] == "ade_basement.py:64:tmux"
    assert "(2x)" in findings[1]["title"]
    assert "runrot02" in findings[1]["details"]
    assert "runrot01" in findings[1]["details"]
    assert "ade_basement.py:303:worktrees -> ade_basement.py:64:tmux" in findings[1]["details"]
    assert all("OldError" not in f["title"] for f in findings)


def test_app_jsonl_hangs_js_errors_and_prev_crash(gl_home: Path, tmp_path: Path) -> None:
    now = time.time()
    app_log = tmp_path / "app.jsonl"
    _write_jsonl(
        app_log,
        [
            # Short hang (<3.0s) must be ignored
            {"ts": now - 500, "comp": "app", "kind": "hang", "secs": 2.4, "run": "short1"},
            # Real hangs >= 3.0s
            {"ts": now - 400, "comp": "app", "kind": "hang", "secs": 3.5, "run": "hang01"},
            {"ts": now - 300, "comp": "app", "kind": "hang", "secs": 6.0, "run": "hang02"},
            {"ts": now - 200, "comp": "app", "kind": "hang", "secs": 12.5, "run": "hang03"},
            # JS error in dashboard
            {"ts": now - 150, "comp": "app", "kind": "js_error", "page": "dashboard", "name": "TypeError", "line": 412, "run": "js0001"},
            {"ts": now - 140, "comp": "app", "kind": "js_error", "page": "dashboard", "name": "TypeError", "line": 412, "run": "js0002"},
            # prev_crash spike (>=2)
            {"ts": now - 100, "comp": "app", "kind": "prev_crash", "v": "191d9a3", "run": "pc0001"},
            {"ts": now - 50, "comp": "app", "kind": "prev_crash", "v": "191d9a3", "run": "pc0002"},
        ],
    )

    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=24,
        greenlight_home=gl_home,
        app_log=app_log,
        ips_dir=tmp_path / "missing-ips",
    )
    _assert_finding_contract(findings)
    by_oracle = {f["oracle"]: f for f in findings}
    assert set(by_oracle.keys()) == {"crash", "hang", "js_error"}

    # Crash (prev_crash spike)
    assert by_oracle["crash"]["where"] == "app:prev_crash"
    assert "2 unclean exits" in by_oracle["crash"]["title"]
    assert "pc0001" in by_oracle["crash"]["details"]

    # Hang (only the 3 hangs >= 3.0s counted, with p50/p95/max)
    assert "n=3" in by_oracle["hang"]["title"]
    assert "p50=6.0s" in by_oracle["hang"]["title"]
    assert "max=12.5s" in by_oracle["hang"]["title"]
    assert "short1" not in by_oracle["hang"]["details"]

    # JS error
    assert by_oracle["js_error"]["where"] == "app/dashboard.html:412"
    assert "(2x)" in by_oracle["js_error"]["title"]
    assert len(ctx) == 3


def test_single_prev_crash_suppressed(gl_home: Path, tmp_path: Path) -> None:
    app_log = tmp_path / "app.jsonl"
    _write_jsonl(app_log, [{"ts": time.time() - 30, "comp": "app", "kind": "prev_crash", "v": "191d9a3", "run": "only1"}])

    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=24, greenlight_home=gl_home, app_log=app_log, ips_dir=tmp_path / "no-ips",
    )
    assert findings == []
    assert ctx == []


def test_ips_crash_parsing_clustering_and_filtering(gl_home: Path, tmp_path: Path) -> None:
    now = time.time()
    ips_dir = tmp_path / "DiagnosticReports"

    # Two matching Greenlight crashes -> clustered with count=2
    _write_ips(ips_dir / "Greenlight-2026-11-29-01.ips", build_version="191d9a3", mtime=now - 120)
    _write_ips(
        ips_dir / "greenlight-dev-2026-11-29-02.ips",
        signing_id="dev.greenlight.dev",
        build_version="191d9a3",
        images=[{"name": "libsystem_kernel.dylib"}, {"name": "Greenlight-abc123"}],
        frames=[
            {"imageIndex": 0, "symbol": "__pthread_kill"},
            {"imageIndex": 1, "symbol": "App.tick"},
        ],
        mtime=now - 60,
    )
    # Downloaded release bundle id -> included; near-collision prefix -> ignored
    _write_ips(
        ips_dir / "Greenlight-2026-11-29-03.ips",
        signing_id="io.github.cbarraford.greenlight",
        build_version="191d9a3",
        images=[{"name": "Greenlight"}],
        frames=[{"imageIndex": 0, "symbol": "ReleaseApp.boot"}],
        mtime=now - 45,
    )
    _write_ips(
        ips_dir / "GreenlightPhotos-2026.ips",
        signing_id="io.github.cbarraford.greenlightphotos",
        images=[{"name": "GreenlightPhotos"}],
        frames=[{"imageIndex": 0, "symbol": "Photos.open"}],
        mtime=now - 40,
    )
    # Non-Greenlight codeSigningID -> ignored
    _write_ips(ips_dir / "GreenlightOther-2026.ips", signing_id="com.other.app", mtime=now - 30)
    # Stale .ips outside window -> ignored
    _write_ips(ips_dir / "Greenlight-stale.ips", exc_type="EXC_CRASH", mtime=now - 200 * 3600)
    # Malformed .ips -> ignored safely
    (ips_dir / "Greenlight-corrupt.ips").write_text("not-json\nstill-not-json", encoding="utf-8")

    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=72, greenlight_home=gl_home, app_log=tmp_path / "no-app.jsonl", ips_dir=ips_dir,
    )
    _assert_finding_contract(findings)
    assert len(findings) == 3  # Greenlight:App.tick, greenlight-dev:App.tick, Greenlight:ReleaseApp.boot
    wheres = {f["where"] for f in findings}
    assert "Greenlight:App.tick" in wheres
    assert "greenlight-dev:App.tick" in wheres
    assert "Greenlight:ReleaseApp.boot" in wheres
    assert "GreenlightPhotos:Photos.open" not in wheres
    assert all(f["oracle"] == "crash" for f in findings)
    assert all("EXC_CRASH" not in f["title"] for f in findings)
    assert len(ctx) == 3


def test_transient_blip_suppression_vs_high_rate_surfacing(gl_home: Path, tmp_path: Path) -> None:
    now = time.time()
    events: list[dict[str, Any]] = [
        # 1) Low-rate network blip on cmd/glab: 2 failures + 18 successes = 10% (<25%) and count=2 (<3) -> SUPPRESSED
        *(
            {"ts": now - 500 + i, "comp": "greenlight", "kind": "cmd", "tool": "glab", "ok": True, "secs": 0.4}
            for i in range(18)
        ),
        *(
            {
                "ts": now - 400 + i, "comp": "greenlight", "kind": "cmd", "tool": "glab",
                "ok": False, "err": "RuntimeError", "msg_class": "network", "run": f"blip{i}",
            }
            for i in range(2)
        ),
        # 2) Standalone single transient timeout blip (no successes, count=1 < 3) -> SUPPRESSED
        {
            "ts": now - 350, "comp": "dash", "kind": "dash_error",
            "err": "TimeoutError", "msg_class": "timeout", "run": "lone01",
        },
        {
            "ts": now - 340, "comp": "chat", "kind": "chat_turn",
            "ok": False, "err": "OSError", "msg_class": "disk_full", "run": "full01",
        },
        # 3) High-rate auth failure on usage_fetch: 2 failures + 2 successes = 50% (>=25%, total=4) -> SURFACED
        *(
            {"ts": now - 300 + i, "comp": "dash", "kind": "usage_fetch", "ok": True, "secs": 0.2}
            for i in range(2)
        ),
        *(
            {
                "ts": now - 280 + i, "comp": "dash", "kind": "usage_fetch",
                "ok": False, "err": "Failed", "msg_class": "auth", "run": f"auth{i}",
            }
            for i in range(2)
        ),
        # 4) Recurring rate_limit (>=3 occurrences even at low rate) -> SURFACED
        *(
            {"ts": now - 250 + i, "comp": "greenlight", "kind": "cmd", "tool": "gh", "ok": True, "secs": 0.3}
            for i in range(20)
        ),
        *(
            {
                "ts": now - 200 + i, "comp": "greenlight", "kind": "cmd", "tool": "gh",
                "ok": False, "err": "RuntimeError", "msg_class": "rate_limit", "run": f"rl{i}",
            }
            for i in range(3)
        ),
        # 5) High-rate ssh_exit failure: 3 rc=255 out of 4 -> SURFACED
        {"ts": now - 100, "comp": "app", "kind": "ssh_exit", "verb": "dash", "rc": 0},
        *(
            {
                "ts": now - 90 + i, "comp": "app", "kind": "ssh_exit", "verb": "dash",
                "rc": 255, "msg_class": "network", "run": f"ssh{i}",
            }
            for i in range(3)
        ),
        # 6) One shared ssh connection dying among good calls (the app's direct retry recovers it) -> SUPPRESSED
        *({"ts": now - 80 + i, "comp": "app", "kind": "ssh_exit", "verb": "chat.send", "rc": 0} for i in range(20)),
        {"ts": now - 50, "comp": "app", "kind": "ssh_exit", "verb": "chat.send", "rc": 255, "msg_class": "ssh_mux", "run": "mux01"},
    ]

    _write_jsonl(gl_home / "diag" / "events.jsonl", events)
    findings, _ = bughunt_diag.run_diag_hunter(
        since_hours=24, greenlight_home=gl_home, app_log=tmp_path / "no-app.jsonl", ips_dir=tmp_path / "no-ips",
    )
    _assert_finding_contract(findings)
    titles = "\n".join(f["title"] for f in findings)
    details = "\n".join(f["details"] for f in findings)

    assert "blip0" not in details
    assert "lone01" not in details
    assert "full01" not in details
    assert "mux01" not in details
    assert "dash/usage_fetch" in titles
    assert "auth0" in details
    assert "rl0" in details
    assert "app/ssh_exit rc_255" in titles


@pytest.mark.parametrize("bad_host", ["", "   ", "-oProxyCommand=id", "host;rm -rf /", "host name", "host\nnext", "$(whoami)"])
def test_invalid_diag_host_rejected(bad_host: str, gl_home: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid diag_host"):
        bughunt_diag.run_diag_hunter(
            since_hours=24,
            diag_host=bad_host,
            greenlight_home=gl_home,
            app_log=tmp_path / "no-app.jsonl",
            ips_dir=tmp_path / "no-ips",
        )


def test_remote_diag_host_pull_and_unreachable_graceful(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    remote_ev = {
        "ts": now - 30,
        "comp": "dash",
        "kind": "uncaught",
        "err": "KeyError",
        "msg_class": "other",
        "where": ["dash.py:99:snapshot"],
        "run": "rem001",
    }
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(remote_ev) + "\n", stderr="")

    monkeypatch.setattr(bughunt_diag.subprocess, "run", fake_run)
    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=24,
        diag_host="alice@mini.local",
        greenlight_home=gl_home,
        app_log=tmp_path / "no-app.jsonl",
        ips_dir=tmp_path / "no-ips",
    )
    _assert_finding_contract(findings)
    assert len(findings) == 1
    assert findings[0]["where"] == "dash.py:99:snapshot"
    assert "rem001" in ctx[0]
    assert captured_cmds[0][:6] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--"]
    assert captured_cmds[0][6] == "alice@mini.local"
    # Hostname/username must never leak into emitted findings or context
    blob = json.dumps({"findings": findings, "ctx": ctx})
    assert "alice" not in blob and "mini.local" not in blob

    # Unreachable host fails gracefully without raising
    def fake_timeout(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 25)

    monkeypatch.setattr(bughunt_diag.subprocess, "run", fake_timeout)
    empty_findings, empty_ctx = bughunt_diag.run_diag_hunter(
        since_hours=24,
        diag_host="mini.local",
        greenlight_home=gl_home,
        app_log=tmp_path / "no-app.jsonl",
        ips_dir=tmp_path / "no-ips",
    )
    assert empty_findings == []
    assert empty_ctx == []


def test_privacy_redaction_paths_emails_and_leak_re(gl_home: Path, tmp_path: Path) -> None:
    now = time.time()
    (gl_home / "leak.re").write_text("SecretCorp\n", encoding="utf-8")
    diag._leak = False

    # Raw event attempting to smuggle private free-text fields & paths
    _write_jsonl(
        gl_home / "diag" / "events.jsonl",
        [
            {
                "ts": now - 60,
                "comp": "greenlight",
                "kind": "uncaught",
                "err": "RuntimeError",
                "msg_class": "other",
                "where": ["greenlight.py:42:run"],
                "run": "priv01",
                "message": "failed for /Users/secretuser/SecretCorp/repo alice@secretcorp.com",
                "path": "/home/secretuser/private",
            }
        ],
    )
    # .ips crash containing a path-bearing frame (must be dropped) + leak term in symbol
    ips_dir = tmp_path / "DiagnosticReports"
    _write_ips(
        ips_dir / "Greenlight-priv.ips",
        images=[{"name": "Greenlight"}, {"name": "/Users/secretuser/Evil.dylib"}],
        frames=[
            {"imageIndex": 1, "symbol": "leaked_path_frame"},
            {"imageIndex": 0, "symbol": "SecretCorpHandler.run"},
        ],
        mtime=now - 30,
    )

    findings, ctx = bughunt_diag.run_diag_hunter(
        since_hours=24, greenlight_home=gl_home, app_log=tmp_path / "no-app.jsonl", ips_dir=ips_dir,
    )
    _assert_finding_contract(findings)
    blob = json.dumps({"findings": findings, "ctx": ctx})
    assert "secretuser" not in blob
    assert "SecretCorp" not in blob
    assert "alice@secretcorp.com" not in blob
    assert "/Users/" not in blob
    assert "/home/" not in blob
    # Direct redaction helper check
    redacted = bughunt_diag._redact_pii("see /Users/bob/proj /home/carol/x dev@example.com SecretCorp")
    assert "/Users/bob" not in redacted
    assert "/home/carol" not in redacted
    assert "dev@example.com" not in redacted
    assert "SecretCorp" not in redacted


def test_cli_json_and_invalid_host_exit_code(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(diag, "app_path", lambda: tmp_path / "no-app.jsonl")
    monkeypatch.setattr(diag, "crash_dir", lambda: tmp_path / "no-ips")
    _write_jsonl(
        gl_home / "diag" / "events.jsonl",
        [
            {
                "ts": time.time() - 20,
                "comp": "greenlight",
                "kind": "uncaught",
                "err": "AssertionError",
                "msg_class": "other",
                "where": ["greenlight.py:77:check"],
                "run": "cli001",
            }
        ],
    )

    rc = bughunt_diag.main(["--since-hours", "24", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    _assert_finding_contract(payload["findings"])
    assert len(payload["findings"]) == 1
    assert len(payload["prompt_context_lines"]) == 1

    text_rc = bughunt_diag.main(["--since-hours", "24"])
    assert text_rc == 0
    text_out = capsys.readouterr().out
    assert "bughunt_diag: 1 finding(s)" in text_out
    assert "greenlight.py:77:check" in text_out

    assert bughunt_diag.main(["--diag-host=-bad"]) == 2
    assert bughunt_diag.main(["--diag-host", "bad;host"]) == 2


def test_remote_ssh_exports_homebrew_path_and_ips_handles_non_numeric_offset(
    gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # MEDIUM #4: _fetch_remote_events exports PATH before invoking python3 over non-interactive SSH
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(bughunt_diag.subprocess, "run", fake_run)
    bughunt_diag._fetch_remote_events("mini.local", since_hours=24, cutoff=0.0)
    assert len(captured_cmds) == 1
    remote_cmd = captured_cmds[0][-1]
    assert remote_cmd.startswith('export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" && '), remote_cmd

    # MEDIUM #5: _parse_ips_file handles null/string/bool imageOffset & bool faultingThread without TypeError
    now = time.time()
    ips_dir = tmp_path / "DiagnosticReports"
    _write_ips(
        ips_dir / "Greenlight-null-offset.ips",
        frames=[
            {"imageIndex": 1, "imageOffset": None},
            {"imageIndex": 1, "imageOffset": "not-an-int"},
            {"imageIndex": 1, "imageOffset": True},
            {"imageIndex": 1, "symbol": "App.recover"},
        ],
        mtime=now - 30,
    )
    findings, _ = bughunt_diag.run_diag_hunter(
        since_hours=24, greenlight_home=gl_home, app_log=tmp_path / "no-app.jsonl", ips_dir=ips_dir,
    )
    _assert_finding_contract(findings)
    assert len(findings) == 1
    assert "Greenlight:0x0" in findings[0]["details"]
    assert "Greenlight:App.recover" in findings[0]["details"]
