"""Tests for Mac second test host: windowless allowlist, sensors, pull worker, 08:30 cutoff, and failover."""
from __future__ import annotations

from datetime import datetime
import io
import json
import os
import plistlib
import struct
import sys
import tarfile
import threading
import time
import zlib
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _make_png(path: Path, w: int = 2, h: int = 2, rgb: tuple[int, int, int] = (10, 20, 30)) -> Path:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = bytearray()
    row = bytes(rgb) * w
    for _ in range(h):
        raw.append(0)
        raw.extend(row)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    import tryout
    import tryout_worker

    return home, tryout, tryout_worker


# ---- 1. Per-gate windowless proof & fail-closed allowlist ----


def test_windowless_gate_classification_excludes_windowed_and_swift_tests(env):
    _, tryout, tw = env
    assert set(tw.WINDOWLESS_GATES) == {"lint", "test-py", "test-js", "typecheck", "test-webkit", "test-ios"}
    assert tryout.needs_window(["typecheck"]) is False
    assert tryout.needs_window(["test-webkit"]) is False
    assert tryout.needs_window(["test-ios"]) is False
    assert tryout.needs_window(["typecheck", "test-webkit", "test-ios"]) is False

    # test-swift creates visible NSWindows via orderFront/orderBack in app/Tests/, so it MUST stay off the Mac in the day.
    assert "test-swift" not in tw.WINDOWLESS_GATES
    assert tryout.needs_window(["test-swift"]) is True
    assert "orderFront(nil)" in (ROOT / "app" / "Tests" / "CoreOfflineTests.swift").read_text()
    assert "orderBack(nil)" in (ROOT / "app" / "Tests" / "CoreTests.swift").read_text()

    # App UI tests, fuzzing, macOS app tests, screenshots, and unknown gates all fail closed as windowed.
    for gate in ("test-ui", "bughunt-fuzz", "macos-test", "macos-snap", "unknown-future-gate"):
        assert tryout.needs_window([gate]) is True, gate
    assert tryout.needs_window(["typecheck"], want_screenshots=True) is True
    assert tryout.needs_window(["typecheck"], want_fuzz=True) is True


# ---- 2. Sensors, local 03:00-08:30 window, policy file, and wake schedule ----


def test_ac_power_and_screen_lock_parsers_are_fail_closed(env):
    _, _, tw = env
    assert tw.parse_ac_power("Now drawing from 'AC Power'\n -InternalBattery-0\t100%; charged\n") is True
    assert tw.parse_ac_power("Now drawing from 'AC Power'\n") is True
    assert tw.parse_ac_power("Now drawing from 'Battery Power'\n -InternalBattery-0\t88%; discharging\n") is False
    assert tw.parse_ac_power("") is False
    assert tw.parse_ac_power("unexpected output") is False

    unlocked = plistlib.dumps({"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": False}]})
    locked = plistlib.dumps({"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": True}]})
    no_console = plistlib.dumps({"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": False, "CGSSessionScreenIsLocked": False}]})
    empty_users = plistlib.dumps({"IOConsoleUsers": []})
    assert tw.parse_screen_locked(unlocked) is False
    assert tw.parse_screen_locked(locked) is True
    assert tw.parse_screen_locked(no_console) is True
    assert tw.parse_screen_locked(empty_users) is True
    assert tw.parse_screen_locked(b"") is True
    assert tw.parse_screen_locked(b"not-a-plist") is True


def test_gui_window_boundaries_and_policy_persistence(env, tmp_path):
    _, _, tw = env
    tz = datetime.now().astimezone().tzinfo
    at = lambda h, m, s=0: datetime(2026, 6, 15, h, m, s, tzinfo=tz)  # noqa: E731
    assert tw.gui_window_state(at(2, 59, 59))["in_window"] is False
    st_start = tw.gui_window_state(at(3, 0, 0))
    assert st_start["in_window"] is True and st_start["secs_remaining"] == 5.5 * 3600
    st_edge = tw.gui_window_state(at(8, 29, 30))
    assert st_edge["in_window"] is True and st_edge["secs_remaining"] == 30.0
    assert tw.gui_window_state(at(8, 30, 0))["in_window"] is False
    assert tw.gui_window_state(at(15, 0, 0))["in_window"] is False
    # Overnight wrap window (e.g. 23:00-07:00) also works.
    assert tw.gui_window_state(at(23, 30), start_hm=(23, 0), end_hm=(7, 0))["in_window"] is True
    assert tw.gui_window_state(at(6, 59), start_hm=(23, 0), end_hm=(7, 0))["in_window"] is True
    assert tw.gui_window_state(at(12, 0), start_hm=(23, 0), end_hm=(7, 0))["in_window"] is False

    pol_file = tmp_path / "policy" / "host-policy.json"
    assert tw.load_policy(pol_file)["enabled"] is False
    saved = tw.save_policy({"enabled": True, "gui_start": "03:00", "gui_end": "08:30"}, pol_file)
    assert saved["enabled"] is True and tw.load_policy(pol_file)["enabled"] is True
    assert (pol_file.stat().st_mode & 0o777) == 0o600
    tw.save_policy({"enabled": False}, pol_file)
    assert tw.load_policy(pol_file)["enabled"] is False


def test_wake_schedule_prints_commands_without_running_pmset_or_sudo(env):
    _, tryout, tw = env
    with mock.patch("subprocess.run", side_effect=AssertionError("must never run subprocess")) as m_run:
        info = tw.wake_schedule_info()
        assert "sudo pmset repeat wakeorpoweron" in info["apply_command"]
        assert "02:58:00" in info["apply_command"]
        assert "sudo pmset repeat cancel" in info["cancel_command"]
        assert "pmset -g sched" in info["check_command"]
        assert tryout.main(["wake-schedule", "--json"]) == 0
        assert tw.main(["wake-schedule", "--json"]) == 0
        assert not m_run.called


# ---- 3. Eligibility & select_remote_host routing ----


def _heartbeat(tryout, tw, wid="macbook", **overrides):
    base = {
        "os": "Darwin", "arch": "arm64", "cpus": 12,
        "enabled": True, "ac_power": True, "screen_locked": False,
        "in_gui_window": False, "gui_secs_remaining": 0.0, "gui_end_ts": None,
        "free_gb": 80.0, "min_free_gb": 5.0, "disk_ok": True,
        "tools": {"python3": True, "git": True, "swiftc": True, "xcodebuild": True, "node": True},
        "pools": {"flat": 0, "cpu": 0, "ios": 0, "gui": 0},
        "active_jobs": 0,
    }
    base.update(overrides)
    return tw.server_heartbeat(tryout.tryout_root(), wid, base)


def test_select_remote_host_respects_day_night_lock_power_and_switch(env):
    _, tryout, tw = env
    cfg = {"host": "mini", "hosts": [], "allow_workers": True, "remote_root": "~/.gl", "max_slots": 1}
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False, screen_locked=False)
    assert tryout.configured_hosts(cfg) == ["mini", "worker:macbook"]
    assert tryout.configured_hosts({**cfg, "allow_workers": False}) == ["mini"]

    mini_busy_gui = {"host": "mini", "reachable": True, "eligible": True, "busy": False, "any_busy": True}
    mini_busy_all = {"host": "mini", "reachable": True, "eligible": True, "busy": True, "any_busy": True}
    real_probe = tryout._probe_host_slot

    def probe_with_mini(mini_state):
        def _p(h, root, pool="", cap=1, win=False):
            return mini_state if h == "mini" else real_probe(h, root, pool, cap, win)
        return _p

    with mock.patch.object(tryout, "_is_this_machine", return_value=False):
        # Day: windowless job routes to idle Mac when mini is busy on GUI; windowed job stays on mini!
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_gui)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="ios", needs_window=False) == "worker:macbook"
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="cpu", needs_window=False) == "worker:macbook"
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_all)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="gui", needs_window=True) == "mini"

        # 03:00-08:30 unlocked + plugged in: Mac takes app UI tests when mini is busy.
        _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
                   gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_all)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="gui", needs_window=True) == "worker:macbook"

        # 03:00-08:30 screen locked: app UI tests go to mini, windowless jobs still allowed on Mac.
        _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
                   gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=True)
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_all)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="gui", needs_window=True) == "mini"
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="ios", needs_window=False) == "worker:macbook"

        # On battery: Mac takes NO jobs (neither windowed nor windowless).
        _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=False, in_gui_window=True,
                   gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_all)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="ios", needs_window=False) == "mini"
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="gui", needs_window=True) == "mini"

        # App switch OFF: Mac takes NO jobs and is not auto-discovered.
        _heartbeat(tryout, tw, "macbook", enabled=False, ac_power=True, in_gui_window=True,
                   gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)
        assert tryout.configured_hosts(cfg) == ["mini"]
        with mock.patch.object(tryout, "_probe_host_slot", side_effect=probe_with_mini(mini_busy_all)):
            assert tryout.select_remote_host(["mini", "worker:macbook"], cfg, pool="ios", needs_window=False) == "mini"


# ---- 4. 08:30 mid-job cutoff: windowed stops & reroutes, windowless finishes ----


def test_cutoff_at_0830_stops_windowed_job_and_lets_windowless_finish(env, tmp_path):
    _, _, tw = env
    state = {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True}

    def fake_exec(**kw):
        gates = kw["gates"]
        cancel: threading.Event = kw["cancel_event"]
        if gates == ["test-ios"]:
            # 08:30 arrives mid-run during windowless test-ios: must NOT cancel!
            state["in_gui_window"] = False
            assert not cancel.wait(0.25), "windowless job must finish past 08:30"
            return {"ok": True, "gates": [{"name": "test-ios", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}
        if gates == ["typecheck"]:
            return {"ok": True, "gates": [{"name": "typecheck", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}
        if gates == ["test-ui"]:
            # 08:30 arrives while app UI test is running: guard MUST set cancel_event!
            state["in_gui_window"] = False
            assert cancel.wait(2.0), "windowed job was not stopped at 08:30"
            return {"ok": False, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}
        return {"ok": True, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    # Case A: running windowless job finishes cleanly past 08:30.
    state["in_gui_window"] = True
    wl_res = tw.execute_worker_job(
        tmp_path, tmp_path / "out-wl", {"gates": ["test-ios"], "tier": "ios"},
        slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(state), exec_fn=fake_exec, poll_secs=0.05,
    )
    assert wl_res["ok"] is True and "reroute_reason" not in wl_res
    assert [g["name"] for g in wl_res["gates"]] == ["test-ios"]

    # Case B: mixed job (typecheck + test-ui + screenshots): typecheck passes, 08:30 stops test-ui & reroutes remaining work.
    state["in_gui_window"] = True
    mix_res = tw.execute_worker_job(
        tmp_path, tmp_path / "out-mix", {"gates": ["typecheck", "test-ui"], "want_screenshots": True, "tier": "swift"},
        slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(state), exec_fn=fake_exec, poll_secs=0.05,
    )
    assert mix_res["ok"] is False and mix_res["reroute_reason"] == "window_ended"
    assert [g["name"] for g in mix_res["gates"]] == ["typecheck"]
    assert mix_res["reroute_gates"] == ["test-ui"] and mix_res["reroute_screenshots"] is True


def test_app_switch_off_and_unplug_and_lock_stop_running_jobs_for_reroute(env, tmp_path):
    _, _, tw = env
    for label, initial, mutate, gates, want_reason in (
        ("disable", {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": False},
         lambda s: s.__setitem__("enabled", False), ["test-ios"], "disabled"),
        ("unplug", {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": False},
         lambda s: s.__setitem__("ac_power", False), ["typecheck"], "unplugged"),
        ("lock", {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True},
         lambda s: s.__setitem__("screen_locked", True), ["test-ui"], "screen_locked"),
    ):
        st = dict(initial)

        def fake_exec(**kw):
            mutate(st)
            assert kw["cancel_event"].wait(2.0), f"{label} did not cancel"
            return {"ok": False, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

        res = tw.execute_worker_job(
            tmp_path, tmp_path / f"out-{label}", {"gates": gates, "tier": "swift"},
            slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(st), exec_fn=fake_exec,
            poll_secs=0.05, unplug_grace_secs=0.05,
        )
        assert res["reroute_reason"] == want_reason and res["reroute_gates"] == gates


# ---- 5. Server <-> worker queue, artifact transfer, failover & drop recovery ----


def test_worker_queue_roundtrip_with_artifacts_and_tar_traversal_guard(env, tmp_path):
    _, tryout, tw = env
    root = tryout.tryout_root()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "hello.txt").write_text("hi\n")
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
               gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)

    # Tar extraction rejects traversal & absolute paths.
    bad_buf = io.BytesIO()
    with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
        ok_info = tarfile.TarInfo("good/ok.txt")
        ok_info.size = 2
        tf.addfile(ok_info, io.BytesIO(b"ok"))
        esc_info = tarfile.TarInfo("../evil.txt")
        esc_info.size = 4
        tf.addfile(esc_info, io.BytesIO(b"evil"))
        sym_info = tarfile.TarInfo("badlink")
        sym_info.type = tarfile.SYMTYPE
        sym_info.linkname = "/etc/passwd"
        tf.addfile(sym_info)
    dest = tmp_path / "extract"
    tw.safe_extract_tar(bad_buf.getvalue(), dest)
    assert (dest / "good" / "ok.txt").read_text() == "ok"
    assert not (tmp_path / "evil.txt").exists() and not (dest / "badlink").exists()

    # End-to-end pull worker run via background thread simulating the Mac worker.
    out_dir = tmp_path / "local-out"

    def simulated_mac():
        for _ in range(50):
            hb = _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
                            gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)
            if hb["claimable"]:
                jid = hb["claimable"][0]
                cl = tw.server_claim_job(root, "macbook", jid)
                assert cl["ok"]
                src = tw.server_fetch_source(root, "macbook", jid)
                work = tmp_path / "mac-work"
                tw.safe_extract_tar(src, work)
                assert (work / "hello.txt").read_text() == "hi\n"
                art_dir = tmp_path / "mac-art"
                shot = _make_png(art_dir / "screenshots" / "dashboard-dark-1280x820.png")
                tw.server_store_artifacts(root, "macbook", jid, tw.pack_dir_tar(art_dir))
                tw.server_finish_job(root, "macbook", jid, {
                    "ok": True, "tier": "swift", "runner": "worker:macbook",
                    "gates": [{"name": "test-ui", "ok": True, "secs": 1.0}],
                    "screenshots": [str(shot)], "defects": [], "unproven": [], "telemetry": {},
                })
                return
            time.sleep(0.05)

    t = threading.Thread(target=simulated_mac, daemon=True)
    t.start()
    res = tryout._run_worker_tryout(
        "worker:macbook", repo, out_dir, ["test-ui"], "swift",
        {"max_slots": 1, "min_free_gb": 0.01, "gc_hours": 24}, False, True,
    )
    t.join(timeout=5)
    assert res["ok"] is True and res["runner"] == "worker:macbook"
    assert len(res["screenshots"]) == 1 and Path(res["screenshots"][0]).is_file()


def test_failover_on_0830_cutoff_sleep_drop_and_ssh_drop(env, tmp_path):
    _, tryout, tw = env
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x\n")
    cfg = {"host": "mini", "hosts": ["worker:macbook"], "remote_root": "~/.gl", "max_slots": 1}

    # 1. Worker stops test-ui at 08:30 after passing typecheck -> mini runs ONLY test-ui and results merge.
    worker_cutoff = {
        "ok": False, "tier": "swift", "runner": "worker:macbook",
        "gates": [{"name": "typecheck", "ok": True, "secs": 4.0}],
        "screenshots": [], "defects": [], "unproven": [], "telemetry": {},
        "reroute_reason": "window_ended", "reroute_gates": ["test-ui"],
        "reroute_screenshots": True, "reroute_fuzz": False,
    }
    mini_finish = {
        "ok": True, "tier": "swift", "runner": "mini",
        "gates": [{"name": "test-ui", "ok": True, "secs": 9.0}],
        "screenshots": [str(tmp_path / "shot.png")], "defects": [], "unproven": [], "telemetry": {},
    }
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_run_worker_tryout", return_value=worker_cutoff), \
         mock.patch.object(tryout, "_run_remote_tryout", return_value=mini_finish) as m_mini:
        merged = tryout._run_remote_with_failover(
            "worker:macbook", ["mini", "worker:macbook"], repo, tmp_path / "out1",
            ["typecheck", "test-ui"], "swift", "~/.gl", cfg, False, True,
        )
    assert merged["ok"] is True
    assert [g["name"] for g in merged["gates"]] == ["typecheck", "test-ui"]
    assert merged["telemetry"]["rerouted_from"] == "worker:macbook"
    assert merged["telemetry"]["reroute_reason"] == "window_ended"
    assert m_mini.call_args.args[0] == "mini" and m_mini.call_args.args[3] == ["test-ui"]

    # 2. Worker sleeps / heartbeat goes stale mid-job -> _poll_worker_job cancels & triggers failover to mini.
    tw.server_heartbeat(tryout.tryout_root(), "macbook", {"enabled": True, "ac_power": True}, now=time.time() - 120)
    tw.server_enqueue_job(tryout.tryout_root(), "macbook", {"job_id": "drop-1", "gates": ["test-ios"]}, b"")
    drop = tryout._poll_worker_job("worker:macbook", "macbook", "drop-1", "ios", ["test-ios"], False, False, time.monotonic() + 5, poll_secs=0.05, stale_secs=45.0)
    assert drop["reroute_reason"] == "host_dropped"
    assert (tryout.tryout_root() / "workers" / "macbook" / "jobs" / "drop-1" / "cancel").is_file()

    # 3. SSH drop (exit 255) on one host reruns on the other eligible host.
    ssh_dropped = {"ok": False, "tier": "ios", "runner": "mini", "gates": [], "screenshots": [], "defects": [], "unproven": ["ssh failed"], "telemetry": {"ssh_rc": 255}}
    backup_ok = {"ok": True, "tier": "ios", "runner": "worker:macbook", "gates": [{"name": "test-ios", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False)
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_run_remote_tryout", return_value=ssh_dropped), \
         mock.patch.object(tryout, "_run_worker_tryout", return_value=backup_ok) as m_wk:
        recovered = tryout._run_remote_with_failover(
            "mini", ["mini", "worker:macbook"], repo, tmp_path / "out2",
            ["test-ios"], "ios", "~/.gl", cfg, False, False,
        )
    assert recovered["ok"] is True and recovered["telemetry"]["reroute_reason"] == "host_dropped"
    assert m_wk.call_args.args[0] == "worker:macbook"


def test_mixed_daytime_run_splits_independent_windowless_gates_to_idle_mac(env, tmp_path):
    _, tryout, tw = env
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False)
    cfg = {"host": "mini", "hosts": ["worker:macbook"], "remote_root": "~/.gl", "max_slots": 1}
    calls: list[tuple[str, list[str]]] = []

    def fake_failover(target, _hosts, _root, _out, gates, tier, *_a, **_kw):
        calls.append((target, list(gates)))
        return {"ok": True, "tier": tier, "runner": target, "gates": [{"name": g, "ok": True} for g in gates],
                "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_run_remote_with_failover", side_effect=fake_failover):
        res = tryout._execute_remote_mac(
            "mini", ["mini", "worker:macbook"], tmp_path, tmp_path / "out",
            ["typecheck", "test-swift", "test-ui", "test-ios", "test-webkit"], "full",
            "~/.gl", cfg, False, True, True, True, 1200, None, None, True,
        )
    assert res["ok"] is True
    by_host = dict(calls)
    assert by_host["mini"] == ["typecheck", "test-swift", "test-ui"]
    assert by_host["worker:macbook"] == ["test-ios", "test-webkit"]


def test_worker_doctor_status_gc_and_cli_endpoints(env, tmp_path, capsys):
    _, tryout, tw = env
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False, screen_locked=True)
    doc = tryout.remote_doctor("worker:macbook", min_free_gb=5.0)
    assert doc["ok"] is True and doc["windowless_eligible"] is True and doc["windowed_eligible"] is False
    st = tryout.remote_status("worker:macbook")
    assert st["ok"] is True and st["windowless"]["eligible"] is True and st["windowed"]["reason"] == "daytime_windowless_only"
    loc_st = tryout.remote_status("local", str(tmp_path))
    assert "worker:macbook" in loc_st["workers"]

    # CLI _worker heartbeat / claim / finish & gc
    jdir = tryout.tryout_root() / "workers" / "macbook" / "jobs" / "old-job"
    jdir.mkdir(parents=True)
    old_t = time.time() - 48 * 3600
    os.utime(jdir, (old_t, old_t))
    gc_res = tryout.remote_gc("worker:macbook", max_age_hours=24)
    assert gc_res["ok"] and any("old-job" in r for r in gc_res["removed"])

    # LaunchAgent plist builder (non-sudo user agent, pure data test).
    pl = tw.build_launchagent_plist("buildbox", "macbook", script_path=Path("/opt/tryout_worker.py"), python_exe="/usr/bin/python3")
    assert pl["Label"] == tw.LAUNCHAGENT_LABEL and "--server" in pl["ProgramArguments"] and "buildbox" in pl["ProgramArguments"]

    # CLI status & policy commands on isolated policy file.
    pol = tmp_path / "pol.json"
    assert tw.main(["policy", "--enable", "--gui-start", "03:00", "--gui-end", "08:30", "--policy", str(pol)]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert tw.main(["policy", "--disable", "--policy", str(pol)]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert tw.main(["status", "--policy", str(pol), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert tw.main(["wake-schedule"]) == 0
    assert "sudo pmset repeat wakeorpoweron" in capsys.readouterr().out


def test_worker_client_loop_and_server_worker_cli_end_to_end(env, tmp_path, monkeypatch):
    """Drives WorkerClient end-to-end against real `tryout.py _worker` server handlers via mocked SSH."""
    home, tryout, tw = env
    root = tryout.tryout_root()
    pol = tmp_path / "policy.json"
    tw.save_policy({"enabled": True, "gui_start": "03:00", "gui_end": "08:30"}, pol)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src.txt").write_text("hello\n")
    tar_bytes = tryout._tar_bytes(repo, [Path("src.txt")])
    tw.server_enqueue_job(root, "macbook", {"job_id": "job-1", "tier": "ios", "gates": ["test-ios"], "needs_window": False}, tar_bytes)

    def fake_ssh(subcmd, extra_args, *, input_bytes=None, timeout=30):
        # Invoke real server-side tryout._handle_worker_cli in-process (no real SSH).
        args = tryout._build_parser().parse_args(["_worker", subcmd, *extra_args])
        out_buf = io.BytesIO()
        in_buf = io.BytesIO(input_bytes or b"")
        fake_in = mock.MagicMock()
        fake_in.buffer = in_buf
        fake_in.read = lambda: (input_bytes or b"").decode("utf-8", errors="replace")
        fake_out = mock.MagicMock()
        fake_out.buffer = out_buf
        fake_out.write = lambda s: out_buf.write(s.encode("utf-8"))
        fake_out.flush = lambda: None
        with mock.patch.object(tryout.sys, "stdin", fake_in), mock.patch.object(tryout.sys, "stdout", fake_out):
            rc = tryout._handle_worker_cli(args)
        return mock.MagicMock(returncode=rc, stdout=out_buf.getvalue(), stderr=b"")

    def fake_exec_job(cwd, out_dir, job, **_kw):
        assert (cwd / "src.txt").read_text() == "hello\n"
        shot = _make_png(out_dir / "screenshots" / "shot.png")
        return {
            "ok": True, "tier": "ios", "runner": "worker:macbook",
            "gates": [{"name": "test-ios", "ok": True, "secs": 0.2}],
            "screenshots": [str(shot)], "defects": [], "unproven": [], "telemetry": {},
        }

    client = tw.WorkerClient("buildbox", "macbook", local_root=tmp_path / "client-root", policy_file=pol, heartbeat_secs=1.0)
    assert "tryout.py _worker heartbeat" in client._remote_worker_cmd("heartbeat", ["--id", "macbook"])
    hb_count = 0

    def dispatch_ssh(subcmd, extra_args, *, input_bytes=None, timeout=30):
        nonlocal hb_count
        res = fake_ssh(subcmd, extra_args, input_bytes=input_bytes, timeout=timeout)
        if subcmd == "heartbeat":
            hb_count += 1
            if hb_count >= 2:
                client.stop_event.set()
                client.wake_event.set()
        return res

    monkeypatch.setattr(client, "_ssh", dispatch_ssh)
    monkeypatch.setattr(tw, "execute_worker_job", fake_exec_job)
    monkeypatch.setattr(tw, "_read_mac_power", lambda: True)
    monkeypatch.setattr(tw, "_read_mac_screen_locked", lambda: False)
    assert client.run_forever() == 0

    jdir = tw.job_dir(root, "macbook", "job-1")
    result = json.loads((jdir / "result.json").read_text())
    assert result["ok"] is True and result["gates"][0]["name"] == "test-ios"
    assert (jdir / "artifacts.tar.gz").is_file()
    # Final shutdown heartbeat marked the worker disabled on the server.
    assert tw.server_read_status(root, "macbook")["enabled"] is False


def test_worker_validation_sleep_guard_and_launchagent_edges(env, tmp_path, monkeypatch):
    _, _, tw = env
    for bad_id in ("", "../evil", "a/b", "-flag", "has space"):
        with pytest.raises(ValueError):
            tw.validate_worker_id(bad_id)
        with pytest.raises(ValueError):
            tw.validate_job_id(bad_id)
    with pytest.raises(ValueError):
        tw.worker_id_of("mini")
    assert tw.default_worker_id()
    assert tw.gui_window_state(start_hm=(3, 0), end_hm=(3, 0))["in_window"] is False

    # Darwin sensor readers handle subprocess failures fail-closed.
    monkeypatch.setattr(tw.sys, "platform", "darwin")
    with mock.patch("subprocess.run", side_effect=OSError("no pmset")):
        assert tw._read_mac_power() is False
        assert tw._read_mac_screen_locked() is True

    # LaunchAgent install/uninstall on mocked darwin and non-darwin.
    monkeypatch.setattr(tw, "launchagent_plist_path", lambda: tmp_path / "LaunchAgents" / "test.plist")
    with mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=0, stdout="", stderr="")):
        inst = tw.install_launchagent("buildbox", "macbook", "~/.greenlight", "~/.claude/skills/greenlight")
        assert inst["ok"] is True and Path(inst["plist"]).is_file()
        uninst = tw.uninstall_launchagent()
        assert uninst["ok"] is True and not Path(inst["plist"]).exists()
    monkeypatch.setattr(tw.sys, "platform", "linux")
    assert tw.install_launchagent("buildbox", "macbook", "~/.gl", "~/.code")["ok"] is False

    # Sleep wall-clock jump trips _PolicyGuard with host_dropped.
    wall = [1000.0]
    mono = [100.0]
    guard = tw._PolicyGuard(
        is_windowed=False,
        sensors_fn=lambda: {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": False},
        poll_secs=0.05,
        sleep_jump_secs=30.0,
    )
    with mock.patch.object(tw.time, "time", side_effect=lambda: wall[0]), \
         mock.patch.object(tw.time, "monotonic", side_effect=lambda: mono[0]):
        guard.start()
        time.sleep(0.08)
        wall[0] += 120.0
        assert guard.cancel_event.wait(2.0)
        guard.stop()
    assert guard.reason == "host_dropped"

