"""Tests for Mac second test host: windowless allowlist, sensors, pull worker, 08:30 cutoff, and failover."""
from __future__ import annotations

from datetime import datetime
import functools
import io
import json
import os
import plistlib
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
    assert set(tw.WINDOWLESS_GATES) == {"lint", "test-py", "test-js", "typecheck", "test-webkit", "test-ios", "test-ios-push"}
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


def test_configured_finds_fresh_worker(env, monkeypatch):
    _, tryout, tw = env
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    assert tryout.main(["configured"]) == 3
    _heartbeat(tryout, tw)
    assert tryout.main(["configured"]) == 0


def test_configured_strict_validation_and_env_override(env, monkeypatch):
    home, tryout, _ = env
    cfg = home / "config.json"
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)

    # Whitespace-only env override must not erase a configured host or trigger a silent skip.
    cfg.write_text('{"tryout": {"host": "mini"}}')
    monkeypatch.setenv("GREENLIGHT_TRYOUT_HOST", "   ")
    assert tryout.load_config(strict=True)["host"] == "mini"
    assert tryout.main(["configured"]) == 0

    # Absent config with whitespace-only env still skips cleanly.
    cfg.unlink()
    assert tryout.main(["configured"]) == 3

    # Malformed configs fail closed under strict loading, including explicit null and env-masked bad host.
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    for broken in (
        "{",
        "[]",
        '{"tryout": null}',
        '{"tryout": false}',
        '{"tryout": {"host": 123}}',
        '{"tryout": {"hosts": "mini"}}',
        '{"tryout": {"hosts": [123]}}',
    ):
        cfg.write_text(broken)
        assert tryout.main(["configured"]) == 1

    cfg.write_text('{"tryout": {"host": 123}}')
    monkeypatch.setenv("GREENLIGHT_TRYOUT_HOST", "env-only")
    assert tryout.main(["configured"]) == 1

    # Unreadable config (non-FileNotFoundError OSError) fails closed under strict mode.
    cfg.unlink()
    cfg.mkdir()
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    assert tryout.main(["configured"]) == 1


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


def test_windowless_hosts_take_no_jobs_that_open_the_app(env):
    _, tryout, _ = env
    hosts = ["mini", "spare"]
    cfg = {"host": "mini", "hosts": ["spare"], "windowless_hosts": ["spare"], "allow_workers": False, "max_slots": 1}
    probes = {
        "mini": {"host": "mini", "reachable": True, "busy": True},
        "spare": {"host": "spare", "reachable": True, "busy": False},
    }
    with mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a: probes[h]), \
         mock.patch.object(tryout, "_is_this_machine", return_value=False):
        def pick(gates, shots=False):
            return tryout._pick_run_host("", {"host": "mini"}, cfg, gates, gates, shots, False)

        assert pick(["test-ios"]) == pick(["typecheck"]) == "spare"
        assert pick(["test-ui"]) == pick(["typecheck", "test-ui"]) == pick(["typecheck"], shots=True) == "mini"
        for listed, host in (("spare", "mini"), ([" spare ", " "], "mini"), (True, "spare")):  # hand-written config
            assert tryout.select_remote_host(hosts, {**cfg, "windowless_hosts": listed}, pool="gui", needs_window=True) == host
        # A failover with only such hosts left finds none, rather than running the app on this machine.
        assert tryout.select_remote_host(["spare"], cfg, pool="gui", needs_window=True) == ""
        assert tryout.select_remote_host(hosts, {**cfg, "windowless_hosts": []}, pool="gui", needs_window=True) == "spare"
    # On that Mac itself its name becomes "local": a failover there finds no host either.
    with mock.patch.object(tryout, "_is_this_machine", side_effect=lambda h: h == "spare"):
        assert tryout.select_remote_host(["local"], cfg, pool="gui", needs_window=True) == ""


@pytest.mark.parametrize("lost", [{"ssh_rc": 255}, {"sync_ok": False}])
def test_windowless_host_is_no_failover_for_a_job_that_opens_the_app(env, tmp_path, lost):
    _, tryout, _ = env
    cfg = {"host": "mini", "hosts": ["spare"], "windowless_hosts": ["spare"], "allow_workers": False}
    ran = []

    def remote(target, _r, _o, gates, *_a, **_k):
        ran.append((target, gates))
        if target != "spare":
            return {"ok": False, "gates": [], "telemetry": lost}
        return {"ok": True, "gates": [{"name": g, "ok": True} for g in gates]}

    def run(gates, shots=False, hosts=("mini", "spare")):
        ran.clear()
        return tryout._run_remote_with_failover("mini", list(hosts), tmp_path, tmp_path / "out", gates, "macos", "~/x", cfg, False, shots)

    with mock.patch.object(tryout, "_run_remote_tryout", side_effect=remote), \
         mock.patch.object(tryout, "exec_local", side_effect=AssertionError("ran the app here")), \
         mock.patch.object(tryout, "_is_this_machine", return_value=False):
        b = run(["test-ui"])
        assert ran == [("mini", ["test-ui"])] and b["ok"] is False and "gate `test-ui` not run" in b["unproven"][0]
        assert run(["test-ios"])["ok"] and ran == [("mini", ["test-ios"]), ("spare", ["test-ios"])]
        # A mixed batch: the jobs that open no windows still move, and what can't is said, not passed.
        b = run(["typecheck", "test-ui"], shots=True)
        assert ran == [("mini", ["typecheck", "test-ui"]), ("spare", ["typecheck"])]
        assert b["ok"] is False and [g["name"] for g in b["gates"]] == ["typecheck"]
        assert [u.split(" not run")[0] for u in b["unproven"]] == ["gate `test-ui`", "screenshots"]
        # The same with a second desktop that is down too.
        b = run(["typecheck", "test-ui"], hosts=("mini", "desk2", "spare"))
        assert ran == [("mini", ["typecheck", "test-ui"]), ("desk2", ["typecheck", "test-ui"]), ("spare", ["typecheck"])]
        assert b["ok"] is False and [u.split(" not run")[0] for u in b["unproven"]] == ["gate `test-ui`"]


@pytest.mark.parametrize("here, day_worker", [(False, False), (True, False), (False, True)])
def test_with_no_desktop_on_any_host_the_app_opens_nowhere(env, tmp_path, monkeypatch, here, day_worker):
    home, tryout, tw = env
    (home / "config.json").write_text(json.dumps({"tryout": {"host": "spare", "windowless_hosts": ["spare"], "allow_workers": day_worker}}))
    if day_worker:  # a Mac that takes no app jobs by day is no desktop either
        _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False)
        assert tryout.configured_hosts(tryout.load_config(tmp_path)) == ["spare", "worker:macbook"]
        monkeypatch.setattr(tryout, "_probe_host_slot", lambda h, _r, _p, _m, win: {
            "host": h, "reachable": True, "busy": False, "eligible": h == "spare" or not win})
    monkeypatch.delenv("GREENLIGHT_TRYOUT_HOST", raising=False)
    ran = []

    def fake(where, gates, shots):
        ran.append((where, gates, shots))
        return {"ok": True, "gates": [{"name": g, "ok": True} for g in gates], "unproven": []}

    def run(**kw):
        ran.clear()
        return tryout.run_tryout(cwd=tmp_path, use_cache=False, reuse_ci=False, want_screenshots=True, out_dir=str(tmp_path / "out"), **kw)

    with mock.patch.object(tryout, "_run_remote_tryout", side_effect=lambda h, _r, _o, g, _t, _rr, _c, _f, shots, **_k: fake(h, g, shots)), \
         mock.patch.object(tryout, "exec_local", side_effect=lambda **k: fake("local", k["gates"], k["want_screenshots"])), \
         mock.patch.object(tryout, "_is_this_machine", return_value=here):
        b = run(gates_override=["typecheck", "test-ui"])
        assert ran == [("local" if here else "spare", ["typecheck"], False)]
        assert [u.split(" not run")[0] for u in b["unproven"]] == ["gate `test-ui`", "screenshots"]
        assert run(gates_override=["test-ui"], require=True)["ok"] is False and not ran


@pytest.mark.parametrize("host, listed", [("local", "local"), ("localhost", "localhost"), ("", "local")])
def test_the_command_line_never_opens_the_app_on_this_machine_when_it_has_no_desktop(tmp_path, host, listed):
    """`local` is no name in the list of hosts to pick from: it's what's left when that list is empty."""
    home, repo = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    (home / "config.json").write_text(json.dumps({"tryout": {
        "host": host, "windowless_hosts": [listed], "allow_workers": False, "min_free_gb": 0.01}}))
    (repo / "Makefile").write_text("lint test-ui:\n\t@echo $@ >> ../ran\n")
    child = {k: v for k, v in os.environ.items() if not k.startswith(("GREENLIGHT_", "GIT_"))}
    child.update(HOME=str(home), GREENLIGHT_HOME=str(home))
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=T"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run([*git, *args], env=child, check=True)

    def run(gates):
        p = subprocess.run([sys.executable, str(SCRIPTS / "tryout.py"), "run", "--cwd", str(repo), "--gates", gates, "--require",
                            "--no-cache", "--out", str(tmp_path / "out")], env=child, capture_output=True, text=True, timeout=120)
        return p.returncode, json.loads((tmp_path / "out" / "bundle.json").read_text()), p.stderr

    rc, b, err = run("test-ui")
    assert rc == 1 and not (tmp_path / "ran").exists(), err
    assert b["ok"] is False and not b["gates"] and "tryout.windowless_hosts" in b["unproven"][0]
    rc, b, err = run("lint,test-ui")  # what opens no window still runs here
    assert rc == 1 and (tmp_path / "ran").read_text().split() == ["lint"], err
    assert [g["name"] for g in b["gates"]] == ["lint"] and "gate `test-ui` not run" in b["unproven"][0]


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


def test_worker_queue_roundtrip_with_artifacts_and_tar_traversal_guard(env, tmp_path, monkeypatch):
    _, tryout, tw = env
    root = tryout.tryout_root()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "hello.txt").write_text("hi\n")
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
               gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)

    # Tar extraction rejects traversal, absolute paths, chained escaping symlinks, and cycles as a whole.
    for label, members in (
        ("traversal", [("good/ok.txt", "file", b"ok"), ("../evil.txt", "file", b"evil")]),
        ("abs_symlink", [("badlink", "sym", "/etc/passwd")]),
        ("chained_symlink", [("sub/a", "sym", "b/../../outside"), ("sub/b", "sym", "..")]),
        ("cyclic_symlink", [("a", "sym", "b"), ("b", "sym", "a")]),
    ):
        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
            for name, kind, val in members:
                info = tarfile.TarInfo(name)
                if kind == "file":
                    info.size = len(val)
                    tf.addfile(info, io.BytesIO(val))
                else:
                    info.type = tarfile.SYMTYPE
                    info.linkname = val
                    tf.addfile(info)
        dest = tmp_path / f"extract-{label}"
        with pytest.raises(ValueError):
            tw.safe_extract_tar(bad_buf.getvalue(), dest)
        assert not (tmp_path / "evil.txt").exists()
        assert not (dest / "badlink").exists()
        assert not (dest / "sub" / "a").is_symlink()

    # Artifact validation disallows even relative in-tree symlinks.
    sym_art = io.BytesIO()
    with tarfile.open(fileobj=sym_art, mode="w:gz") as tf:
        info = tarfile.TarInfo("screenshots/link.png")
        info.type = tarfile.SYMTYPE
        info.linkname = "other.png"
        tf.addfile(info)
    with pytest.raises(ValueError):
        tw.validate_tar_bytes(sym_art.getvalue(), allow_symlinks=False)

    # End-to-end pull worker run via background thread simulating the Mac worker.
    out_dir = tmp_path / "local-out"

    def simulated_mac():
        for _ in range(50):
            hb = _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=True,
                            gui_secs_remaining=3600.0, gui_end_ts=time.time() + 3600.0, screen_locked=False)
            if hb["claimable"]:
                jid = hb["claimable"][0]
                sent = tw.state_io.read_json(tw.job_dir(root, "macbook", jid) / "job.json", {})["enqueued_at"]
                cl = tw.server_claim_job(root, "macbook", jid, now=sent + 12)  # it was busy that long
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
                    "screenshots": [str(shot)], "defects": [], "unproven": [], "telemetry": {"wait_secs": 3.0},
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
    assert res["telemetry"]["wait_secs"] == 15.0  # until it was claimed, then for its slot
    assert len(res["screenshots"]) == 1 and Path(res["screenshots"][0]).is_file()

    # A job no worker takes: the whole wait counts, and then the run goes elsewhere.
    monkeypatch.setattr(tryout, "_poll_worker_job", functools.partial(tryout._poll_worker_job, claim_timeout=1.0, poll_secs=0.05))
    res = tryout._run_worker_tryout(
        "worker:macbook", repo, tmp_path / "unclaimed", ["test-ui"], "swift",
        {"max_slots": 1, "min_free_gb": 0.01, "gc_hours": 24}, False, True,
    )
    assert res["reroute_reason"] == "host_dropped" and 0.9 <= res["telemetry"]["wait_secs"] < 30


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

    # CLI status & policy commands on isolated policy file.
    pol = tmp_path / "pol.json"
    assert tw.main(["policy", "--enable", "--gui-start", "03:00", "--gui-end", "08:30", "--policy", str(pol)]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert tw.main(["policy", "--disable", "--policy", str(pol)]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert tw.main(["status", "--policy", str(pol), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert tw.main(["wake-schedule"]) == 0
    out_wk = capsys.readouterr().out
    assert "sudo pmset repeat wakeorpoweron" in out_wk and "pmset -g sched" in out_wk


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


def test_worker_validation_and_sleep_guard_edges(env, tmp_path, monkeypatch):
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

    # Malformed policy ("enabled": "false") must NOT evaluate as enabled.
    bad_pol = tmp_path / "bad-pol.json"
    bad_pol.write_text('{"enabled": "false", "gui_start": "03:00", "gui_end": "08:30"}\n')
    assert tw.load_policy(bad_pol)["enabled"] is False

    # Darwin sensor readers handle subprocess failures fail-closed; malformed XML and switched user UID fail closed.
    assert tw.parse_screen_locked(b"<plist><unclosed") is True
    other_uid = plistlib.dumps({"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True, "kCGSSessionUserIDKey": 502, "CGSSessionScreenIsLocked": False}]})
    assert tw.parse_screen_locked(other_uid, expected_uid=501) is True
    assert tw.parse_screen_locked(other_uid, expected_uid=502) is False
    monkeypatch.setattr(tw.sys, "platform", "darwin")
    with mock.patch("subprocess.run", side_effect=OSError("no pmset")):
        assert tw._read_mac_power() is False
        assert tw._read_mac_screen_locked() is True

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


# ---- 6. Real-path cancellation, 08:30 cutoff failover, off-switch, and host-selection tests ----


def test_server_cancel_reaches_running_worker_and_rejects_late_finish(env, tmp_path):
    _, tryout, tw = env
    root = tryout.tryout_root()
    tw.server_enqueue_job(root, "macbook", {"job_id": "cancel-me", "gates": ["test-ios"], "needs_window": False}, b"src")
    # Exclusive enqueue rejects duplicate job_id.
    with pytest.raises(FileExistsError):
        tw.server_enqueue_job(root, "macbook", {"job_id": "cancel-me", "gates": ["test-ios"]}, b"src")
    assert tw.server_claim_job(root, "macbook", "cancel-me")["ok"] is True

    tw.server_cancel_job(root, "macbook", "cancel-me", "budget_exceeded")
    hb = tw.server_heartbeat(root, "macbook", {"enabled": True, "ac_power": True, "active_jobs": ["cancel-me"]})
    assert "cancel-me" in hb["cancelled"]

    # Late finish after cancel must NOT overwrite status to done or publish result.json.
    fin = tw.server_finish_job(root, "macbook", "cancel-me", {"ok": True, "gates": []})
    assert fin["ok"] is False and fin["error"] == "job cancelled"
    assert not (tw.job_dir(root, "macbook", "cancel-me") / "result.json").exists()


def test_real_exec_local_cancellation_stops_serial_parallel_slot_wait_and_shots(env, tmp_path, monkeypatch):
    """Exercises real tryout.exec_local, _run_parallel_gates bridge, cancellable slot wait, and cancellable shot cmd."""
    _, tryout, tw = env
    pid_file = tmp_path / "child.pid"
    slow_script = (
        f"import os, pathlib, time; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
    )
    fast_script = "print('ok')"
    fake_cmds = {
        "lint": [sys.executable, "-c", slow_script],
        "test-py": [sys.executable, "-c", slow_script],
        "test-js": [sys.executable, "-c", fast_script],
    }
    monkeypatch.setattr(tryout, "GATE_CMDS", fake_cmds)

    # 1. Real parallel gates (lint + test-py are in PARALLEL_LOCAL_GATES) cancelled mid-run via external cancel_event.
    cancel_ev = threading.Event()

    def trigger_when_spawned():
        for _ in range(100):
            if pid_file.is_file():
                cancel_ev.set()
                return
            time.sleep(0.05)

    t = threading.Thread(target=trigger_when_spawned, daemon=True)
    t.start()
    t0 = time.monotonic()
    res = tryout.exec_local(
        tmp_path, tmp_path / "out-par", ["lint", "test-py"], "python", tmp_path / "locks-par",
        min_free_gb=0.01, fail_fast=True, split_pools=True, cancel_event=cancel_ev,
    )
    t.join(timeout=5)
    assert time.monotonic() - t0 < 8.0, "parallel gates did not abort promptly"
    assert res["gates"] == [] and set(res["telemetry"]["skipped_fail_fast"]) == {"lint", "test-py"}
    child_pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    # 2. Cancellable slot wait exits immediately when cancel_event fires while slot is held by current PID.
    slot_root = tmp_path / "locks-busy"
    held_slot = slot_root / "slot-1.lock"
    held_slot.mkdir(parents=True)
    (held_slot / "meta.json").write_text(json.dumps({"pid": os.getpid(), "ts": int(time.time()), "label": "holder"}))
    slot_cancel = threading.Event()
    threading.Timer(0.15, slot_cancel.set).start()
    t1 = time.monotonic()
    slot_res = tryout.exec_local(
        tmp_path, tmp_path / "out-slot", ["test-js"], "python", slot_root,
        min_free_gb=0.01, split_pools=False, slot_wait_secs=30, cancel_event=slot_cancel,
    )
    assert time.monotonic() - t1 < 3.0, "held slot wait ignored cancel_event"
    assert slot_res["telemetry"].get("budget_exceeded") is not True
    assert slot_res["telemetry"]["skipped_fail_fast"] == ["test-js"]

    # 3. Cancellable _run_shot_cmd terminates blocking subprocess immediately when cancel_event fires.
    shot_cancel = threading.Event()
    threading.Timer(0.15, shot_cancel.set).start()
    t2 = time.monotonic()
    shot_p = tryout._run_shot_cmd([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, None, 30, cancel_event=shot_cancel)
    assert shot_p is None and (time.monotonic() - t2) < 3.0


def test_failover_preserves_failed_gate_and_handles_partial_screenshots_and_late_guard(env, tmp_path):
    _, tryout, tw = env

    # 1. With fail_fast=False: typecheck fails, then 08:30 cuts off test-ui; fallback passes test-ui -> merged MUST stay ok=False!
    state = {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True}

    def fake_exec_fail(**kw):
        if kw["gates"] == ["typecheck"]:
            return {
                "ok": False, "gates": [{"name": "typecheck", "ok": False, "detail": "mypy error"}],
                "screenshots": [], "defects": ["hard gate `typecheck` failed: mypy error"], "unproven": [], "telemetry": {},
            }
        state["in_gui_window"] = False
        assert kw["cancel_event"].wait(2.0)
        return {"ok": False, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    prev = tw.execute_worker_job(
        tmp_path, tmp_path / "out-ff", {"gates": ["typecheck", "test-ui"], "fail_fast": False, "tier": "swift"},
        slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(state), exec_fn=fake_exec_fail, poll_secs=0.05,
    )
    assert prev["reroute_reason"] == "window_ended" and prev["reroute_gates"] == ["test-ui"]
    nxt = {"ok": True, "runner": "mini", "gates": [{"name": "test-ui", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}
    merged = tryout._merge_failover_bundles(prev, nxt, "swift", "worker:macbook", "window_ended")
    assert merged["ok"] is False
    assert {g["name"]: g["ok"] for g in merged["gates"]} == {"typecheck": False, "test-ui": True}
    assert any("typecheck" in d for d in merged["defects"])

    # 2. Cutoff after 1 of 8 screenshots MUST set reroute_screenshots=True and discard partial shots!
    state["in_gui_window"] = True

    def fake_exec_partial_shots(**kw):
        state["in_gui_window"] = False
        assert kw["cancel_event"].wait(2.0)
        return {
            "ok": True, "gates": [{"name": "test-ui", "ok": True}],
            "screenshots": ["/tmp/partial-1.png"], "defects": [], "unproven": ["screenshots cancelled"],
            "telemetry": {"screenshots_complete": False},
        }

    partial = tw.execute_worker_job(
        tmp_path, tmp_path / "out-ps", {"gates": ["test-ui"], "want_screenshots": True, "tier": "swift"},
        slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(state), exec_fn=fake_exec_partial_shots, poll_secs=0.05,
    )
    assert partial["reroute_reason"] == "window_ended"
    assert partial["reroute_screenshots"] is True and partial["screenshots"] == []

    # 3. Guard trip right AFTER all work already completed cleanly must NOT force ok=False or emit bogus reroute.
    state["in_gui_window"] = True

    def fake_exec_all_done(**kw):
        state["in_gui_window"] = False
        assert kw["cancel_event"].wait(2.0)
        return {
            "ok": True, "gates": [{"name": "test-ui", "ok": True}],
            "screenshots": ["/tmp/s1.png"], "defects": [], "unproven": [],
            "telemetry": {"screenshots_complete": True},
        }

    done = tw.execute_worker_job(
        tmp_path, tmp_path / "out-done", {"gates": ["test-ui"], "want_screenshots": True, "tier": "swift"},
        slot_dir=tmp_path / "locks", sensors_fn=lambda: dict(state), exec_fn=fake_exec_all_done, poll_secs=0.05,
    )
    assert done["ok"] is True and "reroute_reason" not in done


def test_battery_start_rejected_immediately_and_sensor_error_fails_closed(env, tmp_path):
    _, _, tw = env
    called = False

    def should_not_run(**_kw):
        nonlocal called
        called = True
        return {"ok": True, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    # Even with production 15s unplug grace, a NEW job/phase must reject battery immediately!
    res = tw.execute_worker_job(
        tmp_path, tmp_path / "out-batt", {"gates": ["typecheck"], "tier": "swift"},
        slot_dir=tmp_path / "locks",
        sensors_fn=lambda: {"enabled": True, "ac_power": False, "screen_locked": False, "in_gui_window": False},
        exec_fn=should_not_run, unplug_grace_secs=tw.UNPLUG_GRACE_SECS,
    )
    assert not called and res["reroute_reason"] == "unplugged"

    # Sensor exception mid-job trips guard fail-closed with sensor_error.
    ticks = [0]

    def flaky_sensors():
        ticks[0] += 1
        if ticks[0] >= 2:
            raise RuntimeError("disk offline")
        return {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True}

    def wait_cancel(**kw):
        assert kw["cancel_event"].wait(2.0)
        return {"ok": False, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    err_res = tw.execute_worker_job(
        tmp_path, tmp_path / "out-sens", {"gates": ["test-ui"], "tier": "swift"},
        slot_dir=tmp_path / "locks", sensors_fn=flaky_sensors, exec_fn=wait_cancel, poll_secs=0.05,
    )
    assert err_res["reroute_reason"] == "sensor_error"


def test_claimed_job_drop_artifact_failures_and_bounded_capacity(env, tmp_path, monkeypatch):
    _, tryout, tw = env
    root = tryout.tryout_root()

    # 1. Dropped claimed job detected immediately when fresh heartbeat omits it from active_jobs.
    tw.server_enqueue_job(root, "macbook", {"job_id": "lost-1", "gates": ["test-ios"]}, b"src")
    now = time.time()
    assert tw.server_claim_job(root, "macbook", "lost-1", now=now - 20)["ok"] is True
    tw.server_heartbeat(root, "macbook", {"enabled": True, "ac_power": True, "active_jobs": []}, now=now)
    drop = tryout._poll_worker_job(
        "worker:macbook", "macbook", "lost-1", "ios", ["test-ios"], False, False,
        time.monotonic() + 5, poll_secs=0.05, lease_grace=10.0,
    )
    assert drop["reroute_reason"] == "worker_dropped_job"

    # 2. Truncated or checksum-mismatched artifact upload rejected; missing artifacts fail closed & strip remote paths.
    tw.server_enqueue_job(root, "macbook", {"job_id": "art-1", "gates": ["test-ui"], "want_screenshots": True}, b"src")
    assert tw.server_store_artifacts(root, "macbook", "art-1", b"truncated-not-gzip")["ok"] is False
    valid_art = tw.pack_dir_tar(tmp_path)
    assert tw.server_store_artifacts(root, "macbook", "art-1", valid_art, expected_sha256="0" * 64)["ok"] is False
    missing_res = {"ok": True, "screenshots": ["/tmp/remote-worker-nonexistent.png"], "unproven": []}
    tryout._unpack_worker_artifacts(tw.job_dir(root, "macbook", "art-1"), tmp_path / "unp", missing_res, want_screenshots=True)
    assert missing_res["ok"] is False and missing_res["screenshots"] == []
    assert missing_res["reroute_reason"] == "artifact_upload_failed" and missing_res["reroute_screenshots"] is True

    # 3. WorkerClient reports recoverable error on fetch failure instead of leaving job claimed forever.
    pol = tmp_path / "pol.json"
    tw.save_policy({"enabled": True}, pol)
    client = tw.WorkerClient("buildbox", "macbook", local_root=tmp_path / "croot", policy_file=pol)
    finished_payloads: list[dict] = []

    def fake_ssh_fetch_fail(subcmd, extra_args, *, input_bytes=None, timeout=30):
        if subcmd == "claim":
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "job": {"job_id": "f1", "gates": ["test-ios"]}}).encode())
        if subcmd == "fetch":
            return mock.MagicMock(returncode=1, stdout=b"")
        if subcmd == "finish":
            finished_payloads.append(json.loads((input_bytes or b"{}").decode()))
            return mock.MagicMock(returncode=0, stdout=b'{"ok":true}')
        return mock.MagicMock(returncode=0, stdout=b'{"ok":true}')

    monkeypatch.setattr(client, "_ssh", fake_ssh_fetch_fail)
    client._run_job("f1")
    assert len(finished_payloads) == 1 and finished_payloads[0]["reroute_reason"] == "worker_fetch_failed"

    # 3b. A job that gives up because no slot came free says how long it queued.
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("x")

    def fake_ssh_fetched(subcmd, extra_args, *, input_bytes=None, timeout=30):
        if subcmd == "claim":
            job = {"job_id": "s1", "gates": ["lint"], "split_pools": False, "max_slots": 1, "slot_wait_secs": 1, "min_free_gb": 0.01}
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "job": job}).encode())
        if subcmd == "fetch":
            return mock.MagicMock(returncode=0, stdout=tw.pack_dir_tar(src))
        return fake_ssh_fetch_fail(subcmd, extra_args, input_bytes=input_bytes, timeout=timeout)

    monkeypatch.setattr(client, "_ssh", fake_ssh_fetched)
    monkeypatch.setattr(tw, "local_sensors", lambda *a, **k: {"enabled": True, "ac_power": True})
    with tryout.acquire_slot(client.local_root / "locks", max_slots=1, wait_secs=1, label="other job"):
        client._run_job("s1")
    assert finished_payloads[-1]["reroute_reason"] == "worker_error" and finished_payloads[-1]["telemetry"]["wait_secs"] >= 0.9

    # 3c. It queued for its first phase as well: both waits count.
    def two_phases(**kw):
        if kw["gates"] == ["lint"]:
            return {"ok": True, "gates": [{"name": "lint", "ok": True}], "telemetry": {"wait_secs": 10.0}}
        raise tryout.SlotTimeout("busy", 30.0)

    job = {"gates": ["lint", "test-ui"], "worker_id": "w"}
    sensors = {"enabled": True, "ac_power": True, "in_gui_window": True, "gui_secs_remaining": 3600.0, "screen_locked": False}
    with pytest.raises(tryout.SlotTimeout) as gave_up:
        tw.execute_worker_job(src, tmp_path / "o", job, sensors_fn=lambda: sensors, exec_fn=two_phases)
    assert gave_up.value.wait_secs == 40.0

    # 4. Bounded worker capacity: server_heartbeat returns at most max_slots claimable jobs & skips when busy.
    tw.server_enqueue_job(root, "capmac", {"job_id": "c1", "gates": ["test-ios"], "needs_window": False}, b"s")
    tw.server_enqueue_job(root, "capmac", {"job_id": "c2", "gates": ["test-ios"], "needs_window": False}, b"s")
    hb1 = tw.server_heartbeat(root, "capmac", {"enabled": True, "ac_power": True, "max_slots": 1, "active_jobs": []})
    assert hb1["claimable"] == ["c1"]
    hb2 = tw.server_heartbeat(root, "capmac", {"enabled": True, "ac_power": True, "max_slots": 1, "active_jobs": ["c1"]})
    assert hb2["claimable"] == []


def test_host_selection_local_failover_shared_budget_corrupt_heartbeat_gc_and_diag_allowlist(env, tmp_path):
    _, tryout, tw = env
    root = tryout.tryout_root()

    # 1. Corrupted & future-dated heartbeats never crash discovery, selection, or doctor.
    bad_dir = tw.worker_dir(root, "corrupt")
    bad_dir.mkdir(parents=True)
    (bad_dir / "status.json").write_text(json.dumps({"enabled": True, "server_ts": "bad", "pools": {"cpu": []}, "free_gb": "N/A"}))
    fut_dir = tw.worker_dir(root, "future")
    fut_dir.mkdir(parents=True)
    (fut_dir / "status.json").write_text(json.dumps({"enabled": True, "ac_power": True, "server_ts": time.time() + 3600}))
    assert tw.discover_workers(root) == []
    assert tryout.remote_doctor("worker:corrupt")["ok"] is False
    assert tryout.remote_doctor("worker:future")["ok"] is False

    # 2. Worker-only daytime GUI job is NOT dispatched to ineligible worker; select_remote_host returns "".
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False, screen_locked=False)
    assert tryout.select_remote_host(["worker:macbook"], {"max_slots": 1}, pool="gui", needs_window=True) == ""
    cfg_only = {"host": "", "hosts": [], "allow_workers": True, "max_slots": 1}
    plan = {"host": "local"}
    assert tryout._pick_run_host("", plan, cfg_only, None, ["test-ui"], False, False) == "local"

    # 3. Failover to "local" (when Greenlight runs on the primary Mac) dispatches to exec_local AND shares one budget.
    repo = tmp_path / "repo"
    repo.mkdir()
    budgets_seen: list[float | None] = []
    worker_res = {
        "ok": False, "tier": "swift", "runner": "worker:macbook",
        "gates": [{"name": "typecheck", "ok": True}], "screenshots": [], "defects": [], "unproven": [], "telemetry": {},
        "reroute_reason": "untrusted-secret-hostname.corp", "reroute_gates": ["test-ui"],
        "reroute_screenshots": False, "reroute_fuzz": False,
    }

    def fake_worker(*_a, **kw):
        budgets_seen.append(kw.get("budget_secs"))
        time.sleep(0.15)
        return worker_res

    def fake_local(**kw):
        budgets_seen.append(kw.get("budget_secs"))
        return {"ok": True, "tier": "swift", "runner": "local", "gates": [{"name": "test-ui", "ok": True}],
                "screenshots": [], "defects": [], "unproven": [], "telemetry": {}}

    events: list[dict] = []
    with mock.patch.object(tryout, "_is_this_machine", side_effect=lambda h: h == "mini"), \
         mock.patch.object(tryout, "_run_worker_tryout", side_effect=fake_worker), \
         mock.patch.object(tryout, "exec_local", side_effect=fake_local), \
         mock.patch.object(tryout.diag, "event", side_effect=lambda *a, **kw: events.append(kw)):
        merged = tryout._run_remote_with_failover(
            "worker:macbook", ["mini", "worker:macbook"], repo, tmp_path / "out-loc",
            ["typecheck", "test-ui"], "swift", "~/.gl", {"max_slots": 1}, False, False, budget_secs=20.0,
        )
    assert merged["ok"] is True and [g["name"] for g in merged["gates"]] == ["typecheck", "test-ui"]
    assert len(budgets_seen) == 2 and budgets_seen[1] is not None and budgets_seen[1] < budgets_seen[0]
    # Arbitrary worker reroute_reason must be mapped to "unknown" in diag telemetry.
    assert any(e.get("op") == "reroute" and e.get("reason") == "unknown" for e in events)

    # 4. GC skips active pending/claimed jobs and respects worker_id scope.
    tw.server_enqueue_job(root, "w1", {"job_id": "active-1", "gates": ["test-ios"]}, b"s")
    tw.server_enqueue_job(root, "w2", {"job_id": "old-done", "gates": ["test-ios"]}, b"s")
    tw.server_finish_job(root, "w2", "old-done", {"ok": True, "gates": []})
    old_t = time.time() - 48 * 3600
    for d in (tw.job_dir(root, "w1", "active-1"), tw.job_dir(root, "w2", "old-done")):
        os.utime(d, (old_t, old_t))
    rm_w1 = tw.server_gc_workers(root, max_age_hours=24, worker_id="w1")
    assert rm_w1 == [] and tw.job_dir(root, "w1", "active-1").is_dir() and tw.job_dir(root, "w2", "old-done").is_dir()
    rm_w2 = tw.server_gc_workers(root, max_age_hours=24, worker_id="w2")
    assert any("old-done" in r for r in rm_w2) and tw.job_dir(root, "w1", "active-1").is_dir()


def test_worker_phase2_slot_timeout_preserves_phase1_gates_end_to_end(env, tmp_path, monkeypatch):
    """Phase-2 SlotTimeout on a pull worker preserves phase-1 passed gates through WorkerClient and failover."""
    _, tryout, tw = env
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("x")

    # 1. execute_worker_job attaches partial bundle with phase-1 passed gates and combined wait_secs.
    def two_phases(**kw):
        if kw["gates"] == ["typecheck"]:
            return {"ok": True, "gates": [{"name": "typecheck", "ok": True, "secs": 2.1}], "telemetry": {"wait_secs": 10.0}}
        raise tryout.SlotTimeout("gui busy", 25.0)

    job = {"job_id": "p2t", "gates": ["typecheck", "test-ui"], "want_screenshots": True, "worker_id": "macbook"}
    sensors = {"enabled": True, "ac_power": True, "in_gui_window": True, "gui_secs_remaining": 3600.0, "screen_locked": False}
    with pytest.raises(tryout.SlotTimeout) as exc:
        tw.execute_worker_job(src, tmp_path / "out", job, sensors_fn=lambda: sensors, exec_fn=two_phases)
    assert exc.value.wait_secs == 35.0
    partial = exc.value.partial
    assert isinstance(partial, dict)
    assert partial["ok"] is False
    assert [g["name"] for g in partial["gates"]] == ["typecheck"] and partial["gates"][0]["ok"] is True
    assert partial["reroute_reason"] == "worker_error"
    assert partial["reroute_gates"] == ["test-ui"] and partial["reroute_screenshots"] is True
    assert partial["telemetry"]["wait_secs"] == 35.0
    assert any("SlotTimeout" in u for u in partial["unproven"])

    # 2. WorkerClient._run_job reports that partial bundle (not an empty gates=[]) to `finish`.
    finished: list[dict] = []
    client = tw.WorkerClient("srv", worker_id="macbook", local_root=tmp_path / "wlocal")

    def fake_ssh(subcmd, extra_args, *, input_bytes=None, timeout=30):  # noqa: ARG001
        if subcmd == "claim":
            return mock.MagicMock(returncode=0, stdout=json.dumps({"ok": True, "job": job}).encode())
        if subcmd == "fetch":
            return mock.MagicMock(returncode=0, stdout=tw.pack_dir_tar(src))
        if subcmd == "finish":
            finished.append(json.loads((input_bytes or b"{}").decode()))
            return mock.MagicMock(returncode=0, stdout=b'{"ok":true}')
        return mock.MagicMock(returncode=0, stdout=b'{"ok":true}')

    monkeypatch.setattr(client, "_ssh", fake_ssh)
    monkeypatch.setattr(tw, "execute_worker_job", mock.Mock(side_effect=exc.value))
    client._run_job("p2t")
    assert len(finished) == 1
    sent = finished[0]
    assert sent["ok"] is False
    assert [g["name"] for g in sent["gates"]] == ["typecheck"]
    assert sent["reroute_gates"] == ["test-ui"] and sent["reroute_screenshots"] is True
    assert sent["telemetry"]["wait_secs"] == 35.0

    # 3. Failover dispatches only remaining windowed work and merges phase-1 gates + waits cleanly.
    fallback_calls: list[tuple[list[str], bool]] = []

    def fake_fallback(_target, _root, _out, cur_gates, *_a, **kw):
        # _run_remote_tryout positional args: target, root, local_out, cur_gates, tier, remote_root, cfg, cur_fuzz, cur_shots
        cur_shots = _a[4]
        fallback_calls.append((list(cur_gates), bool(cur_shots)))
        return {
            "ok": True, "tier": "swift", "runner": "mini",
            "gates": [{"name": "test-ui", "ok": True}], "screenshots": ["dash.png"],
            "defects": [], "unproven": [], "telemetry": {"wait_secs": 5.0},
        }

    with (
        mock.patch.object(tryout, "_run_worker_tryout", return_value=sent),
        mock.patch.object(tryout, "_run_remote_tryout", side_effect=fake_fallback),
        mock.patch.object(tryout, "select_remote_host", return_value="mini"),
    ):
        merged = tryout._run_remote_with_failover(
            "worker:macbook", ["worker:macbook", "mini"], src, tmp_path / "fo",
            ["typecheck", "test-ui"], "swift", "~/.gl", {"max_slots": 1}, False, True, allow_failover=True,
        )
    assert fallback_calls == [(["test-ui"], True)]
    assert merged["ok"] is True
    assert [g["name"] for g in merged["gates"]] == ["typecheck", "test-ui"]
    assert merged["screenshots"] == ["dash.png"]
    assert merged["telemetry"]["wait_secs"] == 40.0
    assert not any("worker execution error" in u for u in merged["unproven"])


@pytest.mark.parametrize("asked,got", [({}, 0), ({"heavy_slots": 2}, 2)])
def test_a_worker_job_keeps_its_heavy_slots(env, tmp_path, asked, got):
    _, _, tw = env
    ran = mock.Mock(return_value={"ok": True, "gates": [], "screenshots": [], "defects": [], "unproven": [], "telemetry": {}})
    tw.execute_worker_job(tmp_path, tmp_path / "out", {"gates": ["test-ios"], "tier": "ios", **asked}, slot_dir=tmp_path / "locks", exec_fn=ran,
                          sensors_fn=lambda: {"enabled": True, "ac_power": True, "screen_locked": False, "in_gui_window": True}, poll_secs=0.05)
    assert ran.call_args.kwargs["heavy_slots"] == got


@pytest.mark.parametrize("cfg,suite", [({}, 3900), ({"gate_secs": {"test-ios": 11100}}, 11100)])
def test_a_worker_job_is_waited_for_past_the_suites_ahead_of_it(env, tmp_path, monkeypatch, cfg, suite):
    """One iPhone suite may be ahead of each thing it runs: here the UI tests, then the screenshots."""
    _, tryout, _ = env
    poll = mock.Mock(side_effect=InterruptedError)
    monkeypatch.setattr(tryout, "_poll_worker_job", poll)
    monkeypatch.setattr(tryout, "_tar_bytes", lambda *_a: b"")
    start, wait = time.monotonic(), 1200 + 2 * (suite + 300)
    with pytest.raises(InterruptedError):
        tryout._run_worker_tryout("worker:macbook", tmp_path, tmp_path / "out", ["test-ui"], "swift",
                                  {"max_slots": 1, "min_free_gb": 0.01, "gc_hours": 24, **cfg}, False, True)
    assert start + wait <= poll.call_args.args[-1] <= time.monotonic() + wait


def test_worker_eligibility_caps_by_worker_max_slots_and_prefers_daytime_worker_for_windowless(env, monkeypatch):
    _, tryout, tw = env
    now = time.time()
    # Server cfg says host_slots=2, but worker itself advertises max_slots=1 with 1 active job -> must report busy and active>=1.
    st_cap1 = {
        "enabled": True, "ac_power": True, "disk_ok": True, "in_gui_window": False, "screen_locked": False,
        "pools": {"flat": 0, "cpu": 0, "ios": 1, "gui": 0}, "active_jobs": ["j1"], "max_slots": 1, "server_ts": now,
    }
    el1 = tw.evaluate_worker_eligibility(st_cap1, now=now, pool="cpu", needs_window_flag=False, max_slots=2)
    assert el1["busy"] is True and el1["windowed_ok"] is False and el1["active"] == 1

    # Worker advertises max_slots=2 and server allows 2: cpu pool is free alongside 1 ios job.
    st_cap2 = {**st_cap1, "max_slots": 2}
    el2 = tw.evaluate_worker_eligibility(st_cap2, now=now, pool="cpu", needs_window_flag=False, max_slots=2)
    assert el2["busy"] is False and el2["any_busy"] is True and el2["windowed_ok"] is False and el2["active"] == 0
    el_ios = tw.evaluate_worker_eligibility(
        st_cap2, now=now, pool="ios", needs_window_flag=False, max_slots=2,
        job_load={"pending_total": 2, "pending_pool": 2, "claimed_total": 0, "claimed_pool": 0},
    )
    assert el_ios["busy"] is True and el_ios["active"] == 3

    # job_pool matches tryout._pool_for_gates: test-swift has needs_window=True for daytime policy, yet belongs to cpu pool.
    assert tw.job_pool({"gates": ["test-swift"], "needs_window": True}) == "cpu"
    assert tw.job_pool({"gates": ["test-swift", "test-ios"], "needs_window": True}) == "ios"
    assert tw.job_pool({"gates": ["test-ui"], "needs_window": True}) == "gui"
    assert tw.job_pool({"gates": ["test-swift"], "want_screenshots": True, "needs_window": True}) == "gui"
    assert tw.job_pool({"gates": [], "want_fuzz": True}) == "gui"
    assert tw.job_pool({"gates": ["test-webkit"], "needs_window": False}) == "cpu"
    assert tw.job_pool({}) == ""

    # Real pull-worker probe path: pending test-swift job (needs_window=True) charges cpu pool, not gui pool.
    root = tryout.tryout_root()
    tw.server_enqueue_job(root, "swiftmac", {"job_id": "sw-1", "gates": ["test-swift"], "needs_window": True}, b"s")
    _heartbeat(tryout, tw, "swiftmac", enabled=True, ac_power=True, in_gui_window=True, screen_locked=False,
               gui_secs_remaining=600.0, max_slots=2, ram_gb=16.0, pools={"flat": 0, "cpu": 0, "ios": 0, "gui": 0}, active_jobs=[])
    p_sw_cpu = tryout._probe_host_slot("worker:swiftmac", "~/.greenlight-tryout", "cpu", max_slots=2, needs_window_flag=True)
    p_sw_gui = tryout._probe_host_slot("worker:swiftmac", "~/.greenlight-tryout", "gui", max_slots=1, needs_window_flag=True)
    assert (p_sw_cpu["busy"], p_sw_cpu["active"]) == (False, 1)
    assert (p_sw_gui["busy"], p_sw_gui["active"]) == (True, 1)  # gui max_slots=1 is saturated by overall pending_total=1
    # With max_slots=2 on gui probe (testing pool isolation directly): pending test-swift adds 0 to gui pool_n.
    assert tw.server_job_load(root, "swiftmac", pool="cpu") == {"pending_total": 1, "pending_pool": 1, "claimed_total": 0, "claimed_pool": 0}
    assert tw.server_job_load(root, "swiftmac", pool="gui") == {"pending_total": 1, "pending_pool": 0, "claimed_total": 0, "claimed_pool": 0}

    # Real pull-worker probe path: claimed running ios job is NOT double-counted and does not leak into cpu pool load.
    tw.server_enqueue_job(root, "mbp32", {"job_id": "ios-run", "gates": ["test-ios"], "needs_window": False}, b"s")
    assert tw.server_claim_job(root, "mbp32", "ios-run")["ok"] is True
    _heartbeat(tryout, tw, "mbp32", enabled=True, ac_power=True, in_gui_window=False, screen_locked=False,
               max_slots=2, ram_gb=32.0, pools={"flat": 0, "cpu": 0, "ios": 1, "gui": 0}, active_jobs=["ios-run"])
    p_ios = tryout._probe_host_slot("worker:mbp32", "~/.greenlight-tryout", "ios", max_slots=2)
    p_cpu = tryout._probe_host_slot("worker:mbp32", "~/.greenlight-tryout", "cpu", max_slots=2)
    assert (p_ios["busy"], p_ios["any_busy"], p_ios["active"]) == (False, True, 1)
    assert (p_cpu["busy"], p_cpu["any_busy"], p_cpu["active"]) == (False, True, 0)
    # 32 GiB worker with 1 claimed ios job ties an SSH 16 GiB host with 1 active ios job -> 32 GiB wins by RAM.
    ssh16 = {"host": "mgmt", "reachable": True, "eligible": True, "busy": False, "any_busy": True, "active": 1, "ram_gb": 16.0}
    real_probe_fn = tryout._probe_host_slot
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a, **kw: ssh16 if h == "mgmt" else real_probe_fn(h, *a, **kw)):
        assert tryout.select_remote_host(["mgmt", "worker:mbp32"], {"max_slots": 2}, pool="ios", needs_window=False) == "worker:mbp32"
        # Enqueue 2 genuinely pending ios jobs on worker:mbp32 -> active becomes 3 (1 claimed + 2 pending) and busy=True -> mgmt wins.
        tw.server_enqueue_job(root, "mbp32", {"job_id": "ios-q1", "gates": ["test-ios"], "needs_window": False}, b"s")
        tw.server_enqueue_job(root, "mbp32", {"job_id": "ios-q2", "gates": ["test-ios"], "needs_window": False}, b"s")
        p_ios_q = real_probe_fn("worker:mbp32", "~/.greenlight-tryout", "ios", max_slots=2)
        assert (p_ios_q["busy"], p_ios_q["active"]) == (True, 3)
        assert tryout.select_remote_host(["mgmt", "worker:mbp32"], {"max_slots": 2}, pool="ios", needs_window=False) == "mgmt"

    # Daytime idle worker is preferred over idle desktop mini for windowless jobs.
    _heartbeat(tryout, tw, "macbook", enabled=True, ac_power=True, in_gui_window=False, screen_locked=False, max_slots=2)
    mini_idle = {"host": "mini", "reachable": True, "eligible": True, "busy": False, "any_busy": False}
    real_probe = tryout._probe_host_slot
    with mock.patch.object(tryout, "_is_this_machine", return_value=False), \
         mock.patch.object(tryout, "_probe_host_slot", side_effect=lambda h, *a, **kw: mini_idle if h == "mini" else real_probe(h, *a, **kw)):
        assert tryout.select_remote_host(["mini", "worker:macbook"], {"max_slots": 1}, pool="cpu", needs_window=False) == "worker:macbook"

    # default_worker_max_slots scales to 2 on >=16 GiB / >=8-core Macs and stays 1 on 8 GiB or fewer cores.
    monkeypatch.setattr(tw.sys, "platform", "darwin")
    monkeypatch.setattr(tw.os, "cpu_count", lambda: 12)
    with mock.patch("subprocess.check_output", return_value=str(32 << 30)):
        assert tw.default_worker_max_slots() == 2
    with mock.patch("subprocess.check_output", return_value=str(8 << 30)):
        assert tw.default_worker_max_slots() == 1
    monkeypatch.setattr(tw.os, "cpu_count", lambda: 4)
    with mock.patch("subprocess.check_output", return_value=str(32 << 30)):
        assert tw.default_worker_max_slots() == 1
