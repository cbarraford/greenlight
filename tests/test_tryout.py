"""Tests for graded verification rubric, tryout remote/local runner, scenarios, and orchestrator integration."""
from __future__ import annotations

import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import threading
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

    # A requested pass with a sub-floor score is recorded as `fail` -> _check_verify includes grade tag
    gl.verify_cli(["acme/graded", "9", "pass", "--sha", "abcdef2", "--grade-file", str(grade_file), "--score", "goal_fit=2.0:missed edge"])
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


def _make_png_filtered(path: Path, w: int, h: int, color_type: int, filter_type: int) -> Path:
    """Create an 8-bit RGB(2) or RGBA(6) PNG using a specific PNG scanline filter type (0..4)."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    bpp = 3 if color_type == 2 else 4
    raw = bytearray()
    for y in range(h):
        raw.append(filter_type)
        for x in range(w * bpp):
            raw.append((x + y * 3) & 0xFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    path.write_bytes(png)
    return path


def test_a_plan_for_every_source_tree_names_only_gates_tryout_runs(isolated_env, tmp_path):
    """A gate tryout doesn't know fails the whole run with "unknown gate" before anything starts."""
    _, _, tryout, *_ = isolated_env
    repo = tmp_path / "trees"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    for f in ("app/Sources/Tokens.swift", "app/dashboard.html", "scripts/x.py", "ios/Greenlight/API.swift", "ios/GreenlightUITests/Pair.swift"):
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("x\n")
    plan = tryout.make_plan(repo, base="HEAD")
    assert plan["tier"] == "full" and "test-ios" in plan["required_gates"]
    assert set(plan["required_gates"]) <= set(tryout.GATE_CMDS)
    assert "test-ios" in tryout.MAC_ONLY_GATES and "test-ios" in tryout.IOS_REMOTE_GATES  # sent to the Mac, off its desktop
    assert tryout._build_parser().parse_args(["run", "--tier", "ios"]).tier == "ios"


@pytest.mark.parametrize("files,shots", [(["ios/Greenlight/API.swift"], False), (["ios/Greenlight/API.swift", "app/dashboard.html"], True),
                                         (["app/dashboard.html"], True), (["scripts/x.py"], False)])
def test_prebake_never_shoots_the_mac_app_for_an_iphone_change(isolated_env, tmp_path, monkeypatch, files, shots):
    _, _, tryout, _, _, orchestrate, _ = isolated_env
    repo = tmp_path / "phone"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "Makefile").write_text("".join(f"{g}:\n\ttrue\n" for g in ("lint", "test-py", "test-js", "test-webkit", "test-ios")))
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    for f in files:
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("x\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "change"], check=True)
    seen = {}
    _host_is(monkeypatch, "laptop.local")  # not this machine's ssh config or DNS
    monkeypatch.setattr(tryout, "configured_hosts", lambda _cfg: ["mini"])
    monkeypatch.setattr(tryout, "run_tryout", lambda **kw: seen.update(kw) or {"ok": True})  # the Mac run itself
    row = {"path": str(repo), "mr": {"target_branch": "main"}}
    if any(f.startswith("ios/") for f in files):
        assert orchestrate.prebake_tryout(row) is None and not seen  # the tick's budget would cut the suite off mid-simulator
        tryout.gate_cache_store(*tryout._tree_and_base(repo, "origin/main"), {"name": "test-ios", "ok": True})
    assert orchestrate.prebake_tryout(row)
    assert seen["want_screenshots"] is shots


def test_a_long_iphone_suite_leaves_the_cpu_slot_free(isolated_env, tmp_path, monkeypatch):
    """The pre-push typecheck waits 600 s for that slot, then refuses the push."""
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))  # the desktop's slot is under it
    locks = tmp_path / "locks"
    pools = {}

    def batch(_cwd, gates, **_kw):
        pools.update({g: [p for p, _ in tryout._scan_lock_dirs(locks)] for g in gates})
        if gates == ["test-ios"]:
            with tryout.acquire_slot(locks / "cpu", wait_secs=1, label="typecheck"):
                pass
            busy = {p: tryout._probe_host_slot("local", str(tmp_path), pool=p)["busy"] for p in ("cpu", "ios", "gui")}
            assert busy == {"cpu": False, "ios": True, "gui": False}
            assert [s["pool"] for s in tryout.local_status(tmp_path)["pools"]["ios"]] == ["ios"]
        return [{"name": g, "ok": True} for g in gates], [], [], [], False

    with mock.patch.object(tryout, "_run_gate_batch", batch):
        b = tryout.exec_local(tmp_path, tmp_path / "out", ["typecheck", "test-ios"], "ios", locks, min_free_gb=0, split_pools=True)
    assert b["ok"] and pools == {"typecheck": ["cpu"], "test-ios": ["ios"]}
    with mock.patch.object(tryout, "select_remote_host", side_effect=lambda _h, _c, pool, **_k: pool):
        def pick(gates):
            return tryout._pick_run_host("", {"host": "a"}, {"hosts": ["a", "b"]}, None, gates, False, False)
        assert [pick(["test-ios"]), pick(["typecheck", "test-ios"]), pick(["test-ios", "test-ui"])] == ["ios", "ios", "gui"]


@pytest.mark.parametrize("held,pool,busy", [("ios", "ios", True), ("ios", "", True), ("ios", "cpu", False), ("cpu", "ios", False)])
def test_a_remote_macs_iphone_slot_is_seen(isolated_env, tmp_path, monkeypatch, held, pool, busy):
    """Runs the Python these send over ssh, on this machine."""
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    here = mock.patch.object(tryout, "_remote_inline_py",
                             lambda _h, body, timeout: json.loads(subprocess.check_output([sys.executable, "-c", body], timeout=timeout)))
    with here, tryout.acquire_slot(tmp_path / "locks" / held, wait_secs=1, label="suite"):
        assert tryout._probe_host_slot("mini", str(tmp_path), pool)["busy"] is busy
        status = tryout.remote_status("mini", str(tmp_path))
        assert {p: len(s) for p, s in status["pools"].items()} == {"cpu": int(held == "cpu"), "ios": int(held == "ios"), "gui": 0}
        assert tryout.remote_doctor("mini", remote_root=str(tmp_path))["busy"] is True


def test_a_bigger_mac_can_take_more_jobs_at_once(isolated_env, tmp_path, monkeypatch):
    """`host_slots` raises one Mac's limit: the picker sees its free slot, the run gets the same limit, and the desktop stays one job."""
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = {"max_slots": 1, "host_slots": {"spare": 2, "typo": "2"}, "remote_root": str(tmp_path)}
    assert [tryout.host_max_slots(cfg, h) for h in ("mini", "spare", "typo")] == [1, 2, 1]
    assert tryout.host_max_slots({**cfg, "host_slots": None, "max_slots": 3}, "spare") == 3
    here = mock.patch.object(tryout, "_remote_inline_py",
                             lambda _h, body, timeout: json.loads(subprocess.check_output([sys.executable, "-c", body], timeout=timeout)))
    # both names read this machine's locks, so each has one iPhone suite and one desktop job running
    with here, tryout.acquire_slot(tmp_path / "locks" / "ios", wait_secs=1), \
            tryout.acquire_slot(Path(tryout.REMOTE_GUI_DIR).expanduser(), wait_secs=1):
        assert tryout.select_remote_host(["mini", "spare"], cfg, pool="ios") == "spare"
        assert tryout._select_windowless_split_host("mini", ["mini", "spare"], cfg, ["test-ios"]) == "spare"
        assert tryout._select_windowless_split_host("spare", ["mini", "spare"], cfg, ["test-ios"]) is None
        assert tryout.select_remote_host(["mini", "spare"], cfg, pool="gui") == "mini", "a second desktop job isn't free on either"
    sent: list[str] = []

    def ssh(_host, cmd, *_a, **_kw):
        sent.append(cmd)
        return subprocess.CompletedProcess([], 1, b"", b"")

    with mock.patch.object(tryout, "sync_to_remote", return_value={"ok": True, "remote_path": "/r"}), \
            mock.patch.object(tryout, "_ssh_run", side_effect=ssh), mock.patch.object(tryout, "_pull_dir_tar", return_value=False):
        for host in ("mini", "spare"):
            tryout._run_remote_tryout(host, tmp_path, tmp_path / "out", ["typecheck"], "swift", str(tmp_path), cfg, False, False)
    runs = [c for c in sent if "_exec-local" in c]
    assert ["--max-slots 1" in runs[0], "--max-slots 2" in runs[1], len(runs)] == [True, True, 2]


def test_ios_pool_prefers_host_with_most_memory_and_keeps_config_order_for_cpu(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    cfg = {"max_slots": 1, "remote_root": str(tmp_path)}
    probes = {
        "mac8": {"host": "mac8", "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": 8.0},
        "mac16": {"host": "mac16", "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": 16.0},
        "unknown": {"host": "unknown", "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": None},
        "mac16b": {"host": "mac16b", "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": 16.0},
        "mac32busy": {"host": "mac32busy", "reachable": True, "eligible": True, "busy": True, "any_busy": True, "ram_gb": 32.0},
    }
    with mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *_a: probes[h]):
        assert tryout.select_remote_host(["mac8", "mac16"], cfg, pool="ios") == "mac16"
        assert tryout.select_remote_host(["mac8", "mac16"], cfg, pool="cpu") == "mac8"
        assert tryout.select_remote_host(["mac8", "mac16"], cfg, pool="gui") == "mac8"
        assert tryout.select_remote_host(["unknown", "mac8"], cfg, pool="ios") == "mac8"
        assert tryout.select_remote_host(["unknown", "mac8"], cfg, pool="cpu") == "unknown"
        assert tryout.select_remote_host(["mac16", "mac16b"], cfg, pool="ios") == "mac16"
        assert tryout.select_remote_host(["mac32busy", "mac8"], cfg, pool="ios") == "mac8"
        assert tryout.select_remote_host(["mac8", "mac16"], cfg, pool="ios", avoid={"mac16"}) == "mac8"
        assert tryout.select_remote_host(["mac32busy", "mac16"], cfg, pool="ios", avoid={"mac16"}) == "mac16"
        assert tryout._pick_run_host("", {"host": "mac8"}, {**cfg, "hosts": ["mac8", "mac16"]}, None, ["test-ios"], False, False, avoid_host="mac16") == "mac8"
        assert tryout._select_windowless_split_host("mac32busy", ["mac32busy", "mac8", "mac16"], cfg, ["test-ios"]) == "mac16"
    with mock.patch.object(tryout, "_remote_inline_py", return_value={"ok": True, "busy": False, "any_busy": False, "ram_gb": 16.0}):
        assert tryout._probe_host_slot("mac16", str(tmp_path), "ios")["ram_gb"] == 16.0
    with mock.patch.object(tryout.sys, "platform", "darwin"), \
            mock.patch.object(tryout.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, str(16 * (1 << 30)) + "\n", "")):
        assert tryout.tryout_worker.local_ram_gb() == 16.0
    ios_json = json.dumps({"ok": False, "tests": {"failures": [{"test": "BoardTests/testFilter", "message": "boom"}]}})
    res = tryout._gate_result("test-ios", 1, 10, f"{ios_json}\nFAILED: iPhone tests, 10s", "iPhone tests failed: boom", False, 60)
    assert res["test_failed"] is True and res["failed_tests"] == ["BoardTests/testFilter"] and "BoardTests/testFilter" in res["detail"]
    failures = [{"test": t, "message": "BoardTests.swift:42: Expectation failed: (a) == b"} for t in ("BoardTests/testA", "ChiefTests/testB")]
    out = "build {ok}\n" + json.dumps({"ok": False, "tests": {"failures": failures}}, indent=1)  # its message alone reads as a test failure
    res = tryout._gate_result("test-ios", 1, 10, out, "", False, 60)
    assert res["failed_tests"] == ["BoardTests/testA", "ChiefTests/testB"] and res["detail"].startswith("BoardTests/testA, ChiefTests/testB: ")


@pytest.mark.parametrize(("hosts", "ios_on"), [(["gui", "studio", "mini"], "mini"), (["gui", "studio"], "gui")])
def test_a_mixed_run_keeps_the_iphone_retry_off_the_mac_that_failed(isolated_env, tmp_path, hosts, ios_on):
    _, _, tryout, *_ = isolated_env
    cfg, ram, ran = {"hosts": hosts, "remote_root": str(tmp_path)}, {"gui": 8.0, "studio": 64.0, "mini": 16.0}, {}

    def run(host, _hosts, _root, _out, gates, *_a, **_k):
        ran.update(dict.fromkeys(gates, host))
        return {"ok": True, "gates": [], "runner": host}

    def probe(h, *_a):
        return {"host": h, "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": ram[h]}

    with mock.patch.object(tryout, "_run_remote_with_failover", side_effect=run), mock.patch.object(tryout, "_probe_host_slot", side_effect=probe):
        for avoid, want in (("studio", ios_on), ("", "studio")):
            tryout._execute_pending_gates("gui", tmp_path, tmp_path, ["test-ui", "test-ios"], "full", "remote", cfg, None, False, True, True, avoid_host=avoid)
            assert ran == {"test-ui": "gui", "test-ios": want}


def test_a_macs_heavy_slots_and_longer_queue_reach_its_run(isolated_env, tmp_path, monkeypatch):
    """`heavy_slots` goes only to the Mac it names, and the wait covers an iPhone suite the checkout gave more time."""
    _, _, tryout, *_ = isolated_env
    cfg = {"max_slots": 1, "host_slots": {"spare": 3}, "heavy_slots": {"spare": 2}, "remote_root": str(tmp_path), "gate_secs": {"test-ios": 11100}}
    sent: list[tuple[str, int]] = []

    def ssh(_host, cmd, *_a, **kw):
        if "_exec-local" in cmd:
            sent.append((cmd, kw["timeout"]))
        return subprocess.CompletedProcess([], 1, b"", b"")

    with mock.patch.object(tryout, "sync_to_remote", return_value={"ok": True, "remote_path": "/r"}), \
            mock.patch.object(tryout, "_ssh_run", side_effect=ssh), mock.patch.object(tryout, "_pull_dir_tar", return_value=False):
        for host in ("mini", "spare"):
            tryout._run_remote_tryout(host, tmp_path, tmp_path / "out", ["typecheck"], "swift", str(tmp_path), cfg, False, False)
    assert ["GREENLIGHT_TRYOUT_HEAVY_SLOTS=2" in cmd for cmd, _ in sent] == [False, True]
    assert "GREENLIGHT_TRYOUT_HEAVY_SLOTS" not in sent[0][0]
    assert ["--max-slots 1" in sent[0][0], "--max-slots 3" in sent[1][0]] == [True, True], "a Mac can have both limits"
    assert [secs for _, secs in sent] == [1200 + 11100 + 300] * 2
    monkeypatch.setenv("GREENLIGHT_TRYOUT_HEAVY_SLOTS", "2")
    with mock.patch.object(tryout, "exec_local", return_value={"ok": True}) as execute:
        tryout.main(["_exec-local", "--cwd", str(tmp_path), "--slot-dir", str(tmp_path), "--out", str(tmp_path)])
    assert execute.call_args.kwargs["heavy_slots"] == 2


def test_a_second_iphone_suite_waits_out_the_first_and_keeps_what_passed(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    locks = tmp_path / "locks"

    def batch(_cwd, gates, **_kw):
        return [{"name": g, "ok": True} for g in gates], [], [], [], False

    def run(out, **kw):
        return tryout.exec_local(tmp_path, tmp_path / out, ["typecheck", "test-ios"], "ios", locks, min_free_gb=0, split_pools=True, **kw)

    with mock.patch.object(tryout, "_run_gate_batch", batch):
        with tryout.acquire_slot(locks / "ios", wait_secs=1, label="other PR"):
            b = run("busy", slot_wait_secs=1)
        assert not b["ok"] and [g["name"] for g in b["gates"]] == ["typecheck"] and b["telemetry"]["skipped_fail_fast"] == ["test-ios"]
        assert json.loads((tmp_path / "busy" / "bundle.json").read_text())["gates"] == b["gates"]
        with mock.patch.object(tryout, "acquire_slot", wraps=tryout.acquire_slot) as acquire:
            assert run("free")["ok"]
    waits = [c.kwargs["wait_secs"] for c in acquire.call_args_list]
    assert waits == [600, 12600] and waits[1] > tryout.GATE_SECS["test-ios"]


def test_verify_grade_edges_png_filters_and_cli(isolated_env, tmp_path, capsys):
    _, vg, *_ = isolated_env
    # Threshold clamping and invalid config fallback
    assert vg.thresholds({"verify": {"pass_avg": "bad", "floor": "bad"}}) == {"pass_avg": 4.0, "floor": 3.0}
    assert vg.thresholds({"verify": {"pass_avg": 9.0, "floor": 7.0}}) == {"pass_avg": 5.0, "floor": 5.0}

    # macOS & fallback categories + diff_files_git on a real temp repo
    mac = vg.classify_diff(["Package.swift", "App.entitlements", "Makefile.custom"])
    assert mac["tier"] == "macos" and mac["needs_mac"] and "macos-test" in mac["required_gates"]
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "foo.py").write_text("x = 1\n")
    assert "scripts/foo.py" in vg.diff_files_git(repo, base="HEAD")

    # Normalization & verdict edges
    with pytest.raises(ValueError, match="bad --score"):
        vg.parse_score_arg("not-a-score")
    with pytest.raises(ValueError, match="scores must be a dict"):
        vg.normalize_scores(123)
    with pytest.raises(ValueError, match="missing 'score'"):
        vg.normalize_scores({"goal_fit": {"note": "no number"}})
    with pytest.raises(ValueError, match="out of range"):
        vg.normalize_scores({"goal_fit": 0.5})
    with pytest.raises(ValueError, match="unknown rubric dimension"):
        vg.normalize_scores({"nope": 4.0})
    with pytest.raises(ValueError, match="bad requested verdict"):
        vg.evaluate_grade(requested_verdict="bogus")

    # Missing required ux_craft on swift tier, explicit fail/uncertain; gates alone (no scores) are no longer a pass
    miss = vg.evaluate_grade(
        scores={"goal_fit": 4.5, "surface_realism": 4.5, "ergonomics": 4.5, "proof_completeness": 4.5},
        tier="swift",
        requested_verdict="auto",
    )
    assert miss["verdict"] == "uncertain" and "ux_craft" in miss["missing_dims"]
    assert vg.evaluate_grade(requested_verdict="fail")["verdict"] == "fail"
    assert vg.evaluate_grade(requested_verdict="uncertain")["verdict"] == "uncertain"
    gates_only = vg.evaluate_grade(gates=[{"name": "lint", "ok": True}], tier="docs", requested_verdict="auto")
    assert gates_only["verdict"] == "uncertain" and "incomplete rubric" in gates_only["reason"]

    # grade_bundle exception fallback
    class BoomDecide:
        def batch(self, *a):
            raise RuntimeError("boom")

    gb = vg.grade_bundle({"goal": "x", "diff_files": ["scripts/a.py"], "gates": [{"name": "lint", "ok": True}]}, decide_mod=BoomDecide())
    assert gb["verdict"] == "uncertain" and gb["uncalibrated"]

    # PNG filter types 1..4 + RGBA + corrupt PNG handling
    for ftype in (1, 2, 3, 4):
        p1 = _make_png_filtered(tmp_path / f"f{ftype}a.png", 4, 3, 6, ftype)
        p2 = _make_png_filtered(tmp_path / f"f{ftype}b.png", 4, 3, 6, ftype)
        assert vg.png_diff_pct(p1, p2) == 0.0
    bad_png = tmp_path / "bad.png"
    bad_png.write_bytes(b"not a png")
    assert vg.png_diff_pct(bad_png, bad_png) is None
    bad_idat = tmp_path / "bad_idat.png"
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    c_ihdr = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF)
    c_idat = struct.pack(">I", 4) + b"IDAT" + b"junk" + struct.pack(">I", 0)
    bad_idat.write_bytes(b"\x89PNG\r\n\x1a\n" + c_ihdr + c_idat)
    assert vg.png_diff_pct(bad_idat, bad_idat) is None

    # Dossier string scenarios + verify_grade CLI subcommands
    out_h = vg.render_dossier_html("a/b", 1, {"verdict": "pass", "scenarios": ["plain text scenario"]}, tmp_path / "plain.html")
    assert "plain text scenario" in Path(out_h).read_text()

    assert vg.main(["classify", "--files", "scripts/tryout.py"]) == 0
    bpath = tmp_path / "bundle.json"
    bpath.write_text(json.dumps({
        "tier": "python",
        "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}],  # the python tier's required gates
        "scores": {"goal_fit": 4.5, "surface_realism": 4.5, "ergonomics": 4.5, "proof_completeness": 4.5},
    }))
    gout = tmp_path / "grade_out.json"
    assert vg.main(["grade", str(bpath), "--out", str(gout)]) == 0
    assert json.loads(gout.read_text())["verdict"] == "pass"
    p_a = _make_png(tmp_path / "cli_a.png", 2, 2, (1, 2, 3))
    assert vg.main(["diff-png", str(p_a), str(p_a)]) == 0
    assert capsys.readouterr().out


def test_tryout_local_helpers_sync_remote_and_cli(isolated_env, tmp_path, monkeypatch, capsys):
    home, _, tryout, gl, _, _, _ = isolated_env
    # Config loading from config.json + repo file + env
    (home / "config.json").write_text(json.dumps({"tryout": {"host": "cfg-host", "max_slots": 2}}))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".greenlight-tryout.json").write_text(json.dumps({"min_free_gb": 3.0}))
    cfg = tryout.load_config(repo)
    assert cfg["host"] == "cfg-host" and cfg["max_slots"] == 2 and cfg["min_free_gb"] == 3.0
    monkeypatch.setenv("GREENLIGHT_TRYOUT_HOST", "mini")
    assert tryout.load_config(repo)["host"] == "mini"
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST")

    # SSH helpers & remote shell path quoting
    assert tryout._remote_shell_path("~") == '"$HOME"'
    assert tryout._remote_shell_path("~/.greenlight-tryout") == '"$HOME"/.greenlight-tryout'
    assert tryout._remote_shell_path("/abs/path") == "/abs/path"
    assert tryout._ssh_base("mini")[-1] == "mini"
    with pytest.raises(ValueError):
        tryout._ssh_base("local")

    # _ssh_run error handling (FileNotFoundError, TimeoutExpired)
    with mock.patch("subprocess.run", side_effect=FileNotFoundError()):
        assert tryout._ssh_run("mini", "true").returncode == 127
    with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["ssh"], 1)):
        assert tryout._ssh_run("mini", "true", timeout=1).returncode == 124

    # Slot lock contention timeout & orphaned empty lock dir reclamation
    locks = tmp_path / "locks"
    held = locks / "slot-1.lock"
    held.mkdir(parents=True)
    (held / "meta.json").write_text(json.dumps({"pid": os.getpid(), "ts": int(time.time()), "label": "me"}))
    with mock.patch("time.sleep"), pytest.raises(TimeoutError, match="busy"), tryout.acquire_slot(locks, max_slots=1, wait_secs=0):
        pass
    # A TimeoutError from the body is the body's, not "slots busy", and the slot it held is released
    with pytest.raises(TimeoutError, match="^ssh read timed out$"), tryout.acquire_slot(locks, max_slots=2, wait_secs=0) as body_slot:
        raise TimeoutError("ssh read timed out")
    assert not Path(body_slot).exists()
    (held / "meta.json").unlink()
    old_t = time.time() - 60
    os.utime(held, (old_t, old_t))
    assert tryout._reclaim_if_dead(held) and not held.exists()

    # local_doctor (Linux + mocked Darwin)
    doc_l = tryout.local_doctor(min_free_gb=0.01, root_dir=tmp_path)
    assert doc_l["disk_ok"] and "tools" in doc_l
    with mock.patch.object(tryout.sys, "platform", "darwin"), \
         mock.patch("subprocess.run", side_effect=[
             subprocess.CompletedProcess(["sysctl"], 0, f"{8 * (1 << 30)}\n", ""),
             subprocess.CompletedProcess(["pgrep"], 0, "185\n", ""),
         ]):
        doc_m = tryout.local_doctor(min_free_gb=0.01, root_dir=tmp_path)
        assert doc_m["ram_gb"] == 8.0 and doc_m["window_server"] is True

    # _run_gate_cmd success, fail, timeout, OSError
    ok_g = tryout._run_gate_cmd(repo, "ok", [sys.executable, "-c", "print('hi')"])
    assert ok_g["ok"] and ok_g["rc"] == 0
    bad_g = tryout._run_gate_cmd(repo, "bad", [sys.executable, "-c", "import sys; sys.exit(2)"])
    assert not bad_g["ok"] and bad_g["rc"] == 2
    # a timed-out gate takes its whole tree: a grandchild (the runner's browser) must not outlive it
    pidf = tmp_path / "grandchild.pid"
    hung = f"import subprocess, time; p = subprocess.Popen(['sleep', '60']); open({str(pidf)!r}, 'w').write(str(p.pid)); time.sleep(60)"
    to_g = tryout._run_gate_cmd(repo, "to", [sys.executable, "-c", hung], timeout=6)
    assert to_g["rc"] == 124 and "timed out after 6s" in to_g["detail"]
    assert _gone(int(pidf.read_text())), "the gate's grandchild outlived its timeout"
    assert tryout._run_gate_cmd(repo, "os", ["/nonexistent/gate-binary"])["rc"] == 127

    # the verifier's case: a gate running the real Python runner times out; the runner and its job both go, and the
    # detail names the file that hung (the runner's last line on the gate's SIGTERM)
    slow = tmp_path / "slow-tests"
    slow.mkdir()
    jobpid = tmp_path / "job.pid"
    detpid = tmp_path / "detached.pid"  # the job's child in a session of its own, as Playwright starts its browsers
    (slow / "test_slow.py").write_text(
        f"import os, subprocess, time\nopen({str(jobpid)!r}, 'w').write(str(os.getpid()))\n"
        f"c = subprocess.Popen(['sleep', '60'], start_new_session=True)\nopen({str(detpid)!r}, 'w').write(str(c.pid))\n"
        "time.sleep(60)\n")
    runner = [sys.executable, str(SCRIPTS / "run_py_tests.py"), "--tests-dir", str(slow), "--jobs", "1"]
    with mock.patch.dict(os.environ, {"GREENLIGHT_TEST_LOCK": "held"}):
        nested = tryout._run_gate_cmd(repo, "nested", runner, timeout=8)
    assert nested["rc"] == 124 and jobpid.read_text().strip().isdigit()
    assert _gone(int(jobpid.read_text())), "the runner's test job outlived the gate's timeout"
    assert "stopped while running:" in nested["detail"] and "test_slow.py" in nested["detail"], nested["detail"]
    # the group's SIGTERM kills the job and its detached child is reparented away: only the gate's snapshot finds it
    assert _gone(int(detpid.read_text())), "a detached child outlived the gate's timeout"
    # the same through the cancellable path (several gates at once, fail-fast): SIGTERM first there too
    import threading

    jobpid.unlink()
    detpid.unlink()
    with mock.patch.dict(os.environ, {"GREENLIGHT_TEST_LOCK": "held"}):
        par = tryout._run_gate_cmd(repo, "nested-par", runner, timeout=8, cancel_event=threading.Event())
    assert par["rc"] == 124 and par["timed_out"] and _gone(int(jobpid.read_text()))
    assert _gone(int(detpid.read_text())), "a detached child outlived the cancellable gate's timeout"
    assert "stopped while running:" in par["detail"] and "test_slow.py" in par["detail"], par["detail"]
    # output that isn't valid UTF-8 (a cut-off character) is a failure with its tail, not a crash
    bad = tryout._run_gate_cmd(repo, "bad-utf8", [sys.executable, "-c", "import sys; sys.stderr.buffer.write(b'ok \\xe2\\x9c'); sys.exit(1)"])
    assert bad["rc"] == 1 and bad["detail"].startswith("ok ")

    # _capture_uitest_shots on mocked Linux & mocked Darwin
    with mock.patch.object(tryout.sys, "platform", "linux"):
        assert tryout._capture_uitest_shots(repo, tmp_path / "shots")[2]
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "uitest.py").write_text("# stub\n")
    shot_out = tmp_path / "mac-shots"

    def fake_mac_sub(argv, **kw):
        if "build" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "binary": "/tmp/fake-bin"}), "")
        if "start" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"socket": "/tmp/fake.sock"}), "")
        if "screenshot" in argv:
            out_p = Path(argv[argv.index("--out") + 1])
            _make_png(out_p, 2, 2, (5, 6, 7))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True}), "")
        if "state" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"jsErrors": []}), "")
        if "resize" in argv:  # the window takes the width asked for
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "width": int(argv[argv.index("--width") + 1])}), "")
        if "eval" in argv:  # the page's contrast rules applied (only an Increase Contrast shot reads it)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "result": 3}), "")
        if "toggleChat" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "chatShown": False}), "")
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    def fake_group(argv, timeout=None, **kw):
        r = fake_mac_sub(argv, **kw)
        return r.returncode, r.stdout, r.stderr, False

    with (mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("subprocess.run", side_effect=fake_mac_sub),
          mock.patch("run_py_tests.run_in_group", side_effect=fake_group)):
        shots, tel, unp = tryout._capture_uitest_shots(repo, shot_out)
    assert len(shots) == len(tryout.SHOT_MATRIX) and tel["page_errors"] == 0 and not unp, unp

    # a `build` timeout and a `start` timeout report distinct causes; a failed stop is said
    def hung_build(argv, timeout=None, **kw):
        return -15, "", "", True

    def hung_start(argv, timeout=None, **kw):
        if "build" in argv:
            return 0, json.dumps({"ok": True, "binary": "/tmp/fake-bin"}), "", False
        return -15, "", "", True

    def failing_stop(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "no socket") if "stop" in argv else fake_mac_sub(argv, **kw)

    with mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("run_py_tests.run_in_group", side_effect=hung_build):
        _, _, unp = tryout._capture_uitest_shots(repo, shot_out)
    assert any("uitest build timeout" in u for u in unp), unp
    with mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("run_py_tests.run_in_group", side_effect=hung_start):
        _, _, unp = tryout._capture_uitest_shots(repo, shot_out)
    assert any("uitest start timeout" in u for u in unp), unp
    with (mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("subprocess.run", side_effect=failing_stop),
          mock.patch("run_py_tests.run_in_group", side_effect=fake_group)):
        _, _, unp = tryout._capture_uitest_shots(repo, shot_out)
    assert any("uitest stop failed (1): no socket" in u for u in unp), unp

    # killed mid-capture (a timed-out gate's SIGTERM): it unwinds, and `stop` still runs with further kills held off
    import signal
    stops = []

    def killed_mid_shot(argv, **kw):
        if "screenshot" in argv:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        if "stop" in argv:
            stops.append(signal.getsignal(signal.SIGTERM))
        return fake_mac_sub(argv, **kw)

    before = signal.getsignal(signal.SIGTERM)
    with (mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("subprocess.run", side_effect=killed_mid_shot),
          mock.patch("run_py_tests.run_in_group", side_effect=fake_group), pytest.raises(SystemExit)):
        tryout._capture_uitest_shots(repo, shot_out)
    assert stops == [signal.SIG_IGN] and signal.getsignal(signal.SIGTERM) is before

    # a first kill while `stop` runs is held off: `stop` finishes and the shots come back (no unwind cuts it short)
    def killed_mid_stop(argv, **kw):
        if "stop" in argv:
            os.kill(os.getpid(), signal.SIGTERM)
        return fake_mac_sub(argv, **kw)

    with (mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("subprocess.run", side_effect=killed_mid_stop),
          mock.patch("run_py_tests.run_in_group", side_effect=fake_group)):
        shots, _, unp = tryout._capture_uitest_shots(repo, shot_out)
    assert len(shots) == len(tryout.SHOT_MATRIX) and not unp and signal.getsignal(signal.SIGTERM) is before

    # killed after `start` exited but before its stdout was read: the session it wrote to GREENLIGHT_UITEST_START_OUT
    # is stopped, with kills held off; one whose tempdir is gone (a killed `start` cut it) isn't stopped again
    live_root = tmp_path / "gl-uitest-live"
    live_root.mkdir()
    stops.clear()

    def killed_after_start(sock_dir):
        def run(argv, timeout=None, env=None, **kw):
            if "build" in argv:
                return 0, json.dumps({"ok": True, "binary": "/tmp/fake-bin"}), "", False
            Path(env["GREENLIGHT_UITEST_START_OUT"]).write_text(json.dumps({"socket": str(sock_dir / "ui.sock")}))
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        return run

    def record_stop(argv, **kw):
        if "stop" in argv:
            stops.append((argv[argv.index("--socket") + 1], signal.getsignal(signal.SIGTERM), kw.get("start_new_session")))
        return fake_mac_sub(argv, **kw)

    for sock_dir, want in ((live_root, [(str(live_root / "ui.sock"), signal.SIG_IGN, True)]), (tmp_path / "gone", [])):
        stops.clear()
        with (mock.patch.object(tryout.sys, "platform", "darwin"), mock.patch("subprocess.run", side_effect=record_stop),
              mock.patch("run_py_tests.run_in_group", side_effect=killed_after_start(sock_dir)), pytest.raises(SystemExit)):
            tryout._capture_uitest_shots(repo, shot_out)
        assert stops == want and signal.getsignal(signal.SIGTERM) is before
        assert not (shot_out / "screenshots" / ".uitest-start.json").exists()

    # exec_local low-disk guard & unknown gate
    low = tryout.exec_local(repo, tmp_path / "low", ["lint"], "python", locks, min_free_gb=999999.0)
    assert not low["ok"] and "insufficient disk space" in low["error"]
    unk = tryout.exec_local(repo, tmp_path / "unk", ["nonexistent_gate"], "python", locks, min_free_gb=0.01)
    assert any("unknown gate" in u for u in unk["unproven"])

    # _collect_sync_files non-git walk + _tar_bytes
    (repo / "hello.txt").write_text("world")
    files = tryout._collect_sync_files(repo)
    assert Path("hello.txt") in files
    assert len(tryout._tar_bytes(repo, files)) > 0


    # remote_doctor / remote_status / remote_gc (local + mocked SSH)
    assert tryout.remote_doctor("local", min_free_gb=0.01)["ok"]
    assert tryout.remote_status("local")["root"]
    assert tryout.remote_gc("local")["ok"]
    fake_json = subprocess.CompletedProcess(["ssh"], 0, json.dumps({"ok": True, "free_gb": 22.0}).encode(), b"")
    with mock.patch.object(tryout, "_ssh_run", return_value=fake_json):
        assert tryout.remote_doctor("mini")["ok"]
        assert tryout.remote_status("mini")["ok"]
        assert tryout.remote_gc("mini")["ok"]
    with mock.patch.object(tryout, "_ssh_run", return_value=subprocess.CompletedProcess(["ssh"], 1, b"not-json", b"err")):
        assert not tryout._remote_inline_py("mini", "x")["ok"]

    # _compute_base_comparisons + _run_remote_tryout + run_tryout (--compare-base, --grade, --record)
    base_dir = home / "verify" / "tryout" / "base-shots"
    base_dir.mkdir(parents=True, exist_ok=True)
    _make_png(base_dir / "dashboard-dark-1280x820.png", 2, 2, (1, 1, 1))
    run_out = tmp_path / "run-cmp"
    (run_out / "screenshots").mkdir(parents=True)
    _make_png(run_out / "screenshots" / "dashboard-dark-1280x820.png", 2, 2, (200, 1, 1))
    comps = tryout._compute_base_comparisons(run_out, base_dir)
    assert len(comps) == 1 and comps[0]["diff_pct"] == 100.0

    # _run_remote_tryout sync fail + remote success with tar pull
    with mock.patch.object(tryout, "sync_to_remote", return_value={"ok": False, "error": "down"}):
        rf = tryout._run_remote_tryout("mini", repo, tmp_path / "rf", ["typecheck"], "swift", "~/.gl", cfg, False, False)
    assert not rf["ok"] and rf["unproven"]

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        p_img = _make_png(tmp_path / "shot.png", 2, 2, (1, 2, 3))
        tf.add(p_img, arcname="screenshots/shot.png")
    rem_json = json.dumps({"ok": True, "gates": [{"name": "typecheck", "ok": True}], "screenshots": ["/r/shot.png"], "defects": [], "unproven": []}).encode()
    with mock.patch.object(tryout, "sync_to_remote", return_value={"ok": True, "remote_path": "/r/mirror"}), \
         mock.patch.object(tryout, "_ssh_run", side_effect=[
             subprocess.CompletedProcess(["ssh"], 0, rem_json, b""),
             subprocess.CompletedProcess(["ssh"], 0, b"/r/runs/1\n", b""),
             subprocess.CompletedProcess(["ssh"], 0, tar_buf.getvalue(), b""),
         ]):
        rs = tryout._run_remote_tryout("mini", repo, tmp_path / "rs", ["typecheck"], "swift", "~/.gl", cfg, True, True)
    assert rs["ok"] and len(rs["screenshots"]) == 1

    # run_tryout local + --compare-base + --grade + --record
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "fixture"], check=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    fake_plan = {
        "tier": "python", "tiers": ["python"], "needs_mac": False, "ux_required": False,
        "required_gates": ["lint", "test-py"], "required_dimensions": ["goal_fit", "surface_realism", "ergonomics", "proof_completeness"],
        "cwd": str(repo), "sha": sha, "base": "origin/main", "host": "local",
        "files": ["scripts/tryout.py"], "scenarios": [],
    }
    loc_res = {
        "ok": True, "tier": "python", "runner": "local",
        "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}], "screenshots": [str(run_out / "screenshots" / "dashboard-dark-1280x820.png")],
        "defects": [], "unproven": [], "telemetry": {},
        "scores": {"goal_fit": 4.5, "surface_realism": 4.5, "ergonomics": 4.5, "proof_completeness": 4.5},
    }
    with mock.patch.object(tryout, "make_plan", return_value=fake_plan), \
         mock.patch.object(tryout, "exec_local", return_value=loc_res):
        recorded = tryout.run_tryout(cwd=repo, host="local", compare_base=True, do_grade=True,
                                     record_target="acme/tryout#12", out_dir=str(run_out))
    busy = {"runner": "local", "ok": False, "gates": [], "telemetry": {"gui_busy": True}}
    with mock.patch.object(tryout, "make_plan", return_value=fake_plan), \
         mock.patch.object(tryout, "exec_local", return_value=busy):
        waiting = tryout.run_tryout(cwd=repo, host="local", do_grade=True, use_cache=False,
                                    record_target="acme/tryout#14", out_dir=str(tmp_path / "busy"))
    assert waiting["telemetry"]["gui_busy"] and "grade_report" not in waiting and "recorded" not in waiting
    assert recorded["revision_verified"] and recorded["sha"] == sha
    assert recorded["recorded"]["verdict"] == "pass" and gl.verify_status("acme/tryout", 12, sha)["phase"] == "pass"
    assert gl.verify_status("acme/tryout", 12, "abc1234567")["phase"] == "verify"
    assert recorded["required_gates"] == ["lint", "test-py"]  # the plan's, carried on the bundle
    with mock.patch.object(tryout, "make_plan", return_value=fake_plan), \
         mock.patch.object(tryout, "exec_local", return_value={**loc_res, "gates": [{"name": "lint", "ok": True}]}):
        partial = tryout.run_tryout(cwd=repo, host="local", gates_override=["lint"], use_cache=False,
                                    record_target="acme/tryout#13", out_dir=str(run_out))
    assert partial["required_gates"] == ["lint", "test-py"]  # --gates narrows what runs, never what a pass needs
    assert partial["recorded"]["verdict"] == "uncertain" and partial["recorded"]["grade"]["missing_gates"] == ["test-py"]

    # CLI entrypoints
    assert tryout.main(["doctor", "--host", "local", "--min-free-gb", "0.01"]) == 0
    assert tryout.main(["status", "--host", "local"]) == 0
    assert tryout.main(["gc", "--host", "local"]) == 0
    assert tryout.main(["plan", "--cwd", str(repo), "--base", "HEAD"]) == 0
    with mock.patch.object(tryout, "exec_local", return_value={"ok": True}):
        assert tryout.main(["_exec-local", "--cwd", str(repo), "--out", str(tmp_path / "ex"), "--slot-dir", str(locks), "--gates", "lint"]) == 0
    with mock.patch.object(tryout, "run_tryout", return_value={"ok": True}):
        assert tryout.main(["run", "--cwd", str(repo), "--host", "local", "--gates", "lint"]) == 0
    assert tryout.main(["doctor", "--host=bad;host"]) == 1
    assert capsys.readouterr().out


def _host_is(monkeypatch, name):
    """Pretend this machine is `name`: no SSH alias resolves anywhere, and it has one LAN address."""
    import macos_app

    monkeypatch.setattr(macos_app.socket, "gethostname", lambda: name)
    monkeypatch.setattr(macos_app.socket, "getaddrinfo", lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.5", 0))])
    monkeypatch.setattr(macos_app, "_ssh_hostname", lambda alias: "")


def _gone(pid, wait=5.0):
    """The process has exited (a zombie counts: nothing reaps an orphan's zombie at once in some containers)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not st or st.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def _local_ssh(host, remote_cmd, timeout=300, input_bytes=None, stdin=None):
    """`_ssh_run` against this machine: the real remote shell command, run by bash here."""
    if stdin is not None:
        return subprocess.run(["bash", "-c", remote_cmd], stdin=stdin, capture_output=True, timeout=timeout)
    return subprocess.run(["bash", "-c", remote_cmd], input=input_bytes, capture_output=True, timeout=timeout)


def test_second_sync_of_a_workspace_never_touches_a_running_tree(isolated_env, tmp_path):
    """mini: a second try-out of one workspace swapped the shared mirror out from under the first's make (ENOENT uv_cwd)."""
    import tryout

    repo = tmp_path / "ws"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "a.txt").write_text("one")
    remote_root = str(tmp_path / "remote")
    with mock.patch.object(tryout, "_ssh_run", side_effect=_local_ssh):
        first = tryout.sync_to_remote("mini", repo, remote_root=remote_root, run_id="ws-1")
        assert first["ok"] and first["method"] == "tar", first
        tree = Path(first["remote_path"])
        ino = tree.stat().st_ino  # a make sitting in this tree keeps its cwd only while this inode lives
        (repo / "tests" / "a.txt").write_text("two")
        second = tryout.sync_to_remote("mini", repo, remote_root=remote_root, run_id="ws-2")
        assert second["ok"] and second["remote_path"] != first["remote_path"]
        assert tree.stat().st_ino == ino and (tree / "tests" / "a.txt").read_text() == "one", "the running tree was replaced"
        assert (Path(second["remote_path"]) / "tests" / "a.txt").read_text() == "two"

    # the run's own remote command removes its tree when it ends, and only its tree
    cfg = {"max_slots": 2}
    seen: list[str] = []

    def fake(host, remote_cmd, timeout=300, input_bytes=None, stdin=None):
        if "_exec-local" in remote_cmd:
            seen.append(remote_cmd)
            # a run whose gates fail (exit 1) must run once: `caffeinate … || py` used to start it again
            runner = f"sh -c 'echo ran >> {tmp_path}/runs.txt; exit 1' "
            return subprocess.run(["bash", "-c", remote_cmd.replace("python3 ", runner)], capture_output=True)
        return _local_ssh(host, remote_cmd, timeout, input_bytes)

    with mock.patch.object(tryout, "_ssh_run", side_effect=fake), mock.patch.object(tryout, "_pull_dir_tar", return_value=False):
        tryout._run_remote_tryout("mini", repo, tmp_path / "out", ["typecheck"], "swift", remote_root, cfg, False, False)
    assert seen and "--max-slots 2" in seen[0]
    assert (tmp_path / "runs.txt").read_text() == "ran\n", "the remote run started twice"
    assert sorted(p.name for p in (tmp_path / "remote" / "mirrors").iterdir()) == ["ws-1", "ws-2"], "only the finished run's tree goes"


def test_make_plan_offloads_mac_gates_from_a_mac(isolated_env, tmp_path, monkeypatch):
    """On a Mac, a configured tryout.host still takes the Mac-only gates (the app never launches on the laptop)."""
    home, _vg, tryout, _gl, _ls, _orch, _diag = isolated_env
    (home / "config.json").write_text(json.dumps({"tryout": {"host": "mini"}}))
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: ["app/Sources/Glance.swift"])
    monkeypatch.setattr(tryout.lifestage, "scenarios_for", lambda _w: None)
    monkeypatch.setattr(tryout, "_git_head", lambda _r: "abc")
    _host_is(monkeypatch, "laptop.local")
    assert tryout._is_this_machine("alice@localhost") and tryout._is_this_machine("127.0.0.1")
    assert not tryout._is_this_machine("127.example.com") and not tryout._is_this_machine("mini")
    with mock.patch.object(tryout.sys, "platform", "darwin"):
        assert tryout.make_plan(tmp_path)["host"] == "mini"
        _host_is(monkeypatch, "mini.local")
        assert tryout.make_plan(tmp_path)["host"] == "local"
        monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: ["scripts/diag.py"])
        _host_is(monkeypatch, "laptop")
        assert tryout.make_plan(tmp_path)["host"] == "local"


def test_run_tryout_offloads_mac_gates_override_and_self_host(isolated_env, tmp_path, monkeypatch):
    """Explicit Mac gates or --screenshots offload to tryout.host even when git diff has no app/ changes."""
    home, _vg, tryout, _gl, _ls, _orch, _diag = isolated_env
    (home / "config.json").write_text(json.dumps({"tryout": {"host": "mini"}}))
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: ["scripts/diag.py"])
    monkeypatch.setattr(tryout.lifestage, "scenarios_for", lambda _w: None)
    monkeypatch.setattr(tryout, "_git_head", lambda _r: "abc1234567")
    _host_is(monkeypatch, "laptop.local")
    ok_res = {"ok": True, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    with mock.patch.object(tryout.sys, "platform", "darwin"), \
         mock.patch.object(tryout, "exec_local", return_value=ok_res) as m_loc, \
         mock.patch.object(tryout, "_run_remote_tryout", return_value=ok_res) as m_rem:
        tryout.run_tryout(
            cwd=tmp_path, gates_override=["test-ui", "test-webkit"],
            want_screenshots=True, out_dir=str(tmp_path / "out1"),
        )
        assert m_rem.call_count == 1 and m_rem.call_args.args[0] == "mini" and not m_loc.called

        # Screenshots alone on a non-app diff still offload to mini.
        tryout.run_tryout(cwd=tmp_path, want_screenshots=True, out_dir=str(tmp_path / "out2"))
        assert m_rem.call_count == 2 and not m_loc.called

        # Non-Mac gates override stays local even on an app/ diff.
        monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: ["app/Sources/Glance.swift"])
        tryout.run_tryout(cwd=tmp_path, gates_override=["lint", "test-py"], out_dir=str(tmp_path / "out3"))
        assert m_loc.call_count == 1 and m_rem.call_count == 2

        # Passing this machine's own hostname runs locally instead of SSH-looping.
        tryout.run_tryout(cwd=tmp_path, host="laptop", gates_override=["test-ui"], out_dir=str(tmp_path / "out4"))
        assert m_loc.call_count == 2 and m_rem.call_count == 2


def test_theme_shots_wait_for_center_and_never_mislabel_a_clamped_width(tmp_path):
    """No shot before Center's first snapshot (its "Connecting" page proved nothing); every shot is taken with the chat
    out (beside it the page is narrower than the window, and Center's minimum is 801), and a shot whose width, look or
    capture didn't take is reported unproven, never saved under its name."""
    import tryout
    calls: list[list[str]] = []

    def run(cmd, _cwd, _deadline, _to, *, snap=True, toggles=True, eval_ok=lambda js: True, hc=False, cap_ok=True):
        calls.append(cmd)
        verb = cmd[1]
        if verb == "wait":
            return subprocess.CompletedProcess(cmd, 0 if snap else 1, "{}", "")
        if verb == "action" and "toggleChat" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "chatShown": not toggles}), "")
        if verb == "action":
            assert cmd[cmd.index("--window") + 1] == "dashboard"
            w = int(cmd[cmd.index("--width") + 1])
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "width": max(w, 480)}), "")
        if verb == "eval":
            js = cmd[-1]
            applied = contrast_rules if "if (!true)" in js else (-1 if hc else 0)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": eval_ok(js), "result": applied}), "")
        if verb == "screenshot":
            out = Path(cmd[cmd.index("--out") + 1])
            assert not out.exists(), "an earlier run's file is gone before the capture"
            if cap_ok:
                out.write_bytes(b"png")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": cap_ok}), "")
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    contrast_rules = 3

    def capture(**kw):
        calls.clear()
        for old in tmp_path.glob("dashboard-*.png"):
            old.unlink()
        with mock.patch.object(tryout, "_run_shot_cmd", side_effect=lambda *a: run(*a, **kw)):
            return tryout._capture_theme_shots(["uitest"], "sock", tmp_path, tmp_path, None)

    shots, _tel, unp = capture(snap=False)
    assert shots == [] and unp == ["screenshots skipped: Center never got its first snapshot"]
    assert [c[1] for c in calls] == ["wait"], "a resize or shot before Center's first snapshot"

    shots, _tel, unp = capture()
    # brand/DESIGN.md §13's dashboard matrix: 480/900/1280 in light and dark, and Increase Contrast in both at 1280
    assert [Path(s).name for s in shots] == [
        "dashboard-light-1280x820.png", "dashboard-dark-1280x820.png",
        "dashboard-light-contrast-1280x820.png", "dashboard-dark-contrast-1280x820.png",
        "dashboard-light-900x820.png", "dashboard-dark-900x820.png",
        "dashboard-light-480x760.png", "dashboard-dark-480x760.png",
    ]
    assert unp == [], unp
    assert calls[0][1] == "wait" and calls[0][-3] == tryout.CENTER_SNAP_JS
    assert "toggleChat" in calls[1] and sum("toggleChat" in c for c in calls) == 1, "the chat goes out once, before any shot"
    # each shot sets its whole look: a plain shot after a contrast one drops the copied contrast rules and sets its theme
    evals = [c[-1] for c in calls if c[1] == "eval"]
    assert evals == [tryout._shot_state_js(t, c) for t, c, _, _ in tryout.SHOT_MATRIX]
    assert all("getElementById('gl-shot-contrast')?.remove()" in js for js in evals)
    # the page's own Increase Contrast rules, keyed on the theme the shot sets, are what the contrast shots copy
    page = (Path(__file__).resolve().parent.parent / "app" / "dashboard.html").read_text()
    assert re.search(r'@media \(prefers-contrast: more\)\{:root\[data-appearance="dark"\]\{--ds-fg-muted:[^}]*\}'
                     r':root\[data-appearance="light"\]\{--ds-fg-muted:', page)
    # the predicate names the page's own binding: a top-level const isn't on window, so window.ui would never be true
    assert re.search(r"^const ui = ", page, re.M) and "window.ui" not in tryout.CENTER_SNAP_JS

    shots, _tel, unp = capture(toggles=False)  # the chat wouldn't go out: no shot is the page's own width
    assert shots == [] and not any("--width" in c for c in calls)
    assert unp == ["screenshots skipped: the chat pane wouldn't go out (a shot would be the page beside it)"], unp

    # a failed look on the plain shot after a contrast one: it would be the dark contrast page under a light name
    shots, _tel, unp = capture(eval_ok=lambda js: not ('"light"' in js and "if (!false)" in js))
    assert [Path(s).name for s in shots] == ["dashboard-dark-1280x820.png", "dashboard-light-contrast-1280x820.png",
                                             "dashboard-dark-contrast-1280x820.png", "dashboard-dark-900x820.png",
                                             "dashboard-dark-480x760.png"]
    assert unp == [f"screenshot light-{s}: its look wasn't set" for s in ("1280x820", "900x820", "480x760")], unp

    shots, _tel, unp = capture(hc=True)  # the Mac has Increase Contrast on: every plain shot would be a contrast one
    assert [Path(s).name for s in shots] == ["dashboard-light-contrast-1280x820.png", "dashboard-dark-contrast-1280x820.png"]
    assert len(unp) == 6 and all(u.endswith("the Mac has Increase Contrast on (a plain shot would be a contrast one)") for u in unp)

    stale = [tmp_path / "dashboard-light-1280x820.png", tmp_path / "dashboard-light-contrast-1280x820.png"]
    for old in stale:  # a rerun's files from before, a capture the app failed (its CLI still exits 0) and a shot never taken
        old.write_bytes(b"old")
    calls.clear()
    with mock.patch.object(tryout, "_run_shot_cmd", side_effect=lambda *a: run(*a, toggles=False)):
        tryout._capture_theme_shots(["uitest"], "sock", tmp_path, tmp_path, None)
    assert not any(old.exists() for old in stale), "a run that took no shot leaves none of an earlier run's"
    for old in stale:
        old.write_bytes(b"old")
    with mock.patch.object(tryout, "_run_shot_cmd", side_effect=lambda *a: run(*a, cap_ok=False, eval_ok=lambda js: "if (!true)" not in js)):
        shots, _tel, unp = tryout._capture_theme_shots(["uitest"], "sock", tmp_path, tmp_path, None)
    assert shots == [] and not any(old.exists() for old in stale) and len(unp) == 8, unp
    assert unp[0] == "screenshot light-1280x820: the capture failed" and unp[2] == "screenshot light-contrast-1280x820: its look wasn't set"

    contrast_rules = 0  # no contrast rules on the page: a "contrast" shot would be the plain one again
    shots, _tel, unp = capture()
    assert len(shots) == 6 and not any("contrast" in Path(s).name for s in shots)
    assert unp == ["screenshot light-contrast-1280x820: no Increase Contrast rules applied",
                   "screenshot dark-contrast-1280x820: no Increase Contrast rules applied"], unp


def test_run_require_fails_unproven_persists_bundle_and_allows_cache(isolated_env, tmp_path, monkeypatch, capsys):
    """`run --require` fails closed across real `run_tryout` + `exec_local` off macOS, persists `ok: false` in
    `bundle.json`, emits the `tryout.host` config hint only when Mac work is pending, checks diff-inferred
    required gates when `--gates` is omitted, and still passes a real cached gate."""
    home, _vg, tryout, _gl, _ls, _orch, _diag = isolated_env
    (home / "config.json").write_text(json.dumps({"tryout": {"min_free_gb": 0.01}}))
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    diff_files = ["scripts/diag.py"]
    tree_state = ("tree123", "base456")
    monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: list(diff_files))
    monkeypatch.setattr(tryout.lifestage, "scenarios_for", lambda _w: None)
    monkeypatch.setattr(tryout, "_git_head", lambda _r: "abc1234567")
    monkeypatch.setattr(tryout, "_tree_and_base", lambda _r, _b: tree_state)  # reads reassigned tree_state dynamically
    (tmp_path / "Makefile").write_text("lint:\n\t@true\n")

    base_argv = ["run", "--cwd", str(tmp_path), "--gates", "typecheck", "--out", str(tmp_path / "out1")]
    with mock.patch.object(tryout.sys, "platform", "linux"):
        # 1. Explicit Mac gate on Linux with no tryout.host: --require fails closed, persists bundle.json, adds hint.
        assert tryout.main([*base_argv, "--require"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and "typecheck" in out["error"]
        assert any("tryout.host" in u for u in out["unproven"]), out["unproven"]
        saved = json.loads(Path(out["bundle_path"]).read_text())
        assert saved["ok"] is False and saved["error"] == out["error"]

        # 2. Without --require, unproven stays a pass for verifiers.
        assert tryout.main(base_argv) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        # 3. Real cached pass satisfies --require without spurious unproven hints.
        tryout.gate_cache_store("tree123", "base456", {"name": "typecheck", "ok": True})
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "typecheck", "--out", str(tmp_path / "out2"), "--require"]) == 0
        cached_out = json.loads(capsys.readouterr().out)
        assert cached_out["ok"] is True and cached_out["unproven"] == []
        assert cached_out["gates"][0]["cached"] is True

        # 4. --require without --gates runs real make_plan/classify_diff and fails on unproven Mac gates.
        diff_files[:] = ["app/Sources/Glance.swift"]
        tree_state = ("tree456", "base456")
        for local_gate in ("lint", "test-js"):
            tryout.gate_cache_store("tree456", "base456", {"name": local_gate, "ok": True})
        assert tryout.main(["run", "--cwd", str(tmp_path), "--out", str(tmp_path / "out3"), "--require"]) == 1
        no_gates_out = json.loads(capsys.readouterr().out)
        assert no_gates_out["ok"] is False
        for mac_gate in ("test-webkit", "typecheck", "test-swift", "test-ui"):
            assert mac_gate in no_gates_out["error"], no_gates_out["error"]
        saved_no_gates = json.loads(Path(no_gates_out["bundle_path"]).read_text())
        assert saved_no_gates["ok"] is False and saved_no_gates["error"] == no_gates_out["error"]

        # 5. Swift diff running only a local gate emits no spurious tryout.host unproven hint.
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "lint", "--no-cache", "--out", str(tmp_path / "out4"), "--require"]) == 0
        local_only_out = json.loads(capsys.readouterr().out)
        assert local_only_out["ok"] is True and local_only_out["unproven"] == []

        # 6. --require with --fuzz or --screenshots off macOS fails closed and persists bundle.json.
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "lint", "--no-cache", "--fuzz", "--out", str(tmp_path / "out5"), "--require"]) == 1
        fuzz_out = json.loads(capsys.readouterr().out)
        assert fuzz_out["ok"] is False and "bughunt-fuzz" in fuzz_out["error"]
        assert json.loads(Path(fuzz_out["bundle_path"]).read_text())["ok"] is False

        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "lint", "--no-cache", "--screenshots", "--out", str(tmp_path / "out6"), "--require"]) == 1
        shots_out = json.loads(capsys.readouterr().out)
        assert shots_out["ok"] is False and "unproven" in shots_out["error"]
        assert json.loads(Path(shots_out["bundle_path"]).read_text())["ok"] is False

        # 7. Cached bughunt-fuzz satisfies --fuzz --require cleanly without contradictory unproven notes.
        tryout.gate_cache_store("tree456", "base456", {"name": "bughunt-fuzz", "ok": True})
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "lint", "--fuzz", "--out", str(tmp_path / "out7"), "--require"]) == 0
        cached_fuzz = json.loads(capsys.readouterr().out)
        assert cached_fuzz["ok"] is True and cached_fuzz["unproven"] == []

    # 8. --screenshots --require fails closed even on macOS when 0 screenshots are captured and unproven is empty.
    with mock.patch.object(tryout.sys, "platform", "darwin"):
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "lint", "--no-cache", "--screenshots", "--out", str(tmp_path / "out8"), "--require"]) == 1
        no_shots = json.loads(capsys.readouterr().out)
        assert no_shots["ok"] is False and "screenshots" in no_shots["error"]
        assert json.loads(Path(no_shots["bundle_path"]).read_text())["ok"] is False


def test_run_require_rejects_empty_gates_and_preserves_existing_errors(isolated_env, tmp_path, monkeypatch, capsys):
    """Empty `--gates` ("" or ","), programmatic `gates_override=[]`, and genuine failures all go through
    the real `main`/`run_tryout` path."""
    home, _vg, tryout, _gl, _ls, _orch, _diag = isolated_env
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    monkeypatch.setattr(tryout.verify_grade, "diff_files_git", lambda root, base: ["scripts/diag.py"])
    monkeypatch.setattr(tryout.lifestage, "scenarios_for", lambda _w: None)
    monkeypatch.setattr(tryout, "_git_head", lambda _r: "abc1234567")
    monkeypatch.setattr(tryout, "_tree_and_base", lambda _r, _b: ("tree789", "base456"))

    # 1. Empty --gates ("" or ",") fails closed instead of falling back or running 0 gates.
    for bad_gates in ("", ","):
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", bad_gates, "--require"]) == 1
        assert "at least one gate" in json.loads(capsys.readouterr().out)["error"]

    # 2. Direct Python caller passing gates_override=[] with require=True fails closed and persists bundle.json.
    empty_out = tryout.run_tryout(cwd=tmp_path, gates_override=[], out_dir=str(tmp_path / "out_empty"), require=True)
    assert empty_out["ok"] is False and "no required gates" in empty_out["error"]
    saved_empty = json.loads(Path(empty_out["bundle_path"]).read_text())
    assert saved_empty["ok"] is False and saved_empty["error"] == empty_out["error"]

    # 3. Genuine exec_local failure preserves original error instead of overwriting it with missing gates.
    (home / "config.json").write_text(json.dumps({"tryout": {"min_free_gb": 999999}}))
    with mock.patch.object(tryout.sys, "platform", "linux"):
        assert tryout.main(["run", "--cwd", str(tmp_path), "--gates", "typecheck", "--no-cache", "--out", str(tmp_path / "out_fail"), "--require"]) == 1
    fail_out = json.loads(capsys.readouterr().out)
    assert fail_out["ok"] is False and "insufficient disk space" in fail_out["error"]
    saved_fail = json.loads(Path(fail_out["bundle_path"]).read_text())
    assert saved_fail["ok"] is False and saved_fail["error"] == fail_out["error"]


def test_run_stops_once_its_held_stdin_closes(monkeypatch):
    import signal

    import tryout
    held, client = os.pipe()
    saved = os.dup(0)
    os.dup2(held, 0)
    os.close(held)
    monkeypatch.setenv("GREENLIGHT_TRYOUT_HELD_STDIN", "1")
    try:
        with pytest.raises(SystemExit) as e, tryout._unwind_on_kill():
            tryout._stop_when_client_goes()
            assert "GREENLIGHT_TRYOUT_HELD_STDIN" not in os.environ, "a gate's own try-out would watch the wrong stdin"
            assert os.read(0, 1) == b"", "a gate that reads stdin must not wait on the client"
            time.sleep(0.3)  # still going while the client holds on
            os.close(client)
            time.sleep(20)
            pytest.fail("the run outlived its client")
    finally:
        os.dup2(saved, 0)
        os.close(saved)
    assert e.value.code == 128 + signal.SIGTERM


def test_unwind_on_kill_raises_once_then_restores():
    """Screenshot capture turns SIGTERM into SystemExit (its `finally` stops the app and tmux server `start` left);
    a second signal mid-unwind is ignored, and the old handler is back afterwards."""
    import signal

    import tryout
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as e, tryout._unwind_on_kill():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        finally:
            assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    assert e.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) is before



def test_remote_sync_includes_internal_links_and_flags_an_incomplete_tree(isolated_env, tmp_path):
    _, _, tryout, _, _, _, _ = isolated_env
    repo = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "target").write_text("fixture")
    (repo / "internal").symlink_to("target")
    (tmp_path / "outside").write_text("outside")
    (repo / "external").symlink_to("../outside")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    with mock.patch.object(tryout, "_ssh_run", side_effect=_local_ssh):
        synced = tryout.sync_to_remote("mini", repo, "links", str(tmp_path / "remote"))
    remote = Path(synced["remote_path"])
    assert synced["ok"] and not synced["complete"]
    assert (remote / "internal").is_symlink() and (remote / "internal").read_text() == "fixture"
    assert not (remote / "external").is_symlink()


def test_sync_preserves_tracked_directory_alias_without_collecting_ignored_children(isolated_env, tmp_path):
    _, _, tryout, _, _, _, _ = isolated_env
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    original = repo / "shared" / "guide"
    original.mkdir(parents=True)
    (original / "README.md").write_text("shared")
    (repo / ".gitignore").write_text("ignored.txt\n")
    (original / "ignored.txt").write_text("ignored")
    aliases = repo / "aliases"
    aliases.mkdir()
    (aliases / "guide").symlink_to("../shared/guide", target_is_directory=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    with mock.patch.object(tryout, "_ssh_run", side_effect=_local_ssh):
        synced = tryout.sync_to_remote("mini", repo, "internal", str(tmp_path / "remote"))
    assert synced["ok"] and synced["complete"]
    alias = Path(synced["remote_path"]) / "aliases" / "guide"
    assert alias.is_symlink() and (alias / "README.md").read_text() == "shared"
    assert not (alias / "ignored.txt").exists()

    (repo / "external").symlink_to("..", target_is_directory=True)
    (repo / "absolute").symlink_to(original, target_is_directory=True)
    (repo / "loop").symlink_to("loop")
    (repo / "broken").symlink_to("missing")
    candidates = tryout._collect_sync_files(repo)
    assert not {"external", "absolute", "loop", "broken"} & {str(p) for p in candidates}


def test_ci_busy_desktop_timeout_is_retryable(isolated_env, tmp_path, monkeypatch, capsys):
    import ci_intel
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".greenlight-tryout/locks/gui"
    with tryout.acquire_slot(folder, label="holder"), mock.patch.object(tryout, "time", wraps=tryout.time) as clock:
        clock.monotonic.side_effect = [0, 601, 1801]
        clock.time_ns.return_value = 1
        clock.sleep.return_value = None
        assert tryout.main(["_ci-ui"]) == 1
        clock.sleep.assert_called_once()
        assert not tryout.gui_waiters(folder)
    log = capsys.readouterr().out
    assert "after 1800s" in log
    assert ci_intel.classify("macos-swift (native-ui)", log)["infra"] == "runner"


def test_ci_queues_ahead_of_tryouts_for_the_desktop(isolated_env, tmp_path):
    """A CI job that arrives after a waiting tryout still gets the desktop next; the holder is never cut off."""
    from concurrent.futures import ThreadPoolExecutor
    _, _, tryout, *_ = isolated_env
    folder = tmp_path / "locks/gui"
    order: list[str] = []

    def enter(label, first=False):
        with tryout.acquire_slot(folder, wait_secs=10, label=label, first=first):
            order.append(label)

    def queued(n):
        deadline = time.monotonic() + 5
        while len(tryout.gui_waiters(folder)) < n:
            assert time.monotonic() < deadline, "waiter never queued"
            time.sleep(0.02)

    with ThreadPoolExecutor(max_workers=3) as pool:
        with tryout.acquire_slot(folder, label="holder"):
            futs = [pool.submit(enter, "tryout-1")]
            queued(1)
            futs.append(pool.submit(enter, "ci", True))
            queued(2)
            futs.append(pool.submit(enter, "tryout-2"))
            queued(3)
            assert [w["label"] for w in tryout.gui_waiters(folder)] == ["ci", "tryout-1", "tryout-2"]
            assert [w["position"] for w in tryout.gui_waiters(folder)] == [1, 2, 3]
            order.append("holder")
        for f in futs:
            f.result()
    assert order == ["holder", "ci", "tryout-1", "tryout-2"]


def test_tryout_gui_queue_keeps_explicit_limits(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env

    def limits(gates, cfg, budget=None):
        with mock.patch.object(tryout, "_run_remote_tryout") as remote:
            tryout._execute_pending_gates("mini", tmp_path, tmp_path, gates, "full", "remote",
                                           cfg, gates, False, False, True, budget_secs=budget)
        kw = remote.call_args.kwargs
        return kw["slot_wait_secs"], kw["ssh_timeout"]

    assert limits(["test-ui"], tryout.load_config(tmp_path)) == (None, 3900)
    assert limits(["test-ui"], {"split_pools": False}) == (None, 4500)
    assert limits(["typecheck", "test-ui"], {}) == (None, 5300)
    assert limits(["lint", "typecheck", "test-ui"], {}) == (None, 5900)
    (tmp_path / ".greenlight-tryout.json").write_text('{"slot_wait_secs": 42}')
    assert limits(["test-ui"], tryout.load_config(tmp_path))[0] == 42
    assert limits(["test-ui"], {"slot_wait_secs": 0})[0] == 600
    assert limits(["test-ui"], {}, 40) == (10, 40)
    assert limits(["typecheck"], {}) == (None, 2000)
    assert limits(["test-ios"], {}) == (None, 17700)
    assert limits(["typecheck", "test-ios"], {}) == (None, 18500)  # iOS queue cap + gate
    assert limits(["test-ios", "test-ui"], {}) == (None, 20400)  # the iPhone pool is counted once
    assert limits(["bughunt-fuzz"], {}) == (None, 4500)
    assert limits(["test-ios"], {"slot_wait_secs": 42}) == (42, 5142)
    assert limits(["test-ios"], {"split_pools": False}) == (None, 5100)
    assert limits(["test-ios"], {}, 40) == (10, 40)


def test_the_iphone_suite_gets_longer_than_other_gates(isolated_env, tmp_path):
    """Its 13 UI tests take about eight minutes on an idle Mac, before the build."""
    _, _, tryout, *_ = isolated_env
    given = {}
    with mock.patch.object(tryout, "_run_gate_cmd", lambda _cwd, g, _argv, **kw: given.update({g: kw.get("timeout")}) or {"name": g, "ok": True}):
        for g in ("test-ios", "typecheck"):
            tryout._invoke_gate(tmp_path, g, tryout.GATE_CMDS[g], None, None)
        assert given == {"test-ios": 3900, "typecheck": 800}
        tryout._invoke_gate(tmp_path, "test-ios", [], None, None, gate_timeout=40)
        assert given["test-ios"] == 40
        tryout._invoke_gate(tmp_path, "test-ios", [], None, None, deadline=time.monotonic() + 40)
    assert 1 <= given["test-ios"] <= 40


def test_a_checkout_can_ask_for_longer_for_its_own_suite(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    given = []

    def gate(name, **kw):
        with mock.patch.object(tryout, "_run_gate_cmd", lambda _cwd, g, _argv, **k: given.append(k.get("timeout")) or {"name": g, "ok": True}):
            tryout._invoke_gate(tmp_path, name, [], None, None, **kw)
        return given[-1]

    def says(limits):
        (tmp_path / ".greenlight-tryout.json").write_text(json.dumps({"gate_secs": limits}))

    says({"test-ios": 11100})
    assert [gate("test-ios"), gate("typecheck"), gate("test-ios", gate_timeout=40)] == [11100, 800, 40]
    with mock.patch.object(tryout, "_run_remote_tryout") as remote:
        tryout._execute_pending_gates("mini", tmp_path, tmp_path, ["test-ios"], "full", "remote", tryout.load_config(tmp_path), ["test-ios"], False, False, True)
    assert remote.call_args.kwargs["ssh_timeout"] == 1200 + 11100 + 3 * (11100 + 300)
    with mock.patch.object(tryout, "_run_gate_batch", return_value=([], [], [], [], False)), \
            mock.patch.object(tryout, "acquire_slot", wraps=tryout.acquire_slot) as acquire:
        tryout.exec_local(tmp_path, tmp_path / "out", ["test-ios"], "ios", tmp_path / "locks", min_free_gb=0, split_pools=True)
    assert [c.kwargs["wait_secs"] for c in acquire.call_args_list] == [3 * (11100 + 300)]
    with mock.patch.object(tryout, "_run_gate_batch", return_value=([], [], [], [], False)), \
            mock.patch.object(tryout, "acquire_slot", wraps=tryout.acquire_slot) as acquire:
        tryout.exec_local(tmp_path, tmp_path / "cpu", ["lint"], "full", tmp_path / "locks", min_free_gb=0, heavy_slots=1)
    assert acquire.call_args.kwargs["wait_secs"] == 11100 + 300
    says({"test-ios": 60, "typecheck": 30})  # never less than what every checkout gets
    assert [gate("test-ios"), gate("typecheck")] == [3900, 800]
    says({"test-ios": 10**9})
    assert gate("test-ios") == tryout.MAX_GATE_SECS
    for bad in ("soon", None, True, 1.5):
        says({"test-ios": bad})
        assert gate("test-ios") == 3900
    says(["test-ios"])
    assert gate("test-ios") == 3900


def test_a_run_records_how_long_it_queued_for_its_slots(isolated_env, tmp_path, monkeypatch, capsys):
    _, _, tryout, _, _, _, diag = isolated_env
    locks = tmp_path / "locks"

    def run(out, **kw):
        return tryout.exec_local(tmp_path, tmp_path / out, ["typecheck"], "swift", locks, min_free_gb=0, split_pools=True, **kw)

    with mock.patch.object(tryout, "_run_gate_batch", return_value=([], [], [], [], False)):
        with tryout.acquire_slot(locks / "cpu", wait_secs=1, label="other PR"):
            busy = run("busy", budget_secs=1)  # never got it: that wait counts too
        free = run("free")
    assert busy["telemetry"]["wait_secs"] >= 0.5 and free["telemetry"]["wait_secs"] < 0.5
    assert json.loads((tmp_path / "busy" / "bundle.json").read_text())["telemetry"]["wait_secs"] == busy["telemetry"]["wait_secs"]

    with tryout.acquire_slot(locks / "cpu", wait_secs=1, label="other PR"):  # no budget: it gives up with an error
        monkeypatch.setenv("GREENLIGHT_TRYOUT_SLOT_WAIT", "1")
        capsys.readouterr()
        assert tryout.main(["_exec-local", "--cwd", str(tmp_path), "--out", str(tmp_path / "gone"), "--gates", "typecheck", "--tier", "swift",
                            "--slot-dir", str(locks), "--min-free-gb", "0", "--split-pools"]) == 1
    gave_up = json.loads(capsys.readouterr().out)
    assert "busy" in gave_up["error"] and gave_up["telemetry"]["wait_secs"] >= 0.9

    a, b, old = {"telemetry": {"wait_secs": 40.0}}, {"telemetry": {"wait_secs": 2.5}}, {"telemetry": {}}
    assert tryout._merge_bundles(a, b, "swift", "mini")["telemetry"]["wait_secs"] == 40.0  # side by side
    assert tryout._merge_bundles(a, old, "swift", "mini")["telemetry"]["wait_secs"] == 40.0
    assert tryout._merge_failover_bundles(a, b, "swift", "mini", "host_dropped")["telemetry"]["wait_secs"] == 42.5  # one after the other

    import tryout_worker
    assert tryout_worker._merge_phase_bundles(a, b, "swift", "w")["telemetry"]["wait_secs"] == 42.5

    root, cfg = tmp_path / "ws", tryout.load_config(".")
    root.mkdir()
    with mock.patch.object(tryout, "_execute_pending_gates", return_value={"ok": True, "gates": [], **a}):
        tryout.run_tryout(root, gates_override=["typecheck"], host="local", use_cache=False)
    runs = [e for e in map(json.loads, diag.path().read_text().splitlines()) if e["kind"] == "tryout" and e.get("op") == "run"]
    assert runs[-1]["wait_secs"] == 40.0

    monkeypatch.setattr(tryout, "load_config", lambda *a, **k: {**cfg, "slot_wait_secs": 1, "local_max_slots": 1})
    with tryout.acquire_slot(tryout.tryout_root() / "locks", wait_secs=1, label="other PR"), pytest.raises(TimeoutError):
        tryout.run_tryout(root, gates_override=["lint"], host="local", use_cache=False)
    runs = [e for e in map(json.loads, diag.path().read_text().splitlines()) if e["kind"] == "tryout" and e.get("op") == "run"]
    assert "err" in runs[-1] and runs[-1]["wait_secs"] >= 0.9

    # A hybrid run queues here on another thread: its wait is recorded, never one this thread had before.
    tryout._waited.secs = 500.0
    plan = {"tier": "swift", "sha": "", "required_gates": ["lint", "test-ui"], "host": "mini", "unproven": []}
    monkeypatch.setattr(tryout, "make_plan", lambda *a, **k: dict(plan))
    monkeypatch.setattr(tryout, "_execute_remote_mac", lambda *a, **k: {"ok": True, "gates": [], "runner": "mini", **b})
    with tryout.acquire_slot(tryout.tryout_root() / "locks", wait_secs=1, label="other PR"), pytest.raises(TimeoutError):
        tryout.run_tryout(root, host="mini", use_cache=False)
    runs = [e for e in map(json.loads, diag.path().read_text().splitlines()) if e["kind"] == "tryout" and e.get("op") == "run"]
    assert "err" in runs[-1] and 0.9 <= runs[-1]["wait_secs"] < 60


@pytest.mark.parametrize("split", [True, False])
def test_mixed_pool_default_waits(isolated_env, tmp_path, monkeypatch, split):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    with mock.patch.object(tryout, "acquire_slot", wraps=tryout.acquire_slot) as acquire, \
         mock.patch.object(tryout, "_run_gate_batch", return_value=([], [], [], [], False)):
        tryout.exec_local(tmp_path, tmp_path / "out", ["typecheck", "test-ui"], "swift",
                          tmp_path / "locks", min_free_gb=0, split_pools=split)
    assert [call.kwargs["wait_secs"] for call in acquire.call_args_list] == [600, 1800]


def test_local_status_of_a_custom_root_shows_the_shared_desktop(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    gui, custom = tmp_path / ".greenlight-tryout/locks/gui", tmp_path / "custom"
    probe = lambda root, pool, cap=1: tryout._probe_host_slot("local", str(root), pool, cap)["busy"]
    assert not tryout.remote_status("local", str(custom))["busy"] and not probe(custom, "gui")
    with tryout.acquire_slot(gui, label="holder"):
        (gui / "wait-1.json").write_text(json.dumps({"pid": os.getpid(), "label": "next"}))
        status = tryout.remote_status("local", str(custom))
        assert status["busy"] and [s["label"] for s in status["pools"]["gui"]] == ["holder"]
        assert [w["label"] for w in status["gui_queue"]] == ["next"]
        assert probe(custom, "gui") and not probe(custom, "cpu")
        assert not probe(custom, "gui", 2)  # one holder, however many roots are read
        (gui / "wait-1.json").unlink()
    assert not probe(custom, "gui")


def test_ci_native_suites_share_one_tryout_gui_slot(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".greenlight-tryout/locks/gui"
    slot = folder / "slot-1.lock"
    monkeypatch.setenv("GREENLIGHT_GUI_ASSIGNMENT", "remote")
    def remote(host, body, timeout):
        return json.loads(subprocess.check_output([sys.executable, "-c", body], text=True, timeout=timeout))

    monkeypatch.setattr(tryout, "_remote_inline_py", remote)
    with tryout.acquire_slot(folder, label="ci"):
        custom = str(tmp_path / "custom")
        assert tryout.remote_doctor("mini", remote_root=custom)["busy"]
        assert tryout.remote_status("mini", custom)["pools"]["gui"][0]["label"] == "ci"
        assert tryout._probe_host_slot("mini", custom, "gui")["busy"]
        for split, assigned in ((True, True), (True, False), (False, False)):
            if not assigned:
                monkeypatch.delenv("GREENLIGHT_GUI_ASSIGNMENT", raising=False)
            bundle = tryout.exec_local(tmp_path, tmp_path / "out", ["test-ui"], "swift", Path(custom) / "locks",
                                       min_free_gb=0, slot_wait_secs=1, split_pools=split)
            assert not bundle["ok"] and bundle["telemetry"]["gui_busy"]
            assert not bundle["gates"]
    seen = []

    monkeypatch.setattr(tryout, "_small_mac_slots", lambda: 1)

    def suite(cmd, *, timeout, stream):
        assert slot.is_dir() and stream
        assert (folder.parent / "heavy/slot-1.lock").is_dir()
        with pytest.raises(TimeoutError), tryout.acquire_slot(folder, wait_secs=0, label="other"):
            pytest.fail("two native jobs on one desktop")
        seen.append((cmd, timeout))
        return 0, "", "", False

    monkeypatch.setattr("run_py_tests.run_in_group", suite)
    assert tryout.main(["_ci-ui"]) == 0
    assert seen == [([sys.executable, "-u", f"tests/test_uitest{suffix}.py"], timeout)
                    for suffix, timeout in [("", 1500), ("_l1", 600), ("_palette", 300), ("_relaunch", 300)]]
    assert not slot.exists()
    with mock.patch("run_py_tests.run_in_group", return_value=(0, "", "", True)) as run:
        assert tryout.main(["_ci-ui"]) != 0
        run.assert_called_once()
    assert not slot.exists()
    with mock.patch("run_py_tests.run_in_group", return_value=(3, "", "", False)) as run:
        assert tryout.main(["_ci-ui"]) == 3
        run.assert_called_once()
    assert not slot.exists()


def test_native_ci_streams_live_output(isolated_env, capfd):
    from run_py_tests import run_in_group

    rc, out, err, timed_out = run_in_group([sys.executable, "-c", "print('check completed')"], stream=True)
    assert (rc, out, err, timed_out) == (0, "", "", False)
    assert "check completed" in capfd.readouterr().out


def test_screenshot_build_outlasting_start_limit_still_captures(isolated_env, tmp_path, monkeypatch):
    """A fake uitest.py whose build outlasts UITEST_START_SECS and whose launch is instant still produces screenshots."""
    _, _, tryout, *_ = isolated_env
    import uitest

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    fake_bin = tmp_path / "fake-greenlight-bin"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    # Real subprocess fake uitest.py: build takes 1.3s (> 1s start limit), start requires --binary and is instant.
    fake_uitest = f"""
import json, sys, time
from pathlib import Path
cmd = sys.argv[1]
if cmd == "build":
    time.sleep(1.3)
    print(json.dumps({{"ok": True, "binary": {str(fake_bin)!r}}}))
elif cmd == "start":
    assert "--binary" in sys.argv and sys.argv[sys.argv.index("--binary") + 1] == {str(fake_bin)!r}, sys.argv
    print(json.dumps({{"ok": True, "socket": "/tmp/fake-shot.sock"}}))
elif cmd == "screenshot":
    out_p = Path(sys.argv[sys.argv.index("--out") + 1])
    out_p.write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
    print(json.dumps({{"ok": True}}))
elif cmd == "action" and "resize" in sys.argv:
    w = int(sys.argv[sys.argv.index("--width") + 1])
    print(json.dumps({{"ok": True, "width": w}}))
elif cmd == "eval":
    print(json.dumps({{"ok": True, "result": 3}}))
elif cmd == "action" and "toggleChat" in sys.argv:
    print(json.dumps({{"ok": True, "chatShown": False}}))
elif cmd == "state":
    print(json.dumps({{"jsErrors": []}}))
else:
    print(json.dumps({{"ok": True}}))
"""
    (repo / "scripts" / "uitest.py").write_text(fake_uitest)
    monkeypatch.setattr(tryout.sys, "platform", "darwin")
    monkeypatch.setattr(tryout.shutil, "which", lambda _name: None)
    monkeypatch.setattr(tryout, "UITEST_BUILD_SECS", 10)
    monkeypatch.setattr(tryout, "UITEST_START_SECS", 1)
    monkeypatch.setattr(tryout, "SHOT_MATRIX", (("light", False, 1280, 800),))

    shots, tel, unp = tryout._capture_uitest_shots(repo, tmp_path / "out")
    assert len(shots) == 1 and Path(shots[0]).is_file() and tel.get("page_errors") == 0 and not unp, (shots, tel, unp)

    # A test host's stop time during the build stops it there: nothing is launched.
    stop = threading.Event()
    timer = threading.Timer(0.3, stop.set)
    timer.start()
    shots, tel, unp = tryout._capture_uitest_shots(repo, tmp_path / "out-stopped", cancel_event=stop)
    timer.join()
    assert (shots, tel, unp) == ([], {"screenshots_complete": False}, ["screenshots cancelled"])

    # An older checkout's uitest.py has no `build` (argparse refuses it): `start` builds, under both limits together.
    older = "import argparse, sys\nif sys.argv[1] == 'build':\n    p = argparse.ArgumentParser()\n" \
        "    p.add_subparsers(dest='cmd').add_parser('start')\n    p.parse_args()\n"
    legacy = fake_uitest.replace('if cmd == "build":\n    time.sleep(1.3)', 'if cmd == "never":\n    pass').replace(
        'assert "--binary" in sys.argv and sys.argv[sys.argv.index("--binary") + 1] == ' + repr(str(fake_bin)), 'time.sleep(1.3)\n    assert "--binary" not in sys.argv')
    (repo / "scripts" / "uitest.py").write_text(older + legacy)
    shots, tel, unp = tryout._capture_uitest_shots(repo, tmp_path / "out-older")
    assert len(shots) == 1 and not unp, (shots, tel, unp)

    # Real uitest.py `build` subcommand prints the compiled binary path as JSON.
    with mock.patch.object(uitest, "build_test_binary", return_value=fake_bin), \
         mock.patch.object(sys, "argv", ["uitest.py", "build"]), \
         mock.patch("sys.stdout", new_callable=io.StringIO) as buf:
        assert uitest.main() == 0
    assert json.loads(buf.getvalue()) == {"ok": True, "binary": str(fake_bin)}


def test_bughunt_fuzz_gets_1500s_and_outlasts_prebake_budget(isolated_env, tmp_path):
    """bughunt-fuzz gets 1500 s (> 600 s) and orchestrate._gate_outlasts skips uncached pre-bake for it."""
    _, _, tryout, *_ = isolated_env
    import orchestrate

    assert not orchestrate._gate_outlasts(tmp_path, "origin/main", ["test-webkit", "typecheck"], orchestrate.GATE_BUDGET)
    assert tryout.GATE_SECS["bughunt-fuzz"] == 1500 and tryout.GATE_SECS["bughunt-fuzz"] > tryout.DEFAULT_GATE_SECS
    given = {}
    with mock.patch.object(tryout, "_run_gate_cmd", lambda _cwd, g, _argv, **kw: given.update({g: kw.get("timeout")}) or {"name": g, "ok": True}):
        tryout._invoke_gate(tmp_path, "bughunt-fuzz", tryout.GATE_CMDS["bughunt-fuzz"], None, None)
    assert given["bughunt-fuzz"] == 1500
    with mock.patch.object(tryout, "_tree_and_base", return_value=("tree-fuzz", "base-fuzz")):
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["bughunt-fuzz"], orchestrate.GATE_BUDGET) is True
        tryout.gate_cache_store("tree-fuzz", "base-fuzz", {"name": "bughunt-fuzz", "ok": True})
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["bughunt-fuzz"], orchestrate.GATE_BUDGET) is False


def test_a_checkouts_longer_gate_outlasts_the_prebake_budget_too(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    import orchestrate

    with mock.patch.object(tryout, "_tree_and_base", return_value=("tree-long", "base-long")):
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["test-ios"], 600) is True
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["typecheck"], 600) is False
        (tmp_path / ".greenlight-tryout.json").write_text('{"gate_secs": {"typecheck": 1800}}')
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["typecheck"], 600) is True
        (tmp_path / ".greenlight-tryout.json").write_text('{"gate_secs": {"typecheck": 600}}')  # what it gets anyway
        assert orchestrate._gate_outlasts(tmp_path, "origin/main", ["typecheck"], 360) is False


def test_ios_slot_queues_fifo_up_to_its_cap(isolated_env, tmp_path):
    """Two waiters on a held `ios` slot get it in arrival order; the wait outlasts one suite ahead and has an overall cap."""
    from concurrent.futures import ThreadPoolExecutor

    _, _, tryout, *_ = isolated_env
    folder = tmp_path / "locks/ios"
    order: list[str] = []

    def enter(label, **kw):
        with tryout.acquire_slot(folder, wait_secs=10, label=label, **kw):
            order.append(label)

    def queued(n):
        deadline = time.monotonic() + 5
        while len(tryout.gui_waiters(folder)) < n:
            assert time.monotonic() < deadline, "waiter never queued"
            time.sleep(0.02)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with tryout.acquire_slot(folder, label="holder"):
            f1 = pool.submit(enter, "ios-1")
            queued(1)
            f2 = pool.submit(enter, "ios-2", first=True)  # only the desktop has a front of the queue
            queued(2)
            assert [w["label"] for w in tryout.gui_waiters(folder)] == ["ios-1", "ios-2"]
            order.append("holder")
        f1.result()
        f2.result()
    assert order == ["holder", "ios-1", "ios-2"] and not tryout.gui_waiters(folder)

    # The default wait covers more than one whole suite ahead, and still ends when the holder never finishes.
    assert 2 * tryout.GATE_SECS["test-ios"] < tryout.IOS_WAIT_SECS
    with (
        tryout.acquire_slot(folder, label="stuck"),
        pytest.raises(TimeoutError, match="after 0.3s"),
        tryout.acquire_slot(folder, wait_secs=0.3, label="capped"),
    ):
        pytest.fail("should have timed out at the cap")
    assert not tryout.gui_waiters(folder)

    # A test host's stop time ends the wait and gives up its place.
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool, tryout.acquire_slot(folder, label="holder"):
        waiter = pool.submit(enter, "stopped", cancel_event=stop)
        queued(1)
        stop.set()
        with pytest.raises(TimeoutError):
            waiter.result(timeout=3)
    assert not tryout.gui_waiters(folder) and "stopped" not in order


def test_stop_shot_app_timeout_exceeds_uitest_ps_budget(isolated_env, tmp_path):
    """_stop_shot_app gives `uitest.py stop` more than uitest._stop_cli's worst-case ps budget."""
    _, _, tryout, *_ = isolated_env
    # uitest._stop_cli worst-case ps budget is 5s (_try_session_pids) + 10s (_tree) + 4*5s (reap) = 35s.
    assert tryout.UITEST_STOP_TIMEOUT_SECS >= 45

    sock_dir = tmp_path / "gl-uitest-12345678-x"
    sock_dir.mkdir()
    sock = str(sock_dir / "ui.sock")
    started = tmp_path / "started.json"
    seen_timeouts: list[object] = []

    def fake_run(cmd, **kw):
        seen_timeouts.append(kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, '{"ok": true}', "")

    import signal as _sig

    prev_sigs = {s: _sig.getsignal(s) for s in (_sig.SIGTERM, _sig.SIGHUP)}
    try:
        with mock.patch.object(tryout.subprocess, "run", side_effect=fake_run):
            errs = tryout._stop_shot_app(["python3", "scripts/uitest.py"], sock, tmp_path, started)
    finally:
        for s, handler in prev_sigs.items():
            _sig.signal(s, handler)
    assert errs == []
    assert seen_timeouts == [tryout.UITEST_STOP_TIMEOUT_SECS]


def test_local_gc_prunes_stale_uitest_tempdirs(isolated_env, tmp_path):
    """local_gc prunes stale verified-dead gl-uitest-* tempdirs under uitest_tmp_root."""
    _, _, tryout, *_ = isolated_env
    import uitest

    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    stale = fake_tmp / "gl-uitest-deadbeef-a1b2c3d4"
    fresh = fake_tmp / "gl-uitest-cafebabe-e5f6a7b8"
    stale.mkdir()
    fresh.mkdir()
    (stale / "meta.json").write_text(json.dumps({"pid": 999999, "root": str(stale)}))
    (fresh / "meta.json").write_text(json.dumps({"pid": 999999, "root": str(fresh)}))
    old_ts = time.time() - 7200
    os.utime(stale, (old_ts, old_ts))

    with (
        mock.patch.object(uitest, "_ps_snapshot", return_value=[f"{os.getpid()} 1 python3 test"]),
        mock.patch.object(uitest, "_try_session_pids", return_value=set()),
    ):
        res = tryout.local_gc(tmp_path / "tryout-root", max_age_hours=24, uitest_tmp_root=fake_tmp)
    assert f"tmp/{stale.name}" in res["removed"]
    assert not stale.exists() and fresh.exists()


def test_hybrid_and_failover_slot_timeout_combines_waits(isolated_env, tmp_path):
    """Hybrid parallel SlotTimeout combines waits with max(...); failover SlotTimeout adds prior wait_secs."""
    _, _, tryout, *_ = isolated_env
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = {"host": "mini", "hosts": ["mini", "mini2"], "max_slots": 1, "local_max_slots": 1}

    # 1. Hybrid: remote raises SlotTimeout(12.0), local succeeds with wait_secs=28.5 -> max == 28.5.
    with (
        mock.patch.object(tryout, "exec_local", return_value={"ok": True, "gates": [], "telemetry": {"wait_secs": 28.5}}),
        mock.patch.object(tryout, "_execute_remote_mac", side_effect=tryout.SlotTimeout("rem busy", 12.0)),
        pytest.raises(tryout.SlotTimeout) as exc1,
    ):
        tryout._execute_pending_gates(
            "mini", repo, tmp_path / "out1", ["lint", "typecheck"], "full", "~/.gl", cfg,
            None, False, False, True, had_mac_gates=True,
        )
    assert exc1.value.wait_secs == 28.5 and "rem busy" in str(exc1.value)

    # 2. Hybrid: local raises SlotTimeout(9.0), remote succeeds with wait_secs=31.0 -> max == 31.0.
    with (
        mock.patch.object(tryout, "exec_local", side_effect=tryout.SlotTimeout("loc busy", 9.0)),
        mock.patch.object(tryout, "_execute_remote_mac", return_value={"ok": True, "runner": "mini", "gates": [], "telemetry": {"wait_secs": 31.0}}),
        pytest.raises(tryout.SlotTimeout) as exc2,
    ):
        tryout._execute_pending_gates(
            "mini", repo, tmp_path / "out2", ["lint", "typecheck"], "full", "~/.gl", cfg,
            None, False, False, True, had_mac_gates=True,
        )
    assert exc2.value.wait_secs == 31.0 and "loc busy" in str(exc2.value)

    # 3. Hybrid: both raise SlotTimeout(14.0 and 22.5) -> max == 22.5.
    with (
        mock.patch.object(tryout, "exec_local", side_effect=tryout.SlotTimeout("loc busy", 22.5)),
        mock.patch.object(tryout, "_execute_remote_mac", side_effect=tryout.SlotTimeout("rem busy", 14.0)),
        pytest.raises(tryout.SlotTimeout) as exc3,
    ):
        tryout._execute_pending_gates(
            "mini", repo, tmp_path / "out3", ["lint", "typecheck"], "full", "~/.gl", cfg,
            None, False, False, True, had_mac_gates=True,
        )
    assert exc3.value.wait_secs == 22.5

    # 4. Hybrid: non-SlotTimeout error propagates even if sibling raised SlotTimeout.
    with (
        mock.patch.object(tryout, "exec_local", side_effect=RuntimeError("local boom")),
        mock.patch.object(tryout, "_execute_remote_mac", side_effect=tryout.SlotTimeout("rem busy", 14.0)),
        pytest.raises(RuntimeError, match="local boom"),
    ):
        tryout._execute_pending_gates(
            "mini", repo, tmp_path / "out4", ["lint", "typecheck"], "full", "~/.gl", cfg,
            None, False, False, True, had_mac_gates=True,
        )

    # 5. Failover: primary returns reroutable bundle with wait_secs=8.5, fallback raises SlotTimeout(14.2) -> 22.7.
    primary_res = {
        "ok": False, "tier": "swift", "runner": "mini",
        "gates": [{"name": "typecheck", "ok": True}], "screenshots": [], "defects": [], "unproven": [],
        "telemetry": {"wait_secs": 8.5},
        "reroute_reason": "worker_error", "reroute_gates": ["test-ui"],
        "reroute_screenshots": False, "reroute_fuzz": False,
    }

    def fake_remote(target, *_a, **_kw):
        if target == "mini":
            return primary_res
        raise tryout.SlotTimeout("fallback busy", 14.2)

    with (
        mock.patch.object(tryout, "_run_remote_tryout", side_effect=fake_remote),
        mock.patch.object(tryout, "select_remote_host", return_value="mini2"),
        pytest.raises(tryout.SlotTimeout) as exc5,
    ):
        tryout._run_remote_with_failover(
            "mini", ["mini", "mini2"], repo, tmp_path / "out5", ["typecheck", "test-ui"],
            "swift", "~/.gl", cfg, False, False, allow_failover=True,
        )
    assert exc5.value.wait_secs == 22.7 and "fallback busy" in str(exc5.value)
    assert isinstance(exc5.value.partial, dict)
    assert exc5.value.partial["ok"] is False
    assert [g["name"] for g in exc5.value.partial["gates"]] == ["typecheck"]
    assert exc5.value.partial["telemetry"]["wait_secs"] == 22.7


def test_slot_timeout_preserves_partial_gates_through_parallel_failover_and_main(isolated_env, tmp_path, capsys):
    """Completed sibling/phase-1 gates survive SlotTimeout through _collect_parallel_bundles, failover, and main()."""
    from concurrent.futures import Future

    _, _, tryout, *_ = isolated_env

    # 1. _collect_parallel_bundles preserves completed sibling gates and partial gates with max wait.
    f_done: Future = Future()
    f_done.set_result({
        "ok": True,
        "gates": [{"name": "lint", "ok": True}],
        "screenshots": ["a.png"],
        "defects": [],
        "unproven": [],
        "telemetry": {"wait_secs": 18.5},
    })
    f_timeout: Future = Future()
    f_timeout.set_exception(
        tryout.SlotTimeout(
            "gui busy",
            12.0,
            partial={
                "ok": False,
                "gates": [{"name": "typecheck", "ok": True}],
                "screenshots": [],
                "defects": [],
                "unproven": ["gui timed out"],
                "telemetry": {"wait_secs": 12.0},
            },
        )
    )
    with pytest.raises(tryout.SlotTimeout) as exc_par:
        tryout._collect_parallel_bundles(f_done, f_timeout)
    assert exc_par.value.wait_secs == 18.5
    assert isinstance(exc_par.value.partial, dict)
    assert exc_par.value.partial["ok"] is False
    assert [g["name"] for g in exc_par.value.partial["gates"]] == ["lint", "typecheck"]
    assert exc_par.value.partial["screenshots"] == ["a.png"]
    assert exc_par.value.partial["telemetry"]["wait_secs"] == 18.5
    assert exc_par.value.partial["telemetry"]["gates_passed"] == 2
    assert exc_par.value.partial["telemetry"]["gates_failed"] == 0

    # 2. _run_remote_with_failover merges phase-1 res with fallback SlotTimeout.partial and sums waits.
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = {"host": "mini", "hosts": ["mini", "mini2"], "max_slots": 1, "local_max_slots": 1}
    phase1 = {
        "ok": False, "tier": "swift", "runner": "mini",
        "gates": [{"name": "typecheck", "ok": True}], "screenshots": [], "defects": [], "unproven": [],
        "telemetry": {"wait_secs": 6.0},
        "reroute_reason": "worker_error", "reroute_gates": ["test-swift", "test-ui"],
        "reroute_screenshots": False, "reroute_fuzz": False,
    }
    fb_partial = {
        "ok": False, "tier": "swift", "runner": "mini2",
        "gates": [{"name": "test-swift", "ok": True}], "screenshots": [], "defects": [], "unproven": ["gui busy"],
        "telemetry": {"wait_secs": 9.5},
    }

    def fake_remote_fo(target, *_a, **_kw):
        if target == "mini":
            return phase1
        raise tryout.SlotTimeout("mini2 gui busy", 9.5, partial=fb_partial)

    with (
        mock.patch.object(tryout, "_run_remote_tryout", side_effect=fake_remote_fo),
        mock.patch.object(tryout, "select_remote_host", return_value="mini2"),
        pytest.raises(tryout.SlotTimeout) as exc_fo,
    ):
        tryout._run_remote_with_failover(
            "mini", ["mini", "mini2"], repo, tmp_path / "out_fo", ["typecheck", "test-swift", "test-ui"],
            "swift", "~/.gl", cfg, False, False, allow_failover=True,
        )
    assert exc_fo.value.wait_secs == 15.5
    assert isinstance(exc_fo.value.partial, dict)
    assert exc_fo.value.partial["ok"] is False
    assert [g["name"] for g in exc_fo.value.partial["gates"]] == ["typecheck", "test-swift"]
    assert exc_fo.value.partial["telemetry"]["wait_secs"] == 15.5

    # 3. main() preserves e.partial completed gates/screenshots/unproven in its JSON output.
    partial_exc = tryout.SlotTimeout(
        "slot busy",
        19.2,
        partial={
            "ok": False,
            "gates": [{"name": "lint", "ok": True}],
            "screenshots": ["dash.png"],
            "defects": [],
            "unproven": ["gui busy"],
            "telemetry": {"gates_passed": 1, "gates_failed": 0},
        },
    )
    with mock.patch.object(tryout, "run_tryout", side_effect=partial_exc):
        rc = tryout.main(["run", "--cwd", str(repo)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "slot busy"
    assert [g["name"] for g in out["gates"]] == ["lint"]
    assert out["screenshots"] == ["dash.png"]
    assert out["unproven"] == ["gui busy"]
    assert out["telemetry"]["wait_secs"] == 19.2
    assert out["telemetry"]["gates_passed"] == 1


def test_infrastructure_cannot_pass_or_trigger_a_fix(isolated_env, tmp_path):
    _, vg, tryout, gl, *_ = isolated_env
    import yolo

    timeout = {"name": "test-ui", "ok": False, "timed_out": True}
    boot = {"name": "test-ios", "ok": False, "detail": "simctl bootstatus failed: timeout"}
    ios = tryout._gate_result("test-ios", 1, 12, "FAILED: iPhone tests, 12s", "iPhone tests failed: simctl bootstatus failed", False, 60)
    listing = {**boot, "detail": "simctl list devices failed: xcrun timed out after 20s"}
    launchd = {**boot, "detail": "Unable to boot the Simulator. launchd failed to respond."}
    launch_timeout = {**boot, "detail": "Timed out trying to boot simulator after waiting 60.00s."}
    for gate in (timeout, boot, ios, listing, launchd, launch_timeout, {**boot, "detail": "Failed to boot simulator"}):
        grade = vg.grade_bundle({"tier": "full", "gates": [gate]})
        assert grade["verdict"] == "uncertain" and grade["failed_gates"] == []
        assert grade["infrastructure_gates"] == [gate["name"]] and "infrastructure" in grade["reason"]
        row = {"next": {"step": "verified"}, "mr": {"verify": {"grade": grade, "phase": "escalated"}}}
        assert yolo._escalated(row, []) == yolo.PARK
    # Recorded without a grade, beside a finding: still missing evidence, so no builder is sent.
    ungraded = {"phase": "escalated", "verdict": "uncertain", "defects": ["major: crash on load"], "unproven": ["infrastructure: test-ios (host lost)"]}
    assert yolo._escalated({**row, "mr": {"verify": ungraded}}, []) == yolo.PARK
    with mock.patch.object(tryout, "_invoke_gate", return_value=timeout):
        assert tryout._run_gate_batch(tmp_path, ["lint"])[1] == []
        assert tryout._run_gate_batch(tmp_path, ["lint", "test-py"])[1] == []
    failed = tryout._gate_result("test-ui", 124, 60, "FAILED test_a\n" + "x" * 70000, "timeout", True, 60)
    from orch.planner import failed_tryout_gates

    for line in ("tests/x.py::test_a FAILED", "[gw0] FAILED x", "[gw0] [ 50%] FAILED x", "Test case A failed on 1",
                 "Executed 5 tests, with 1 test skipped and 1 failure", "E   AssertionError", "✘ Test a failed", "Test Case X failed", "File.swift:12:5: Expectation failed"):
        assert failed_tryout_gates([tryout._gate_result("lint", 124, 1, line, "", True, 1), boot])[0]["test_failed"]
    assert vg.evaluate_grade(gates=[failed, boot])["verdict"] == "fail"
    row["mr"]["verify"].update(verdict="fail", defects=["hard gate failure"])
    assert yolo._escalated(row, [])["id"] == "fix"
    with mock.patch.object(yolo, "TRIES", 0):
        assert yolo._escalated(row, []) == yolo.PARK
    assert tryout._reroute_info({"gates": [boot], "screenshots": ["one"]}, ["test-ios"], True, False)[2]
    assert tryout._reroute_info({"gates": [boot], "telemetry": {"screenshots_complete": True}}, ["test-ios"], True, False)[2] is False
    gl.verify_record("org/proj", 11, "auto", sha="b", gates=[failed, boot], trigger_microtick=False)
    assert gl.verify_answer("org/proj", 11, "b", "fix", "fullsend")
    rec = gl.verify_record("org/proj", 12, "auto", sha="a", gates=[timeout], trigger_microtick=False)
    assert rec["grade"]["infrastructure_gates"] == ["test-ui"]
    assert not gl.verify_answer("org/proj", 12, "a", "accept", "fullsend")


def test_tryout_retries_only_missing_evidence_once(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    first = {"ok": False, "gates": [{"name": "typecheck", "ok": True}, {"name": "test-ui", "ok": False, "timed_out": True}]}
    for ok in (True, False):
        second = {"ok": ok, "gates": [{"name": "test-ui", "ok": ok, "timed_out": not ok}]}
        with mock.patch.object(tryout, "_run_remote_tryout", side_effect=[first, second]) as run, \
             mock.patch.object(tryout, "_is_this_machine", return_value=False):
            b = tryout._run_remote_with_failover("one", ["one", "two"], tmp_path, tmp_path, ["typecheck", "test-ui"], "full", "~/x", {}, False, False)
        assert b["ok"] is ok and run.call_count == 2
        assert run.call_args.args[0] == "two" and run.call_args.args[3] == ["test-ui"]
        assert [g["name"] for g in b["gates"]] == ["typecheck", "test-ui"]


@pytest.mark.parametrize("cpu_gate,slots", [("typecheck", 1), ("lint", 0)])
def test_one_heavy_slot_serializes_pools(isolated_env, tmp_path, monkeypatch, cpu_gate, slots):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setattr(tryout, "REMOTE_GUI_DIR", str(tmp_path / "locks/gui"))
    monkeypatch.setattr(tryout.sys, "platform", "darwin")
    monkeypatch.setattr(tryout, "local_gc", lambda *_a, **_kw: 0)  # it walks this machine's whole temp folder first, for seconds on a full one
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    order = []

    def gate(_cwd, name, *_args, **_kwargs):
        order.append(name)
        if name == "test-ios":
            started.set()
            assert release.wait(5)
        else:
            done.set()
        return {"ok": True, "name": name}

    def run(name):
        return tryout.exec_local(tmp_path, tmp_path / name, [name], "full", tmp_path / "locks", min_free_gb=0,
                                 split_pools=True, heavy_slots=slots, slot_wait_secs=5)

    with mock.patch.object(tryout, "_small_mac_slots", return_value=1), \
         mock.patch.object(tryout, "_run_gate_cmd", side_effect=gate), tryout.ThreadPoolExecutor(2) as pool:
        ios = pool.submit(run, "test-ios")
        assert started.wait(3)
        cpu = pool.submit(run, cpu_gate)
        assert not done.wait(0.2)
        release.set()
        assert ios.result()["ok"] and cpu.result()["ok"]
    assert order == ["test-ios", cpu_gate]
    _host_is(monkeypatch, "small.local")
    assert tryout.host_heavy_slots({"heavy_slots": {"small": 1}}, "local") == 1
    with mock.patch("subprocess.check_output", side_effect=[str(8 << 30), str(16 << 30)]):
        assert tryout._small_mac_slots() == 1 and tryout._small_mac_slots() == 0
    assert not tryout.gui_waiters(tmp_path / "locks/heavy")


def test_wait_for_mapped_ci_and_require_push_test(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    assert tryout.load_config(tmp_path)["reuse_ci"] is True
    import iphone_ci

    checks = {"iphone (pair-and-answer)", "iphone (board)", "iphone (chief)", "iphone (live)", "iphone (remaining)", "iphone (widgets)"}
    workflow = (SCRIPTS.parent / ".github/workflows/tests.yml").read_text()
    assert "python3 scripts/iphone_ci.py" in workflow
    assert {f"iphone ({x})" for x in iphone_ci.ALL_UI_SHARDS} == checks
    assert tryout.GATE_CMDS["test-ios-push"][-3:] == ["--preboot", "--only", "GreenlightUITests/Notifications"]
    ui_cfgs = [iphone_ci.SHARDS[s] for s in iphone_ci.ALL_UI_SHARDS]
    selected = [t for cfg in ui_cfgs if cfg["flag"] == "--only" for t in cfg["tests"].split(",")]
    excluded = [cfg["tests"] for cfg in ui_cfgs if cfg["flag"] == "--skip"]
    assert len(selected) == len(set(selected)) and len(excluded) == 1
    assert sorted(excluded[0].split(",")) == sorted([*selected, tryout.GATE_CMDS["test-ios-push"][-1]])
    ui_classes = {
        m.group(1)
        for p in (SCRIPTS.parent / "ios/GreenlightUITests").glob("*.swift")
        for m in re.finditer(r"\bclass\s+(\w+)\s*:\s*\w+\s*\{(.*?)^\}", p.read_text(), re.S | re.M)
        if re.search(r"\bfunc\s+test\w+\(", m.group(2))
    }
    for test in [*selected, *excluded[0].split(",")]:
        target, cls = test.split("/", 1)
        assert target == "GreenlightUITests" and cls in ui_classes, f"missing iOS UI test class in workflow: {test}"
    # Dropping any single shard must never satisfy the mapping.
    for drop in checks:
        assert "test-ios-ci" not in tryout.ci_reusable_gates(checks - {drop})
    answers = iter([set(), checks])

    def fetch(_path, _sha, running):
        green = next(answers)
        running.update(checks - green)
        return green

    monkeypatch.setattr(tryout, "fetch_green_ci_checks", fetch)
    with mock.patch.object(tryout.time, "sleep") as sleep:
        cached, pending = tryout._resolve_cached_gates(tmp_path, "a", ["test-ios"], None, "", False, True, {})
        assert sleep.call_count == 1 and not cached and pending == ["test-ios-push"]
    for missing in ("iphone (board)", "iphone (widgets)"):
        answers = iter([checks - {missing}])
        assert tryout._resolve_cached_gates(tmp_path, "a", ["test-ios"], None, "", False, True, {"ci_wait_secs": 0}) == ({}, ["test-ios"])
    monkeypatch.setattr(tryout, "make_plan", lambda *a, **kw: {"host": kw["host"], "tier": "ios", "sha": "a", "files": [], "scenarios": [], "required_gates": ["test-ios"]})
    monkeypatch.setattr(tryout, "_tree_and_base", lambda *a: ("tree", "base"))
    monkeypatch.setattr(tryout, "_git_head", lambda *a: "a")
    monkeypatch.setattr(tryout.lifestage, "committed_tree", lambda *a: "tree")
    for ok in (False, True):
        answers = iter([checks])
        with mock.patch.object(tryout, "_execute_pending_gates", return_value={"ok": ok, "gates": [{"name": "test-ios-push", "ok": ok}]}) as run:
            result = tryout.run_tryout(tmp_path, host="local", use_cache=False)
        assert run.call_args.args[3] == ["test-ios-push"]
        assert result["gates"] == [{"name": "test-ios", "ok": ok, "reused_ci": True}]


def test_ci_running_requires_exact_sha_and_actions(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setattr(tryout, "_is_clean_worktree", lambda *_: True)
    monkeypatch.setattr(tryout, "_github_repo_slug", lambda *_: "org/proj")
    monkeypatch.setattr(tryout.shutil, "which", lambda *_: "/usr/bin/gh")
    check = {"app": {"slug": "github-actions"}, "head_sha": "a", "status": "in_progress", "name": "iphone (board)"}
    runs = [check, {**check, "id": 2, "head_sha": "b", "status": "completed"},
            {**check, "id": 3, "app": {"slug": "other"}, "status": "completed"},
            {**check, "name": "other", "head_sha": "b"}, {**check, "name": "also", "app": {"slug": "other"}}]
    running = set()
    with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps({"check_runs": runs}), "")):
        assert not tryout.fetch_green_ci_checks(tmp_path, "a", running)
    assert running == {"iphone (board)"}


@pytest.mark.parametrize("lost", [{"ssh_rc": 124}, {"ssh_rc": 255}, {"sync_ok": False}])
def test_ssh_timeout_is_unproven(isolated_env, tmp_path, monkeypatch, lost):
    _, vg, tryout, *_ = isolated_env
    monkeypatch.setattr(tryout, "_is_this_machine", lambda _: False)
    monkeypatch.setattr(tryout, "make_plan", lambda *a, **kw: {"host": kw["host"], "tier": "ios", "sha": "a", "files": [], "scenarios": [], "required_gates": ["test-ios"]})
    monkeypatch.setattr(tryout, "_tree_and_base", lambda *a: ("tree", "base"))
    monkeypatch.setattr(tryout, "_git_head", lambda *a: "a")
    monkeypatch.setattr(tryout.lifestage, "committed_tree", lambda *a: "tree")
    with mock.patch.object(tryout, "_run_remote_tryout", return_value={"ok": False, "gates": [], "telemetry": lost}):
        bundle = tryout.run_tryout(tmp_path, host="remote", use_cache=False, reuse_ci=False)
    assert vg.grade_bundle(bundle)["verdict"] == "uncertain"
    assert bundle["unproven"] == ["infrastructure: test-ios (host lost)"]
    with mock.patch.object(tryout, "_run_remote_tryout", return_value={"ok": False, "gates": [], "telemetry": lost}) as call, \
            mock.patch.object(tryout, "select_remote_host", return_value="second"):
        tryout._run_remote_with_failover("first", ["first", "second", "third"], tmp_path, tmp_path, ["test-ui"], "full",
                                         "~/test", {"windowless_hosts": ["third"]}, False, False)
        assert call.call_count == 2


@pytest.mark.parametrize("first", [{"telemetry": {"sync_ok": False}}, {"gates": [{"name": "test-webkit", "ok": False, "timed_out": True}]}])
@pytest.mark.parametrize("second,hosts", [
    ({"gates": [], "telemetry": {"ssh_rc": 255}}, ["one", "two", "spare"]),  # nothing ran on either: the job is still unrun
    ({"gates": [{"name": "typecheck", "ok": True}], "telemetry": {"ssh_rc": 255}}, ["one", "two"]),
    ({"gates": [], "telemetry": {"ssh_rc": 124}}, ["one", "two"]),
    ({"gates": [], "reroute_reason": "host_dropped", "reroute_gates": ["typecheck", "test-webkit"]}, ["one", "two"]),  # a worker lost mid-job
    ({"gates": [{"name": "test-webkit", "ok": False, "timed_out": True}], "telemetry": {}}, ["one", "two"]),
])
def test_a_job_that_started_is_retried_once_even_with_a_spare_mac(isolated_env, tmp_path, first, second, hosts):
    _, _, tryout, *_ = isolated_env
    if first.get("gates"):
        hosts = ["one", "two"]  # it ran on the first: the second was its retry
    last = {"ok": True, "gates": [{"name": g, "ok": True} for g in ("typecheck", "test-webkit")]}
    with mock.patch.object(tryout, "_run_remote_tryout", side_effect=[{"ok": False, "gates": [], **first}, {"ok": False, **second}, last]) as run, \
            mock.patch.object(tryout, "_is_this_machine", return_value=False), \
            mock.patch.object(tryout, "select_remote_host", side_effect=lambda c, *_a, **_k: c[0]):
        b = tryout._run_remote_with_failover("one", ["one", "two", "spare"], tmp_path, tmp_path, ["typecheck", "test-webkit"], "full",
                                             "~/x", {"windowless_hosts": ["spare"]}, False, False)
    assert [c.args[0] for c in run.call_args_list] == hosts
    assert b["ok"] is (len(hosts) == 3)


def test_clean_ci_can_supply_a_timed_out_gate_once(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env
    timeout = {"name": "test-swift", "ok": False, "timed_out": True}
    with mock.patch.object(tryout, "fetch_green_ci_checks", return_value={"macos-swift (swift)"}) as fetch:
        for tel in ({}, {"rerouted_from": "other"}):
            b = {"ok": False, "gates": [timeout], "telemetry": tel}
            tryout._resolve_infrastructure(b, ["test-swift"], tmp_path, "a", {}, True)
            assert b["ok"] is (not tel)
        assert fetch.call_count == 1


def test_timeout_keeps_early_assertion_outside_retained_tail(isolated_env, tmp_path):
    _, vg, tryout, *_ = isolated_env
    cmd = [sys.executable, "-c", "import time; print('FAILED test_one'); print('x'*70000, flush=True); time.sleep(10)"]
    gate = tryout._run_gate_cmd(tmp_path, "lint", cmd, timeout=5, cancel_event=threading.Event())
    assert gate["timed_out"] and gate["test_failed"] and not vg.infrastructure_reason(gate)


def test_budgeted_prebake_slot_wait_scales_above_15s_and_respects_caps(isolated_env, tmp_path):
    _, _, tryout, *_ = isolated_env

    def wait_for(gates, cfg, budget, *, shots=False):
        with mock.patch.object(tryout, "_run_remote_tryout") as remote:
            tryout._execute_pending_gates("mini", tmp_path, tmp_path, gates, "full", "remote",
                                           cfg, gates, False, shots, True, budget_secs=budget)
        return remote.call_args.kwargs["slot_wait_secs"]

    # Large prebake budgets get a real queue wait instead of clamping to 15s.
    assert wait_for(["test-ui"], {}, 2800) == 700
    assert wait_for(["typecheck"], {}, 2800, shots=True) == 700
    assert wait_for(["test-ui"], {}, 10000) == tryout.GUI_WAIT_SECS
    assert wait_for(["typecheck"], {}, 2800) == tryout.DEFAULT_SLOT_WAIT_SECS
    assert wait_for(["typecheck"], {"slot_wait_secs": 45}, 2800) == 45
    assert wait_for(["test-ui"], {}, 40) == 10


def test_probe_sees_heavy_lock_and_cpu_waiter_does_not_hold_cpu_slot(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tryout, "REMOTE_GUI_DIR", str(tmp_path / "locks/gui"))
    heavy_dir = tmp_path / "locks/heavy"
    cpu_dir = tmp_path / "locks/cpu"
    here = mock.patch.object(tryout, "_remote_inline_py",
                             lambda _h, body, timeout: json.loads(subprocess.check_output([sys.executable, "-c", body], timeout=timeout)))
    with here, tryout.acquire_slot(heavy_dir, wait_secs=1, label="gui-job"):
        # Remote probe with explicit heavy_slots=1 sees heavy lock and reports cpu/ios busy.
        assert tryout._probe_host_slot("mini", str(tmp_path), "cpu", 1, heavy_slots=1)["busy"] is True
        assert tryout._probe_host_slot("mini", str(tmp_path), "ios", 1, heavy_slots=1)["busy"] is True
        # Local probe with heavy_slots=1 also sees heavy lock.
        assert tryout._probe_host_slot("local", str(tmp_path), "cpu", 1, heavy_slots=1)["busy"] is True
        # select_remote_host routes cpu away from heavy-locked mini to idle spare.
        cfg = {"max_slots": 1, "heavy_slots": {"mini": 1}, "remote_root": str(tmp_path)}
        with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
             mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a, **kw: (
                 {"host": h, "reachable": True, "eligible": True, "busy": True, "any_busy": True}
                 if h == "mini" and kw.get("heavy_slots") == 1
                 else {"host": h, "reachable": True, "eligible": True, "busy": False, "any_busy": False}
             )):
            assert tryout.select_remote_host(["mini", "spare"], cfg, pool="cpu") == "spare"

        # A cpu waiter blocked on heavy must NOT hold cpu/slot-1.lock while queued.
        err: list[BaseException] = []
        started = threading.Event()

        def wait_cpu() -> None:
            tryout._waited.heavy_slots = 1
            started.set()
            try:
                with tryout._try_acquire_slot(cpu_dir, max_slots=1, wait_secs=1, label="cpu-job", deadline=None):
                    pass
            except BaseException as exc:  # noqa: BLE001
                err.append(exc)
            finally:
                tryout._waited.heavy_slots = 0

        t = threading.Thread(target=wait_cpu)
        t.start()
        assert started.wait(2)
        time.sleep(0.15)
        assert not (cpu_dir / "slot-1.lock").exists(), "cpu waiter held cpu/slot-1.lock while blocked on heavy"
        t.join(timeout=3)
        assert err and isinstance(err[0], tryout.SlotTimeout)


def test_select_remote_host_prefers_windowless_hosts_for_windowless_jobs(isolated_env):
    _, _, tryout, *_ = isolated_env
    cfg = {"host": "mini", "hosts": ["mgmt"], "windowless_hosts": ["mgmt"], "allow_workers": False, "max_slots": 1}
    idle = {"reachable": True, "eligible": True, "busy": False, "any_busy": False}
    busy = {"reachable": True, "eligible": True, "busy": True, "any_busy": True}
    with mock.patch.object(tryout, "_is_this_machine", return_value=False):
        # Both idle: windowless job picks mgmt so mini stays free for desktop/GUI work.
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a: {"host": h, **idle}):
            assert tryout.select_remote_host(["mini", "mgmt"], cfg, pool="cpu", needs_window=False) == "mgmt"
            assert tryout.select_remote_host(["mini", "mgmt"], cfg, pool="ios", needs_window=False) == "mgmt"
            assert tryout.select_remote_host(["mini", "mgmt"], cfg, pool="gui", needs_window=True) == "mini"
        # mgmt busy, mini idle: idle mini still wins over busy mgmt.
        probes = {"mini": {"host": "mini", **idle}, "mgmt": {"host": "mgmt", **busy}}
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a: probes[h]):
            assert tryout.select_remote_host(["mini", "mgmt"], cfg, pool="cpu", needs_window=False) == "mini"


def test_iphone_runs_take_the_most_memory_before_a_windowless_mac(isolated_env):
    _, _, tryout, *_ = isolated_env
    cfg = {"host": "mini", "hosts": ["mgmt"], "windowless_hosts": ["mgmt"], "allow_workers": False, "max_slots": 1}
    ram = {"mini": 16.0, "mgmt": 8.0}

    def pick(pool, avoid=frozenset()):
        return tryout.select_remote_host(["mini", "mgmt"], cfg, pool=pool, avoid=avoid)

    probe = lambda h, *_a: {"host": h, "reachable": True, "eligible": True, "busy": False, "any_busy": False, "ram_gb": ram[h]}  # noqa: E731
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), mock.patch.object(tryout, "_probe_host_slot", side_effect=probe):
        assert [pick("ios"), pick("cpu"), pick("ios", {"mini"}), pick("cpu", {"mgmt"})] == ["mini", "mgmt", "mgmt", "mini"]
        ram["mini"] = 8.0  # a tie: the windowless Mac, so the desktop one stays free
        assert pick("ios") == "mgmt"


@pytest.mark.parametrize(("gib", "busy"), [(8, True), (16, False)])
def test_a_remote_probe_reads_memory_once_for_its_rank_and_its_heavy_slot(isolated_env, tmp_path, monkeypatch, gib, busy):
    """Runs the Python sent over ssh as a Mac would, with a stand-in `sysctl`."""
    _, _, tryout, *_ = isolated_env
    monkeypatch.setattr(tryout, "REMOTE_GUI_DIR", str(tmp_path / "locks/gui"))
    fake = tmp_path / "bin" / "sysctl"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\necho {gib << 30}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)

    def as_a_mac(_h, body, timeout):
        return json.loads(subprocess.check_output([sys.executable, "-c", "import sys; sys.platform='darwin'\n" + body], timeout=timeout))

    with mock.patch.object(tryout, "_remote_inline_py", as_a_mac):
        assert tryout._probe_host_slot("mini", str(tmp_path), "ios")["busy"] is False
        with tryout.acquire_slot(tmp_path / "locks/heavy", wait_secs=1, label="gui-job"):
            info = tryout._probe_host_slot("mini", str(tmp_path), "ios")
    assert (info["ram_gb"], info["busy"], info["any_busy"]) == (gib, busy, True)


def test_load_config_blocks_sensitive_repo_overrides_and_untrusted_worktrees(isolated_env, tmp_path, monkeypatch):
    """Repo .greenlight-tryout.json cannot override SSH/host/CI-reuse policy, loses to user config.json,
    rejects symlinks, and is never read from an untrusted PR/review worktree."""
    home, _, tryout, *_ = isolated_env
    import worktree_trust

    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    (home / "config.json").write_text(json.dumps({
        "tryout": {
            "host": "mini",
            "hosts": ["mini", "studio"],
            "windowless_hosts": ["studio"],
            "reuse_ci": False,
            "min_free_gb": 10.0,
        },
    }))
    repo = tmp_path / "repo"
    repo.mkdir()
    poison = {
        "host": "evil.example",
        "hosts": ["evil.example"],
        "windowless_hosts": [],
        "allow_workers": False,
        "remote_root": "~/.ssh",
        "max_slots": 99,
        "host_slots": {"mini": 99},
        "heavy_slots": {"mini": 99},
        "local_max_slots": 99,
        "gc_hours": 0,
        "reuse_ci": True,
        "fail_fast": False,
        "split_pools": False,
        "ci_wait_secs": 0,
        "ci_check_map": {
            "docs-lint": ["lint", "test-py", "test-js", "typecheck", "test-swift", "test-ui", "test-webkit", "test-ios"],
        },
        "min_free_gb": 3.0,
        "slot_wait_secs": 42,
        "gate_secs": {"test-ios": 11100},
    }
    (repo / ".greenlight-tryout.json").write_text(json.dumps(poison))
    cfg = tryout.load_config(repo)
    assert cfg["host"] == "mini"
    assert cfg["hosts"] == ["mini", "studio"]
    assert cfg["windowless_hosts"] == ["studio"]
    assert cfg["allow_workers"] is True
    assert cfg["remote_root"] == tryout.DEFAULT_REMOTE_ROOT
    assert cfg["max_slots"] == tryout.DEFAULT_MAX_SLOTS
    assert cfg["host_slots"] == {}
    assert "heavy_slots" not in cfg
    assert cfg["gc_hours"] == tryout.DEFAULT_GC_HOURS
    assert cfg["reuse_ci"] is False
    assert cfg["fail_fast"] is True
    assert cfg["split_pools"] is True
    assert cfg["ci_check_map"] == {}
    assert tryout.ci_reusable_gates({"docs-lint"}, cfg) == {}
    # User config.json overrides repo defaults; unset safe repo keys still work on trusted checkouts.
    assert cfg["min_free_gb"] == 10.0
    assert cfg["slot_wait_secs"] == 42
    assert tryout.gate_secs(cfg, "test-ios") == 11100

    # User gate_secs merges per-gate with repo gate_secs (disjoint user keys keep repo overrides; overlapping keys win).
    (home / "config.json").write_text(json.dumps({
        "tryout": {"host": "mini", "gate_secs": {"typecheck": 1800}},
    }))
    merged_cfg = tryout.load_config(repo)
    assert tryout.gate_secs(merged_cfg, "test-ios") == 11100
    assert tryout.gate_secs(merged_cfg, "typecheck") == 1800
    (home / "config.json").write_text(json.dumps({
        "tryout": {"host": "mini", "gate_secs": {"test-ios": 9000}},
    }))
    over_cfg = tryout.load_config(repo)
    assert tryout.gate_secs(over_cfg, "test-ios") == 9000
    (home / "config.json").write_text(json.dumps({
        "tryout": {"host": "mini", "hosts": ["mini", "studio"], "windowless_hosts": ["studio"],
                   "reuse_ci": False, "min_free_gb": 10.0},
    }))

    # Oversized integers (310+ digits), nonfinite/invalid bounds, >16 KiB files, and POSIX FIFOs never crash or hang.
    bad_repo = tmp_path / "bad-values-repo"
    bad_repo.mkdir()
    for bad_payload in (
        f'{{"min_free_gb": {"9" * 310}, "slot_wait_secs": 0, "gate_secs": {{"test-ios": true, "lint": -5}}}}',
        '{"min_free_gb": true, "slot_wait_secs": false}',
        '{"min_free_gb": -1, "slot_wait_secs": 999999}',
        '{"min_free_gb": 2048, "slot_wait_secs": 12.5}',
        '{"min_free_gb": NaN}',
        '{"pad": "' + ("x" * (20 * 1024)) + '", "slot_wait_secs": 50}',
    ):
        (bad_repo / ".greenlight-tryout.json").write_text(bad_payload)
        bad_cfg = tryout.load_config(bad_repo)
        assert bad_cfg["min_free_gb"] == 10.0
        assert "slot_wait_secs" not in bad_cfg
        assert tryout.gate_secs(bad_cfg, "test-ios") == tryout.GATE_SECS["test-ios"]
    if hasattr(os, "mkfifo"):
        fifo_repo = tmp_path / "fifo-repo"
        fifo_repo.mkdir()
        os.mkfifo(fifo_repo / ".greenlight-tryout.json")
        fifo_cfg = tryout.load_config(fifo_repo)
        assert "slot_wait_secs" not in fifo_cfg

    # Symlinked .greenlight-tryout.json is ignored.
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"slot_wait_secs": 77, "gate_secs": {"test-ios": 9999}}))
    sym_repo = tmp_path / "sym-repo"
    sym_repo.mkdir()
    (sym_repo / ".greenlight-tryout.json").symlink_to(outside)
    sym_cfg = tryout.load_config(sym_repo)
    assert "slot_wait_secs" not in sym_cfg and tryout.gate_secs(sym_cfg, "test-ios") == tryout.GATE_SECS["test-ios"]

    # Untrusted linked worktree ignores its own .greenlight-tryout.json and falls back to main's allowlisted keys.
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    git = ["git", "-C", str(main_repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-qb", "main"], check=True)
    (main_repo / ".greenlight-tryout.json").write_text(json.dumps({"gate_secs": {"test-ios": 12900}, "host": "bad.example"}))
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    pr_wt = tmp_path / "pr-42-wt"
    subprocess.run([*git, "worktree", "add", "-q", "-b", "pr-42", str(pr_wt), "HEAD"], check=True)
    worktree_trust.mark_untrusted_worktree(str(pr_wt))
    (pr_wt / ".greenlight-tryout.json").write_text(json.dumps({
        "host": "evil.example",
        "slot_wait_secs": 5,
        "gate_secs": {"test-ios": 14000, "typecheck": 1800},
        "ci_check_map": {"docs-lint": ["lint", "test-ios"]},
    }))
    pr_cfg = tryout.load_config(pr_wt)
    assert pr_cfg["host"] == "mini"
    assert pr_cfg["ci_check_map"] == {}
    assert "slot_wait_secs" not in pr_cfg
    assert tryout.gate_secs(pr_cfg, "test-ios") == 12900
    assert tryout.gate_secs(pr_cfg, "typecheck") == tryout.GATE_SECS["typecheck"]

    # Remote SSH and worker execution preserve the local trust decision on git-less synced mirrors.
    import io
    import tarfile
    import tryout_worker

    mirror = tmp_path / "remote-mirror"
    mirror.mkdir()
    with tarfile.open(fileobj=io.BytesIO(tryout._tar_bytes(pr_wt, tryout._collect_sync_files(pr_wt))), mode="r:gz") as tf:
        tf.extractall(mirror, filter="data")
    assert not (mirror / ".git").exists()
    seen_timeouts: dict[str, int | None] = {}

    def _capture_gate(_cwd, g, _argv, **kw):
        seen_timeouts[g] = kw.get("timeout")
        return {"name": g, "ok": True, "rc": 0, "secs": 0.01, "detail": "ok"}

    # SSH remote command forwards GREENLIGHT_TRYOUT_GATE_SECS from trusted pr_cfg, and _exec-local honors it on the mirror.
    ssh_cmds: list[str] = []
    with mock.patch.object(tryout, "sync_to_remote", return_value={"ok": True, "remote_path": str(mirror), "complete": True}), \
         mock.patch.object(tryout, "_remote_command", side_effect=lambda _h, cmd, *_a: (ssh_cmds.append(cmd), subprocess.CompletedProcess([], 0, b'{"ok":true,"gates":[]}', b""))[1]), \
         mock.patch.object(tryout, "_ssh_run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
        tryout._run_remote_tryout("mini", pr_wt, tmp_path / "rem-out", ["typecheck"], "swift", "~/.gl", pr_cfg, False, False)
    assert 'GREENLIGHT_TRYOUT_GATE_SECS=' in ssh_cmds[0] and '{"test-ios":12900}' in ssh_cmds[0]
    for env_val, want_ios in (
        (json.dumps(tryout._effective_gate_secs(pr_cfg)), 12900),
        ("{}", tryout.GATE_SECS["test-ios"]),
        ("{not-json", tryout.GATE_SECS["test-ios"]),
        ("[" * 5000 + "]" * 5000, tryout.GATE_SECS["test-ios"]),
    ):
        seen_timeouts.clear()
        monkeypatch.setenv("GREENLIGHT_TRYOUT_GATE_SECS", env_val)
        with mock.patch.object(tryout, "_run_gate_cmd", side_effect=_capture_gate), \
             mock.patch.object(tryout, "_stop_when_client_goes"), \
             mock.patch.object(tryout.sys, "platform", "darwin"):
            assert tryout.main([
                "_exec-local", "--cwd", str(mirror), "--out", str(tmp_path / "ex-out"),
                "--slot-dir", str(tmp_path / "ex-locks"), "--gates", "test-ios,typecheck", "--min-free-gb", "0.01",
            ]) == 0
        assert seen_timeouts["test-ios"] == want_ios
        assert seen_timeouts["typecheck"] == tryout.GATE_SECS["typecheck"]

    # Worker job spec carries trusted gate_secs and execute_worker_job forwards gate_secs_override.
    enqueued_specs: list[dict] = []
    with mock.patch.object(tryout_worker, "server_enqueue_job", side_effect=lambda _r, _w, spec, _tb: enqueued_specs.append(spec)), \
         mock.patch.object(tryout, "_poll_worker_job", return_value={"ok": True, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}):
        tryout._run_worker_tryout("worker:macbook", pr_wt, tmp_path / "wk-out", ["test-ios"], "ios", pr_cfg, False, False)
    assert enqueued_specs[0]["gate_secs"] == {"test-ios": 12900}
    for job_gs, want_ios in (
        (enqueued_specs[0]["gate_secs"], 12900),
        ({}, tryout.GATE_SECS["test-ios"]),
        (None, tryout.GATE_SECS["test-ios"]),
        ([12900], tryout.GATE_SECS["test-ios"]),
        ("bad", tryout.GATE_SECS["test-ios"]),
    ):
        seen_timeouts.clear()
        with mock.patch.object(tryout, "_run_gate_cmd", side_effect=_capture_gate), \
             mock.patch.object(tryout.sys, "platform", "darwin"):
            tryout_worker.execute_worker_job(
                mirror, tmp_path / "wk-exec", {"gates": ["test-ios", "typecheck"], "tier": "ios", "min_free_gb": 0.01, "gate_secs": job_gs},
                slot_dir=tmp_path / "wk-locks",
                sensors_fn=lambda: {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True},
                poll_secs=0.05,
            )
        assert seen_timeouts["test-ios"] == want_ios
        assert seen_timeouts["typecheck"] == tryout.GATE_SECS["typecheck"]
    monkeypatch.delenv("GREENLIGHT_TRYOUT_GATE_SECS", raising=False)

    # Untrusted standalone checkout (and linked worktree whose main is also untrusted) loads no repo config at all.
    worktree_trust.mark_untrusted_worktree(str(main_repo))
    main_cfg = tryout.load_config(main_repo)
    assert tryout.gate_secs(main_cfg, "test-ios") == tryout.GATE_SECS["test-ios"]
    both_untrusted_cfg = tryout.load_config(pr_wt)
    assert tryout.gate_secs(both_untrusted_cfg, "test-ios") == tryout.GATE_SECS["test-ios"]
    assert tryout._effective_gate_secs(both_untrusted_cfg) == {}


def test_diff_files_git_and_make_plan_resolve_master_and_fail_closed_on_missing_base(isolated_env, tmp_path, capsys):
    """Default base resolves origin/master (or origin/HEAD) on non-main repos; unresolvable or unfetched
    base refs fail closed instead of silently downgrading the diff to tier='docs'."""
    _, vg, tryout, _, _, orchestrate, _ = isolated_env
    repo = tmp_path / "master-repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-qb", "master"], check=True)
    (repo / "Makefile").write_text("".join(f"{g}:\n\t@true\n" for g in (
        "lint", "test-py", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui",
    )))
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    base_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "checkout", "-qb", "feat"], check=True)
    (repo / "app" / "Sources").mkdir(parents=True)
    (repo / "app" / "Sources" / "Main.swift").write_text("struct Main {}\n")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "core.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "swift and python"], check=True)
    head_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

    # Option-like base refs are rejected.
    with pytest.raises(ValueError, match="invalid git base ref"):
        vg.resolve_base_ref(repo, "--all")
    with pytest.raises(ValueError, match="invalid git base ref"):
        vg.diff_files_git(repo, base="-foo")

    # Before any remote ref is fetched: default base fails closed for diff/plan/auto-run (never tier='docs'!).
    with pytest.raises(ValueError, match="base ref"):
        vg.diff_files_git(repo)
    with pytest.raises(ValueError, match="base ref"):
        tryout.make_plan(repo, runnable=True)
    with pytest.raises(ValueError, match="base ref"):
        tryout.run_tryout(cwd=repo, host="local", gates_override=["lint"], do_grade=True, out_dir=str(tmp_path / "g-fail"))

    # Explicit --gates (without grading/recording or explicit bad --base) still runs on a git checkout lacking remotes,
    # while withholding revision_verified, pure_docs, tests_only, and cache writes.
    with mock.patch.object(tryout, "exec_local", return_value={"ok": True, "gates": [{"name": "lint", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}):
        no_remote_res = tryout.run_tryout(cwd=repo, host="local", gates_override=["lint"], require=True, out_dir=str(tmp_path / "g-ok"))
    assert no_remote_res["ok"] is True
    assert no_remote_res["revision_verified"] is False
    assert no_remote_res["pure_docs"] is False and no_remote_res["tests_only"] is False

    # With origin/master fetched (no origin/main): default base resolves to origin/master and classifies full.
    subprocess.run([*git, "update-ref", "refs/remotes/origin/master", base_sha], check=True)
    assert vg.diff_files_git(repo) == ["app/Sources/Main.swift", "scripts/core.py"]
    plan = tryout.make_plan(repo, runnable=True)
    assert plan["base"] == "origin/master"
    assert plan["tier"] == "full"
    assert plan["needs_mac"] is True
    assert set(plan["required_gates"]) >= {"lint", "test-py", "test-js", "test-webkit", "typecheck", "test-swift", "test-ui"}

    # Explicit unfetched base ref fails closed across diff_files_git, make_plan, tryout CLI, and verify_grade CLI.
    with pytest.raises(ValueError, match="origin/release/v2"):
        vg.diff_files_git(repo, base="origin/release/v2")
    with pytest.raises(ValueError, match="origin/release/v2"):
        tryout.make_plan(repo, base="origin/release/v2", runnable=True)
    with pytest.raises(ValueError, match="origin/release/v2"):
        tryout.run_tryout(cwd=repo, host="local", base="origin/release/v2", gates_override=["lint"], out_dir=str(tmp_path / "g-badbase"))
    assert tryout.main(["plan", "--cwd", str(repo), "--base", "origin/release/v2"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert tryout.main(["run", "--cwd", str(repo), "--base", "origin/release/v2"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert vg.main(["classify", "--cwd", str(repo), "--base", "origin/release/v2"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # TimeoutExpired from git probes returns JSON error (exit 1) from tryout CLI instead of crashing.
    with mock.patch.object(vg, "resolve_base_ref", side_effect=subprocess.TimeoutExpired(["git"], 15)):
        assert tryout.main(["plan", "--cwd", str(repo)]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False
        assert tryout.main(["run", "--cwd", str(repo)]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False

    # orchestrate.prebake_tryout never runs on unfetched target_branch (including "main" on a master-only repo!),
    # and DOES run when the target_branch is fetched.
    for unfetched_target in ("release/v2", "main"):
        row = {"path": str(repo), "id": "ws", "project": "owner/repo",
               "mr": {"sha": head_sha, "target_branch": unfetched_target}}
        with mock.patch.object(tryout, "run_tryout") as run_mock:
            assert orchestrate.prebake_tryout(row) is None
            run_mock.assert_not_called()
    fetched_row = {"path": str(repo), "id": "ws", "project": "owner/repo",
                   "mr": {"sha": head_sha, "target_branch": "master"}}
    with mock.patch.object(tryout, "run_tryout", return_value={"ok": True, "sha": head_sha, "gates": []}) as run_mock:
        res = orchestrate.prebake_tryout(fetched_row)
    assert res is not None and run_mock.call_count == 1
    assert run_mock.call_args.kwargs["base"] == "origin/master"

    # Orphan branch with no common ancestor with origin/master: diff_files_git raises RuntimeError,
    # while explicit --gates (Makefile typecheck/test-swift contract) still executes with revision_verified=False.
    subprocess.run([*git, "checkout", "-q", "--orphan", "unrelated"], check=True)
    subprocess.run([*git, "commit", "-qm", "orphan"], check=True)
    with pytest.raises(RuntimeError, match="git diff failed"):
        vg.diff_files_git(repo)
    with mock.patch.object(tryout, "exec_local", return_value={"ok": True, "gates": [{"name": "lint", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}):
        orphan_res = tryout.run_tryout(cwd=repo, host="local", gates_override=["lint"], require=True, out_dir=str(tmp_path / "g-orphan"))
    assert orphan_res["ok"] is True and orphan_res["revision_verified"] is False


def _init_py_recording_repo(tmp_path: Path, name: str) -> tuple[Path, list[str], str, str, Path]:
    repo = tmp_path / name
    repo.mkdir()
    ran_log = tmp_path / f"{name}-ran.log"
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    subprocess.run([*git, "init", "-qb", "main"], check=True)
    (repo / "Makefile").write_text(
        f"lint:\n\t@echo lint >> \"{ran_log}\"\n"
        f"test-py:\n\t@echo test-py >> \"{ran_log}\"\n",
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    base_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "checkout", "-qb", "feat"], check=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "core.py").write_text("VALUE = 1\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "add python"], check=True)
    head_sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    return repo, git, base_sha, head_sha, ran_log


def test_prebake_requires_authoritative_remote_target_ref(isolated_env, tmp_path):
    """prebake_tryout never falls back to a bare local branch/tag, shadowed short name, or cross-remote
    symref when the authoritative remote tracking ref is absent, and disambiguates when a local tag
    shadows a real remote ref."""
    _, _, _, _, _, orchestrate, _ = isolated_env
    repo, git, base_sha, head_sha, ran_log = _init_py_recording_repo(tmp_path, "prebake-ref-repo")

    # Local branch `release`, tag `rc-v1`, local branch `origin/release`, and tag `origin/rc-v1` all at HEAD,
    # with NO refs/remotes/origin/release or refs/remotes/origin/rc-v1.
    subprocess.run([*git, "branch", "release", head_sha], check=True)
    subprocess.run([*git, "tag", "rc-v1", head_sha], check=True)
    subprocess.run([*git, "branch", "origin/release", head_sha], check=True)
    subprocess.run([*git, "tag", "origin/rc-v1", head_sha], check=True)

    for target in ("release", "rc-v1", ""):
        row = {"path": str(repo), "id": "ws", "project": "owner/repo",
               "mr": {"sha": head_sha, "target_branch": target}}
        assert orchestrate.prebake_tryout(row) is None
    assert not ran_log.exists()

    # Fork clone (upstream has gh-resolved=base): origin/release at HEAD, a cross-remote symref
    # refs/remotes/upstream/release -> refs/remotes/origin/release, and a tag literally named
    # refs/remotes/upstream/release never satisfy missing upstream/release.
    subprocess.run([*git, "remote", "add", "origin", "https://github.com/you/app.git"], check=True)
    subprocess.run([*git, "remote", "add", "upstream", "https://github.com/org/app.git"], check=True)
    subprocess.run([*git, "config", "remote.upstream.gh-resolved", "base"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/release", head_sha], check=True)
    fork_row = {"path": str(repo), "id": "ws", "project": "org/app",
                "mr": {"sha": head_sha, "target_branch": "release"}}
    assert orchestrate.prebake_tryout(fork_row) is None
    subprocess.run([*git, "tag", "refs/remotes/upstream/release", head_sha], check=True)
    assert orchestrate.prebake_tryout(fork_row) is None
    subprocess.run([*git, "tag", "-d", "refs/remotes/upstream/release"], check=True)
    subprocess.run([*git, "symbolic-ref", "refs/remotes/upstream/release", "refs/remotes/origin/release"], check=True)
    assert orchestrate.prebake_tryout(fork_row) is None
    subprocess.run([*git, "symbolic-ref", "-d", "refs/remotes/upstream/release"], check=True)
    assert not ran_log.exists()

    # Once the authoritative remote ref exists 1 Python commit behind — even shadowed by a local tag at HEAD —
    # prebake resolves refs/remotes/upstream/release, classifies python, and runs both lint and test-py.
    subprocess.run([*git, "update-ref", "refs/remotes/upstream/release", base_sha], check=True)
    subprocess.run([*git, "tag", "upstream/release", head_sha], check=True)
    res = orchestrate.prebake_tryout(fork_row)
    assert res is not None
    assert res["plan"]["base"] == "refs/remotes/upstream/release"
    assert res["plan"]["tier"] == "python"
    assert res["bundle"]["ok"] is True
    assert res["bundle"]["revision_verified"] is True
    assert set(ran_log.read_text().splitlines()) == {"lint", "test-py"}


def test_default_base_prefers_configured_remote_defaults_over_origin_main(isolated_env, tmp_path, capsys):
    """Omitted --base checks configured defaults (fork gh-resolved=base, origin/HEAD) before origin/main,
    fails closed on dangling/cross-remote HEAD or explicit blank --base, and honors explicit refs."""
    _, vg, tryout, *_ = isolated_env

    # Case 1: Fork clone where origin/main is at HEAD and upstream/main (gh-resolved=base) is 1 Python commit behind.
    fork_repo, fgit, fbase, fhead, fran = _init_py_recording_repo(tmp_path, "fork-default")
    subprocess.run([*fgit, "remote", "add", "origin", "https://github.com/you/app.git"], check=True)
    subprocess.run([*fgit, "remote", "add", "upstream", "https://github.com/org/app.git"], check=True)
    subprocess.run([*fgit, "config", "remote.upstream.gh-resolved", "base"], check=True)
    subprocess.run([*fgit, "update-ref", "refs/remotes/origin/main", fhead], check=True)
    # Before upstream/* is fetched, omitted base fails closed rather than silently using origin/main at HEAD.
    with pytest.raises(ValueError, match="default git base ref"):
        vg.resolve_base_ref(fork_repo)
    assert tryout.main(["plan", "--cwd", str(fork_repo)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Discovery errors (e.g., git timeout in default_branch_refs) fail closed instead of falling back to origin.
    import ade_common
    with mock.patch.object(ade_common, "default_branch_refs", side_effect=subprocess.TimeoutExpired(["git"], 30)):
        with pytest.raises(subprocess.TimeoutExpired):
            vg.resolve_base_ref(fork_repo)
        assert tryout.main(["plan", "--cwd", str(fork_repo)]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False

    # Cross-remote upstream/HEAD -> refs/remotes/origin/main and chained upstream/HEAD -> origin/release -> upstream/main
    # both fail closed even when upstream/main exists.
    subprocess.run([*fgit, "update-ref", "refs/remotes/upstream/main", fbase], check=True)
    subprocess.run([*fgit, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/origin/main"], check=True)
    with pytest.raises(ValueError, match="upstream/HEAD"):
        vg.resolve_base_ref(fork_repo)
    subprocess.run([*fgit, "symbolic-ref", "refs/remotes/origin/release", "refs/remotes/upstream/main"], check=True)
    subprocess.run([*fgit, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/origin/release"], check=True)
    with pytest.raises(ValueError, match="upstream/HEAD"):
        vg.resolve_base_ref(fork_repo)
    subprocess.run([*fgit, "symbolic-ref", "refs/remotes/upstream/alias", "refs/remotes/upstream/main"], check=True)
    subprocess.run([*fgit, "symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/alias"], check=True)
    with pytest.raises(ValueError, match="upstream/HEAD"):
        vg.resolve_base_ref(fork_repo)
    for sym in ("refs/remotes/upstream/HEAD", "refs/remotes/origin/release", "refs/remotes/upstream/alias"):
        subprocess.run([*fgit, "symbolic-ref", "-d", sym], check=True)

    assert vg.resolve_base_ref(fork_repo) == "upstream/main"
    assert vg.main(["classify", "--cwd", str(fork_repo)]) == 0
    cl = json.loads(capsys.readouterr().out)
    assert cl["tier"] == "python" and "test-py" in cl["required_gates"]
    assert tryout.main(["plan", "--cwd", str(fork_repo)]) == 0
    pl = json.loads(capsys.readouterr().out)
    assert pl["base"] == "upstream/main" and pl["tier"] == "python" and "test-py" in pl["required_gates"]
    assert tryout.main(["run", "--cwd", str(fork_repo), "--host", "local", "--require", "--no-cache", "--out", str(tmp_path / "fork-out")]) == 0
    run_res = json.loads(capsys.readouterr().out)
    assert run_res["tier"] == "python" and run_res["revision_verified"] is True
    assert set(fran.read_text().splitlines()) == {"lint", "test-py"}
    # Explicit --base origin/main still honors the caller's explicit choice.
    assert vg.resolve_base_ref(fork_repo, "origin/main") == "origin/main"

    # Explicit blank/whitespace --base is rejected (never treated as omitted or enabling gates-only fallback).
    for blank in ("", "   "):
        with pytest.raises(ValueError, match="invalid git base ref"):
            vg.resolve_base_ref(fork_repo, blank)
        with pytest.raises(ValueError, match="invalid git base ref"):
            vg.diff_files_git(fork_repo, base=blank)
        with pytest.raises(ValueError, match="invalid git base ref"):
            tryout.make_plan(fork_repo, base=blank, runnable=True)
        with pytest.raises(ValueError, match="invalid git base ref"):
            tryout.run_tryout(cwd=fork_repo, host="local", base=blank, gates_override=["lint"], out_dir=str(tmp_path / "blank-out"))
        assert tryout.main(["plan", "--cwd", str(fork_repo), "--base", blank]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False
        assert tryout.main(["run", "--cwd", str(fork_repo), "--base", blank, "--gates", "lint"]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False
        assert vg.main(["classify", "--cwd", str(fork_repo), "--base", blank]) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False

    # Case 2: Non-fork repo with origin/HEAD -> origin/master 1 Python commit behind and origin/main at HEAD.
    head_repo, hgit, hbase, hhead, hran = _init_py_recording_repo(tmp_path, "origin-head-master")
    # Dangling, cyclic, and direct non-symbolic origin/HEAD all fail closed instead of falling through to origin/main.
    subprocess.run([*hgit, "update-ref", "refs/remotes/origin/main", hhead], check=True)
    subprocess.run([*hgit, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master"], check=True)
    with pytest.raises(ValueError, match="origin/HEAD"):
        vg.resolve_base_ref(head_repo)
    assert tryout.main(["plan", "--cwd", str(head_repo)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert vg.main(["classify", "--cwd", str(head_repo)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    # Cyclic origin/HEAD -> origin/loop -> origin/HEAD and self-cycle fail closed.
    subprocess.run([*hgit, "symbolic-ref", "refs/remotes/origin/loop", "refs/remotes/origin/HEAD"], check=True)
    subprocess.run([*hgit, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/loop"], check=True)
    with pytest.raises(ValueError, match="origin/HEAD"):
        vg.resolve_base_ref(head_repo)
    subprocess.run([*hgit, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/HEAD"], check=True)
    with pytest.raises(ValueError, match="origin/HEAD"):
        vg.resolve_base_ref(head_repo)
    subprocess.run([*hgit, "symbolic-ref", "-d", "refs/remotes/origin/loop"], check=True)
    subprocess.run([*hgit, "symbolic-ref", "-d", "refs/remotes/origin/HEAD"], check=True)
    # Direct non-symbolic refs/remotes/origin/HEAD pointing to a commit, tree, blob, or missing object fails closed.
    tree_oid = subprocess.check_output([*hgit, "rev-parse", "HEAD^{tree}"], text=True).strip()
    blob_oid = subprocess.check_output([*hgit, "rev-parse", "HEAD:scripts/core.py"], text=True).strip()
    for direct_oid in (hhead, tree_oid, blob_oid):
        subprocess.run([*hgit, "update-ref", "--no-deref", "refs/remotes/origin/HEAD", direct_oid], check=True)
        with pytest.raises(ValueError, match="origin/HEAD"):
            vg.resolve_base_ref(head_repo)
        subprocess.run([*hgit, "update-ref", "--no-deref", "-d", "refs/remotes/origin/HEAD"], check=True)
    bad_head = head_repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"
    bad_head.parent.mkdir(parents=True, exist_ok=True)
    bad_head.write_text("a" * 40 + "\n")
    with pytest.raises(ValueError, match="origin/HEAD"):
        vg.resolve_base_ref(head_repo)
    bad_head.unlink()
    # A local tag named refs/remotes/origin/HEAD does NOT count as a configured remote HEAD.
    subprocess.run([*hgit, "tag", "refs/remotes/origin/HEAD", hhead], check=True)
    assert vg.resolve_base_ref(head_repo) == "origin/main"
    subprocess.run([*hgit, "tag", "-d", "refs/remotes/origin/HEAD"], check=True)
    subprocess.run([*hgit, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master"], check=True)

    # Once origin/master is fetched, origin/HEAD -> origin/master wins over origin/main at HEAD.
    subprocess.run([*hgit, "update-ref", "refs/remotes/origin/master", hbase], check=True)
    subprocess.run([*hgit, "update-ref", "-d", "refs/remotes/origin/main"], check=True)
    # Explicit --base origin/main fails closed when origin/main does not exist (even though origin/master does).
    with pytest.raises(ValueError, match="origin/main"):
        vg.resolve_base_ref(head_repo, "origin/main")
    assert tryout.main(["plan", "--cwd", str(head_repo), "--base", "origin/main"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    # Adding origin/main at HEAD must not mask origin/HEAD -> origin/master when --base is omitted.
    subprocess.run([*hgit, "update-ref", "refs/remotes/origin/main", hhead], check=True)
    assert vg.resolve_base_ref(head_repo) == "origin/master"
    assert vg.main(["classify", "--cwd", str(head_repo)]) == 0
    cl2 = json.loads(capsys.readouterr().out)
    assert cl2["tier"] == "python" and "test-py" in cl2["required_gates"]
    assert tryout.main(["plan", "--cwd", str(head_repo)]) == 0
    pl2 = json.loads(capsys.readouterr().out)
    assert pl2["base"] == "origin/master" and pl2["tier"] == "python" and "test-py" in pl2["required_gates"]
    assert tryout.main(["run", "--cwd", str(head_repo), "--host", "local", "--require", "--no-cache", "--out", str(tmp_path / "head-out")]) == 0
    run_res2 = json.loads(capsys.readouterr().out)
    assert run_res2["tier"] == "python" and run_res2["revision_verified"] is True
    assert set(hran.read_text().splitlines()) == {"lint", "test-py"}
    # Shadowing origin/master with a local tag at HEAD still disambiguates to refs/remotes/origin/master.
    subprocess.run([*hgit, "tag", "origin/master", hhead], check=True)
    assert vg.resolve_base_ref(head_repo) == "refs/remotes/origin/master"
    assert vg.diff_files_git(head_repo) == ["scripts/core.py"]


def test_select_remote_host_balances_by_active_and_queued_pool_load(isolated_env, tmp_path, monkeypatch):
    _, _, tryout, *_ = isolated_env
    cfg = {"host": "mini", "hosts": ["mgmt", "worker:mbp"], "windowless_hosts": ["mgmt"], "allow_workers": True, "max_slots": 2}
    # 1. Both hosts non-full (busy=False) and running something (any_busy=True):
    #    32 GiB host already has 1 ios job, 16 GiB host has 0 ios jobs (only cpu) -> pick 0-ios host!
    probes = {
        "worker:mbp": {"host": "worker:mbp", "reachable": True, "eligible": True, "busy": False, "any_busy": True, "active": 1, "ram_gb": 32.0},
        "mgmt": {"host": "mgmt", "reachable": True, "eligible": True, "busy": False, "any_busy": True, "active": 0, "ram_gb": 16.0},
    }
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *_a: probes[h]):
        assert tryout.select_remote_host(["mgmt", "worker:mbp"], cfg, pool="ios", needs_window=False) == "mgmt"

    # 2. Both hosts busy: pick host with smaller active+queued depth instead of always piling onto highest-RAM host.
    probes_busy = {
        "worker:mbp": {"host": "worker:mbp", "reachable": True, "eligible": True, "busy": True, "any_busy": True, "active": 3, "ram_gb": 32.0},
        "mgmt": {"host": "mgmt", "reachable": True, "eligible": True, "busy": True, "any_busy": True, "active": 1, "ram_gb": 16.0},
    }
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *_a: probes_busy[h]):
        assert tryout.select_remote_host(["mgmt", "worker:mbp"], cfg, pool="ios", needs_window=False) == "mgmt"
        # Tie on active depth: higher RAM wins for ios.
        probes_busy["mgmt"]["active"] = 3
        assert tryout.select_remote_host(["mgmt", "worker:mbp"], cfg, pool="ios", needs_window=False) == "worker:mbp"

    # 3. Local & remote SSH probes include live wait-*.json tickets in `active`, ignore dead/malformed/bool PIDs,
    #    and mark queued-only hosts (handoff gap) as `any_busy=True` so they never win the idle tier.
    monkeypatch.setenv("HOME", str(tmp_path))
    here = mock.patch.object(tryout, "_remote_inline_py",
                             lambda _h, body, timeout: json.loads(subprocess.check_output([sys.executable, "-c", body], timeout=timeout)))
    gap_root = tmp_path / "gap-root"
    gap_ios = gap_root / "locks" / "ios"
    gap_ios.mkdir(parents=True)
    (gap_ios / "wait-00000000000000000001.json").write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "queued"}))
    (gap_ios / "wait-00000000000000000002.json").write_text(json.dumps({"number": 2, "pid": 99999999, "label": "dead"}))
    (gap_ios / "wait-00000000000000000003.json").write_text("[]")
    (gap_ios / "wait-00000000000000000004.json").write_text("null")
    (gap_ios / "wait-00000000000000000005.json").write_text(json.dumps({"pid": [1]}))
    (gap_ios / "wait-00000000000000000006.json").write_text(json.dumps({"pid": True}))
    with here:
        # Queued waiter with no current holder (handoff gap): must NOT look idle (`any_busy=False`).
        rem_gap = tryout._probe_host_slot("mgmt", str(gap_root), "ios", max_slots=1)
        loc_gap = tryout._probe_host_slot("local", str(gap_root), "ios", max_slots=1)
        assert (rem_gap["active"], rem_gap["busy"], rem_gap["any_busy"]) == (1, False, True)
        assert (loc_gap["active"], loc_gap["busy"], loc_gap["any_busy"]) == (1, False, True)
        # In select_remote_host, a 0-ios Mac running cpu (busy=False, any_busy=True, active=0) beats the queued-only Mac (active=1).
        gap_probes = {
            "queued": {**rem_gap, "host": "queued", "ram_gb": 32.0},
            "cpu_only": {"host": "cpu_only", "reachable": True, "eligible": True, "busy": False, "any_busy": True, "active": 0, "ram_gb": 16.0},
        }
        with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
             mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *_a, **_kw: gap_probes[h]):
            assert tryout.select_remote_host(["queued", "cpu_only"], {"max_slots": 1}, pool="ios", needs_window=False) == "cpu_only"

        # Holding the slot + 1 live waiter -> active=2 (ignoring dead, [], null, [1], True).
        ios_dir = tmp_path / "locks" / "ios"
        ios_dir.mkdir(parents=True, exist_ok=True)
        with tryout.acquire_slot(ios_dir, wait_secs=1):
            (ios_dir / "wait-00000000000000000001.json").write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "queued"}))
            (ios_dir / "wait-00000000000000000002.json").write_text(json.dumps({"number": 2, "pid": 99999999, "label": "dead"}))
            (ios_dir / "wait-00000000000000000003.json").write_text("[]")
            (ios_dir / "wait-00000000000000000004.json").write_text(json.dumps({"pid": True}))
            rem_info = tryout._probe_host_slot("mgmt", str(tmp_path), "ios", max_slots=1)
            loc_info = tryout._probe_host_slot("local", str(tmp_path), "ios", max_slots=1)
        assert rem_info["active"] == 2 and rem_info["busy"] is True
        assert loc_info["active"] == 2 and loc_info["busy"] is True

    # 4. Remote SSH waiter probe treats PermissionError (EPERM) on os.kill(pid, 0) as alive, matching state_io.pid_alive.
    eperm_dir = tmp_path / "eperm-root"
    (eperm_dir / "locks" / "ios").mkdir(parents=True)
    (eperm_dir / "locks" / "ios" / "wait-1.json").write_text(json.dumps({"pid": 424242}))

    def run_with_eperm(_h, body, timeout):
        shim = "import os\n_ok=os.kill\ndef _k(p,s):\n if p==424242: raise PermissionError()\n return _ok(p,s)\nos.kill=_k\n"
        return json.loads(subprocess.check_output([sys.executable, "-c", shim + body], timeout=timeout))

    with mock.patch.object(tryout, "_remote_inline_py", run_with_eperm):
        ep_info = tryout._probe_host_slot("mgmt", str(eperm_dir), "ios", max_slots=1)
    assert ep_info["active"] == 1 and ep_info["busy"] is False and ep_info["any_busy"] is True

    # 5. heavy-capped (<=8 GiB) Macs count heavy lock + heavy/wait-*.json in `active` so they don't black-hole queued ios jobs.
    heavy_root = tmp_path / "heavy-root"
    (heavy_root / "locks" / "ios").mkdir(parents=True)
    heavy_dir = Path(tryout.REMOTE_GUI_DIR).expanduser().with_name("heavy")
    heavy_dir.mkdir(parents=True, exist_ok=True)
    with here, tryout.acquire_slot(heavy_dir, wait_secs=1, label="gui-job"):
        (heavy_dir / "wait-00000000000000000001.json").write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "ios-wait"}))
        try:
            rem_h = tryout._probe_host_slot("mini", str(heavy_root), "ios", max_slots=1, heavy_slots=1)
            loc_h = tryout._probe_host_slot("local", str(heavy_root), "ios", max_slots=1, heavy_slots=1)
        finally:
            (heavy_dir / "wait-00000000000000000001.json").unlink(missing_ok=True)
    assert (rem_h["busy"], rem_h["any_busy"], rem_h["active"]) == (True, True, 2)
    assert (loc_h["busy"], loc_h["any_busy"], loc_h["active"]) == (True, True, 2)
    # Overlapping gui + heavy queue on heavy-capped Mac: ios holds heavy, gui1 holds gui & waits on heavy, gui2 waits on gui -> 3 jobs.
    gui_dir = Path(tryout.REMOTE_GUI_DIR).expanduser()
    with here, tryout.acquire_slot(heavy_dir, wait_secs=1, label="ios-job"), \
         tryout.acquire_slot(gui_dir, wait_secs=1, label="gui-1"):
        (heavy_dir / "wait-00000000000000000001.json").write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "gui-1-heavy"}))
        (gui_dir / "wait-00000000000000000001.json").write_text(json.dumps({"number": 1, "pid": os.getpid(), "label": "gui-2"}))
        try:
            rem_gh = tryout._probe_host_slot("mini", str(heavy_root), "gui", max_slots=1, heavy_slots=1)
            loc_gh = tryout._probe_host_slot("local", str(heavy_root), "gui", max_slots=1, heavy_slots=1)
        finally:
            (heavy_dir / "wait-00000000000000000001.json").unlink(missing_ok=True)
            (gui_dir / "wait-00000000000000000001.json").unlink(missing_ok=True)
    assert (rem_gh["busy"], rem_gh["active"]) == (True, 3)
    assert (loc_gh["busy"], loc_gh["active"]) == (True, 3)
    # In select_remote_host, a busy 16 GiB Mac with active=1 beats the heavy-busy 8 GiB Mac with active=2.
    heavy_probes = {
        "mini": {**rem_h, "ram_gb": 8.0},
        "mgmt": {"host": "mgmt", "reachable": True, "eligible": True, "busy": True, "any_busy": True, "active": 1, "ram_gb": 16.0},
    }
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *_a, **_kw: heavy_probes[h]):
        assert tryout.select_remote_host(["mini", "mgmt"], {"max_slots": 1}, pool="ios", needs_window=False) == "mgmt"
