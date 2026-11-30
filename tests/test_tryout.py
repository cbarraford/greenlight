"""Tests for graded verification rubric, tryout remote/local runner, scenarios, and orchestrator integration."""
from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import time
import zlib
from pathlib import Path
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _make_png(path: Path, w: int, h: int, rgb: tuple[int, int, int]) -> Path:
    """Create a minimal valid 8-bit RGB PNG using stdlib zlib + struct."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = bytearray()
    row = bytes(rgb) * w
    for _ in range(h):
        raw.append(0)  # filter type 0 (None)
        raw.extend(row)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    path.write_bytes(png)
    return path


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    import diag
    import greenlight
    import lifestage
    import orchestrate
    import tryout
    import verify_grade

    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(lifestage, "STATE", home)
    monkeypatch.setattr(lifestage, "CHECKS", home / "checks")
    return home, verify_grade, tryout, greenlight, lifestage, orchestrate, diag


def test_classify_diff_tiers(isolated_env):
    _, vg, *_ = isolated_env
    py = vg.classify_diff(["scripts/tryout.py", "tests/test_tryout.py"])
    assert py["tier"] == "python" and not py["needs_mac"] and "test-py" in py["required_gates"]
    assert "ux_craft" not in py["required_dimensions"]

    web = vg.classify_diff(["app/dashboard.html", "brand/DESIGN.md"])
    assert web["tier"] == "web" and web["needs_mac"] and web["ux_required"]
    assert {"test-js", "test-webkit"} <= set(web["required_gates"])
    assert "ux_craft" in web["required_dimensions"]

    sw = vg.classify_diff(["app/Sources/App.swift"])
    assert sw["tier"] == "swift" and sw["needs_mac"] and sw["ux_required"]
    assert {"typecheck", "test-swift", "test-ui", "test-webkit"} <= set(sw["required_gates"])

    full = vg.classify_diff(["scripts/dash.py", "app/Sources/App.swift"])
    assert full["tier"] == "full" and full["needs_mac"]
    assert {"lint", "test-py", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui"} <= set(full["required_gates"])

    docs = vg.classify_diff(["README.md"])
    assert docs["tier"] == "docs" and not docs["needs_mac"]


def test_evaluate_grade_and_anti_rubberstamp(isolated_env):
    _, vg, *_ = isolated_env
    # Strong pass
    ok = vg.evaluate_grade(
        scores=["goal_fit=4.5:clean", "surface_realism=4.0:edges tested", "ergonomics=4.5", "proof_completeness=4.2"],
        gates=[{"name": "lint", "ok": True, "secs": 1.2}, {"name": "test-py", "ok": True, "secs": 5.0}],
        tier="python",
        requested_verdict="auto",
    )
    assert ok["verdict"] == "pass" and ok["average"] == 4.3 and ok["min_score"] == 4.0

    # Rubber-stamp attempt: agent requests `pass` with a sub-floor dimension -> downgraded to `fail`
    bad_floor = vg.evaluate_grade(
        scores={"goal_fit": 4.5, "surface_realism": 2.5, "ergonomics": 4.5, "proof_completeness": 4.5},
        gates=[{"name": "lint", "ok": True}],
        tier="python",
        requested_verdict="pass",
    )
    assert bad_floor["verdict"] == "fail" and bad_floor["below_floor"] == [{"dim": "surface_realism", "score": 2.5}]

    # Failed hard gate overrides high rubric scores
    bad_gate = vg.evaluate_grade(
        scores={"goal_fit": 5, "surface_realism": 5, "ergonomics": 5, "proof_completeness": 5},
        gates=[{"name": "lint", "ok": True}, {"name": "typecheck", "ok": False, "detail": "swiftc error"}],
        tier="swift",
        requested_verdict="pass",
    )
    assert bad_gate["verdict"] == "fail" and bad_gate["failed_gates"] == ["typecheck"]

    # Borderline average (all >= floor 3.0, avg < 4.0) -> escalates as uncertain
    border = vg.evaluate_grade(
        scores={"goal_fit": 3.5, "surface_realism": 3.5, "ergonomics": 3.5, "proof_completeness": 3.5},
        gates=[{"name": "lint", "ok": True}],
        tier="python",
        requested_verdict="pass",
    )
    assert border["verdict"] == "uncertain" and "borderline" in border["reason"]

    # Unproven gap on touched surface blocks automerge -> uncertain
    unp = vg.evaluate_grade(
        scores={"goal_fit": 4.5, "surface_realism": 4.5, "ux_craft": 4.5, "ergonomics": 4.5, "proof_completeness": 4.0},
        gates=[{"name": "lint", "ok": True}],
        unproven=["mini unreachable for Swift UI check"],
        tier="swift",
        requested_verdict="pass",
    )
    assert unp["verdict"] == "uncertain" and unp["unproven_count"] == 1

    # Invalid inputs rejected
    with pytest.raises(ValueError, match="unknown rubric dimension"):
        vg.normalize_scores(["bogus=4.0"])
    with pytest.raises(ValueError, match="out of range"):
        vg.normalize_scores(["goal_fit=6.0"])


def test_grade_bundle_with_calibrated_and_local_decide(isolated_env):
    _, vg, *_ = isolated_env

    class FakeDecide:
        def __init__(self, provider, score):
            self.provider = provider
            self.score = score

        def batch(self, state, qs):
            return {k: {"score": self.score, "provider": self.provider} for k in qs}

    bundle = {
        "goal": "Add graded tryout",
        "diff_files": ["scripts/tryout.py"],
        "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}],
        "observations": "Ran CLI end to end",
    }
    rep = vg.grade_bundle(bundle, decide_mod=FakeDecide("jev", 0.85))
    assert rep["verdict"] == "pass" and rep["average"] == 4.4 and rep["provider"] == "jev" and not rep["uncalibrated"]

    # Local fallback never passes as calibrated
    rep_loc = vg.grade_bundle(bundle, decide_mod=FakeDecide("local", 0.5))
    assert rep_loc["verdict"] == "uncertain" and rep_loc["uncalibrated"]


def test_png_diff_pct_and_dossier_html(isolated_env, tmp_path):
    _, vg, *_ = isolated_env
    a = _make_png(tmp_path / "base.png", 4, 4, (10, 20, 30))
    b = _make_png(tmp_path / "same.png", 4, 4, (10, 20, 30))
    c = _make_png(tmp_path / "diff.png", 4, 4, (200, 20, 30))
    d = _make_png(tmp_path / "big.png", 6, 4, (10, 20, 30))

    assert vg.png_diff_pct(a, b) == 0.0
    assert vg.png_diff_pct(a, c) == 100.0
    assert vg.png_diff_pct(a, d) is None
    assert vg.png_diff_pct(tmp_path / "missing.png", a) is None

    out = tmp_path / "dossier.html"
    rec = {
        "sha": "abc123456789",
        "verdict": "pass",
        "round": 0,
        "ts": int(time.time()),
        "summary": "All flows green",
        "tier": "swift",
        "runner": "mini",
        "grade": {"average": 4.5, "provider": "jev", "thresholds": {"floor": 3.0, "pass_avg": 4.0}},
        "scores": {"goal_fit": {"score": 4.5, "note": "crisp"}, "ux_craft": {"score": 4.5, "note": "on-token"}},
        "gates": [{"name": "typecheck", "ok": True, "secs": 4.1, "detail": "ok"}],
        "scenarios": [{"name": "Toggle theme", "ok": True, "note": "instant switch"}],
        "telemetry": {"page_errors": 0, "duration_secs": 12.4},
        "comparisons": [{"label": "dashboard-dark", "base": str(a), "head": str(c), "diff_pct": 100.0}],
        "screenshots": [str(a), "https://evil.example/x.png", "data:image/png;base64,AAA"],
        "defects": [],
        "unproven": [],
    }
    p = vg.render_dossier_html("acme/app", 42, rec, out)
    html_txt = Path(p).read_text()
    assert "PASS · 4.50/5" in html_txt and "Rubric Scorecard" in html_txt and "Hard Gates" in html_txt
    assert "Before vs. After Screenshots" in html_txt and "diff 100.00%" in html_txt
    assert "evil.example" not in html_txt and "data:image" not in html_txt


def test_greenlight_verify_graded_cli_and_diag(isolated_env, tmp_path):
    home, _, _, gl, _, _, diag = isolated_env
    grade_file = tmp_path / "grade.json"
    grade_file.write_text(json.dumps({
        "tier": "python",
        "runner": "local",
        "provider": "jev",
        "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}],
        "scores": {"goal_fit": 4.5, "surface_realism": 4.2, "ergonomics": 4.4, "proof_completeness": 4.3},
        "summary": "graded pass",
    }))
    gl.verify_cli(["acme/graded", "9", "auto", "--sha", "abcdef1", "--grade-file", str(grade_file)])
    st = gl.verify_status("acme/graded", 9, "abcdef1")
    assert st["verdict"] == "pass" and st["phase"] == "pass"
    assert st["grade"]["average"] == 4.35 and st["tier"] == "python" and st["runner"] == "local"
    assert Path(st["evidence"]).is_file()

    # Verify privacy-safe diag event was emitted with numeric scores and no free text
    ev_file = diag.path()
    events = [json.loads(line) for line in ev_file.read_text().splitlines() if line.strip()]
    vev = [e for e in events if e.get("kind") == "verify"]
    assert vev and vev[-1]["verdict"] == "pass" and vev[-1]["score"] == 4.35 and vev[-1]["tier"] == "python"
    assert "graded pass" not in ev_file.read_text()

    # Sub-floor grade recorded as `fail` -> _check_verify includes grade tag
    gl.verify_cli(["acme/graded", "9", "pass", "--sha", "abcdef2", "--score", "goal_fit=2.0:missed edge"])
    st2 = gl.verify_status("acme/graded", 9, "abcdef2")
    assert st2["verdict"] == "fail" and st2["phase"] == "fix"
    owner, action, _ = gl._check_verify("acme/graded", {"iid": 9, "sha": "abcdef2"})
    assert owner == "agent" and "[grade 2.00/5]" in action


def test_lifestage_scenarios_and_orchestrate_cross_model(isolated_env, tmp_path):
    _, _, _, gl, ls, orch, _ = isolated_env
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    saved = ls.scenarios_save(wt, ["Create workspace", "Cancel dialog keeps state clean"], goal="Modal polish")
    assert len(saved["items"]) == 2
    row = {"name": "w1", "path": str(wt), "goal": "Modal polish", "next": {"step": "freeform", "owner": "agent", "action": "work"}}
    assert ls.checks(row)["scenarios"] == ["Create workspace", "Cancel dialog keeps state clean"]

    # Cross-model verifier picks Codex when Claude built the change
    gl.CONFIG = {**gl.CONFIG, "agents": ["claude", "codex"]}
    card = {"dispatches": [{"step": "mr_open", "agent": "claude"}]}
    r_verify = {"next": {"step": "verified", "owner": "agent", "action": "Verify"}, "mr": {"iid": 5, "verify": None}}
    assert orch._cross_model_verifier(r_verify, card, ["claude", "codex"]) == "codex"
    # During fix phase, returns None so builder fixes its own defects
    r_fix = {"next": {"step": "verified", "owner": "agent", "action": "Fix"}, "mr": {"iid": 5, "verify": {"phase": "fix"}}}
    assert orch._cross_model_verifier(r_fix, card, ["claude", "codex"]) is None

    # Builder fix brief includes grade, failed hard gates, and below-floor rubric dims
    r_brief = {
        "name": "w1", "project": "acme/repo", "goal": "Polish",
        "next": {"step": "verified", "owner": "agent", "action": "Fix verification defects"},
        "mr": {
            "iid": 5, "web_url": "https://x/5", "title": "Polish", "state": "opened", "role": "author",
            "verify": {
                "phase": "fix",
                "grade": {"average": 2.8, "reason": "below floor", "failed_gates": ["typecheck"], "below_floor": [{"dim": "ux_craft", "score": 2.0}]},
                "scores": {"ux_craft": {"score": 2.0, "note": "contrast broken in dark mode"}},
                "defects": ["dark contrast"], "unproven": [], "evidence": "/tmp/e.html",
            },
        },
    }
    import ws_state
    with mock.patch("dash.moves", return_value=[]):
        text = orch.brief(r_brief, ws_state.load("w1"))
    assert "Verification grade: 2.80/5" in text and "Failed hard gate: typecheck" in text
    assert "ux_craft=2.0/5 (contrast broken in dark mode)" in text


def test_tryout_slot_locking_gc_and_exec_local(isolated_env, tmp_path):
    _, _, tryout, _, _, _, _ = isolated_env
    locks = tmp_path / "tryout-root" / "locks"
    # Dead PID lock gets reclaimed automatically
    stale = locks / "slot-1.lock"
    stale.mkdir(parents=True)
    (stale / "meta.json").write_text(json.dumps({"pid": 999999, "ts": 1, "label": "dead"}))
    with tryout.acquire_slot(locks, max_slots=1, wait_secs=2, label="live") as held:
        assert held == stale
        st = tryout.local_status(tmp_path / "tryout-root")
        assert st["busy"] and st["active_slots"][0]["label"] == "live"
    assert not stale.exists()

    # GC prunes old mirrors/runs and keeps fresh ones
    old_m = tmp_path / "tryout-root" / "mirrors" / "old-ws"
    new_m = tmp_path / "tryout-root" / "mirrors" / "new-ws"
    old_m.mkdir(parents=True)
    new_m.mkdir(parents=True)
    old_ts = time.time() - 48 * 3600
    os.utime(old_m, (old_ts, old_ts))
    gc_res = tryout.local_gc(tmp_path / "tryout-root", max_age_hours=24)
    assert "mirrors/old-ws" in gc_res["removed"] and new_m.exists()

    # exec_local runs mocked gate and marks macOS-only gate unproven on Linux
    out_dir = tmp_path / "run-out"
    fake_res = {"name": "lint", "ok": True, "rc": 0, "secs": 0.4, "detail": "ok"}
    with mock.patch.object(tryout, "_run_gate_cmd", return_value=fake_res), \
         mock.patch.object(tryout.sys, "platform", "linux"):
        b = tryout.exec_local(
            cwd=tmp_path, out_dir=out_dir, gates=["lint", "typecheck"], tier="swift",
            slot_dir=locks, max_slots=1, min_free_gb=0.01,
        )
    assert b["ok"] and len(b["gates"]) == 1 and b["gates"][0]["name"] == "lint"
    assert any("typecheck" in u for u in b["unproven"])
    assert (out_dir / "bundle.json").is_file()


def test_tryout_host_validation_and_pull_tar_traversal(isolated_env, tmp_path):
    _, _, tryout, _, _, _, _ = isolated_env
    assert tryout.validate_host("") == "local"
    assert tryout.validate_host("mini") == "mini"
    with pytest.raises(ValueError):
        tryout.validate_host("-oProxyCommand=evil")
    with pytest.raises(ValueError):
        tryout.validate_host("mini; rm -rf /")

    # Path traversal entries inside tar-over-SSH are dropped safely
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        good = tarfile.TarInfo("screenshots/ok.png")
        good.size = 4
        tf.addfile(good, io.BytesIO(b"DATA"))
        bad = tarfile.TarInfo("../escaped.txt")
        bad.size = 4
        tf.addfile(bad, io.BytesIO(b"EVIL"))
    dest = tmp_path / "pulled"
    fake_proc = subprocess.CompletedProcess(["ssh"], 0, buf.getvalue(), b"")
    with mock.patch.object(tryout, "_ssh_run", return_value=fake_proc):
        assert tryout._pull_dir_tar("mini", "/remote/out", dest)
    assert (dest / "screenshots" / "ok.png").read_bytes() == b"DATA"
    assert not (tmp_path / "escaped.txt").exists()


def test_tryout_run_split_local_and_remote_merge(isolated_env, tmp_path):
    _, _, tryout, gl, _, _, _ = isolated_env
    wt = tmp_path / "repo"
    wt.mkdir()
    fake_plan = {
        "tier": "full", "tiers": ["python", "swift"], "needs_mac": True, "ux_required": True,
        "required_gates": ["lint", "test-py", "typecheck", "test-swift"],
        "required_dimensions": ["goal_fit", "surface_realism", "ux_craft", "ergonomics", "proof_completeness"],
        "cwd": str(wt), "sha": "abc1234567", "base": "origin/main", "host": "mini",
        "files": ["scripts/tryout.py", "app/Sources/App.swift"], "scenarios": ["Smoke check"],
    }
    loc_b = {"ok": True, "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}],
             "defects": [], "unproven": [], "screenshots": [], "telemetry": {"runner_os": "Linux"}}
    rem_b = {"ok": True, "gates": [{"name": "typecheck", "ok": True}, {"name": "test-swift", "ok": True}],
             "defects": [], "unproven": [], "screenshots": [], "telemetry": {"runner_os": "Darwin"}}
    with mock.patch.object(tryout, "make_plan", return_value=fake_plan), \
         mock.patch.object(tryout, "exec_local", return_value=loc_b) as m_loc, \
         mock.patch.object(tryout, "_run_remote_tryout", return_value=rem_b) as m_rem:
        res = tryout.run_tryout(cwd=wt, host="mini", do_grade=False, out_dir=str(tmp_path / "out"))
    assert res["ok"] and res["runner"] == "local+mini"
    assert len(res["gates"]) == 4 and m_loc.called and m_rem.called
    assert res["scenarios"][0]["name"] == "Smoke check"
