"""Tests for scripts/macos_app.py: isolated macOS desktop builds, SwiftPM, background launch, entitlements, release verify, and VMs."""
from __future__ import annotations

import json
import plistlib
import subprocess
import types
from pathlib import Path

import pytest

import ade_basement
import greenlight
import ios
import ios_bridge
import macos_app
import trust


def _cp(argv, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def test_isolated_bundle_id_truncates_long_base_identifier(tmp_path):
    bid = macos_app.isolated_bundle_id("a" * 190, tmp_path / "workbench")

    assert macos_app._ISOLATED_BID_RE.fullmatch(bid)


def test_inspect_isolation_env_and_lifecycle(gl_home, tmp_path):
    # Pure SwiftPM macOS package
    spm = tmp_path / "DeskTool"
    spm.mkdir()
    (spm / "Package.swift").write_text('let pkg = Package(name: "DeskTool", platforms: [.macOS(.v14)])\n')
    assert macos_app.is_macos_project(spm) is True
    info = macos_app.inspect_project(spm)
    assert info["build_system"] == "swiftpm"
    assert ".gl." in info["isolated_bundle_id"]

    env = macos_app.workspace_env(spm)
    assert env["GREENLIGHT_APP_HOME"].endswith(ios.workspace_slug(spm))
    assert ".gl." in env["GREENLIGHT_MACOS_BUNDLE_ID"]

    # .greenlight.json macos config detected by greenlight.needs_mac_reason
    cfg_dir = tmp_path / "MacApp"
    cfg_dir.mkdir()
    (cfg_dir / ".greenlight.json").write_text(json.dumps({"macos": {"scheme": "MacApp", "bundle_id": "dev.acme.macapp"}}))
    assert macos_app.is_macos_project(cfg_dir) is True
    assert greenlight.needs_mac_reason(cfg_dir) == "macOS app"

    # Bundled lifecycles/macos.md loads and round-trips cleanly
    doc = greenlight.lifecycle_doc("acme/macos")
    assert doc["source"] == "bundled"
    assert doc["options"].get("host") == "auto"
    assert any(s["key"] == "verified" for s in doc["stages"])
    assert "macos_app.py" in doc["rules"] and "audit-entitlements" in doc["checklist"]
    md = greenlight.lifecycle_md("macos", doc)
    assert "Options: `host=auto`" in md and "## Rules" in md and "## Checklist" in md


def test_doctor_macos_and_linux(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")
    monkeypatch.setattr(macos_app.shutil, "which", lambda t: "/opt/homebrew/bin/tart" if t == "tart" else None)
    monkeypatch.setattr(
        macos_app.shutil,
        "disk_usage",
        lambda _p: types.SimpleNamespace(total=500 * 10**9, used=100 * 10**9, free=400 * 10**9),
    )

    def fake_run(argv, **_kw):
        if argv[:2] == ["xcode-select", "-p"]:
            return _cp(argv, 0, "/Applications/Xcode.app/Contents/Developer\n")
        if argv[:2] == ["swiftc", "--version"]:
            return _cp(argv, 0, "Apple Swift version 6.0\n")
        if argv[:2] == ["DevToolsSecurity", "-status"]:
            return _cp(argv, 0, "Developer mode is currently enabled.\n")
        if argv[:2] == ["security", "find-identity"]:
            return _cp(
                argv,
                0,
                '  1) ' + 'A' * 40 + ' "Apple Development: Dev (TEAM1)"\n'
                '  2) ' + 'B' * 40 + ' "Developer ID Application: Dev (TEAM1)"\n',
            )
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)
    doc = macos_app.doctor(tmp_path)
    assert doc["ok"] is True
    by = {c["name"]: c for c in doc["checks"]}
    assert by["swiftc"]["ok"] is True
    assert by["devtools_security"]["state"] == "enabled"
    assert by["signing_certs"]["state"] == "stable" and by["signing_certs"]["dist_count"] == 1
    assert by["vm_runner"]["tool"] == "tart"

    # Linux unconfigured and configured bridge
    monkeypatch.setattr(macos_app.sys, "platform", "linux")
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    unconf = macos_app.doctor(tmp_path)
    assert {c["name"]: c for c in unconf["checks"]}["mac_bridge"]["state"] == "unconfigured"

    monkeypatch.setenv("GREENLIGHT_MACOS_HOST", "studio-mac")
    monkeypatch.setattr(ios_bridge, "status", lambda _h, _w=".", **_kw: {"ok": True})
    conf = macos_app.doctor(tmp_path)
    assert {c["name"]: c for c in conf["checks"]}["mac_bridge"]["ok"] is True


def test_swiftpm_and_xcode_build_test_run_snap_stop_cleanup(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")

    # 1) Pure SwiftPM build & test
    spm = tmp_path / "SpmTool"
    spm.mkdir()
    (spm / "Package.swift").write_text('let pkg = Package(name: "SpmTool", platforms: [.macOS(.v14)])\n')

    def fake_spm(argv, **_kw):
        if argv[:2] == ["swift", "build"]:
            return _cp(argv, 0, "Build complete!\n")
        if argv[:2] == ["swift", "test"]:
            return _cp(argv, 0, "Test run with 3 tests passed after 0.12 seconds.\n")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_spm)
    sb = macos_app.build_app(spm)
    assert sb["ok"] is True and sb["build_system"] == "swiftpm"
    st = macos_app.test_app(spm, only="CoreTests")
    assert st["ok"] is True and st["tests"]["passed"] == 3
    sr = macos_app.run_app(spm)
    assert sr["ok"] is False and "swiftpm" in sr["error"]

    # 2) Xcode macOS desktop app build, test, isolated background run, snap, stop, cleanup
    ws = tmp_path / "DeskApp"
    ws.mkdir()
    (ws / "DeskApp.xcodeproj").mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"macos": {"scheme": "DeskApp", "bundle_id": "dev.acme.desk"}}))
    trust.allow(str(ws))  # approve fixture repo config (macos is now trust-gated)
    dd = macos_app.derived_dir(ws)
    iso_bid = macos_app.isolated_bundle_id("dev.acme.desk", ws)
    app_bundle = dd / "Build" / "Products" / "Debug" / "DeskApp.app"
    (app_bundle / "Contents" / "MacOS").mkdir(parents=True)
    (app_bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": iso_bid}))

    running = [True]
    opened_argv = []
    killed = []

    def fake_mac(argv, **_kw):
        if argv[0] == "xcodebuild" and "-list" in argv:
            return _cp(argv, 0, json.dumps({"project": {"schemes": ["DeskApp"]}}))
        if argv[0] == "xcodebuild" and "build" in argv:
            assert f"PRODUCT_BUNDLE_IDENTIFIER={iso_bid}" in argv
            return _cp(argv, 0, "** BUILD SUCCEEDED **\n")
        if argv[0] == "xcodebuild" and "test" in argv:
            return _cp(argv, 0, "Executed 4 tests, with 0 failures (0 unexpected) in 0.30 (0.35) seconds\n** TEST SUCCEEDED **\n")
        if argv[0] == "/usr/bin/open":
            opened_argv.extend(argv)
            running[0] = True
            return _cp(argv, 0, "")
        if argv[:2] == ["/bin/ps", "-axo"]:
            return _cp(argv, 0, f"  7777 {app_bundle}/Contents/MacOS/DeskApp\n" if running[0] else "")
        if argv[0] == "/usr/bin/python3":
            return _cp(argv, 0, "99123\n")
        if argv[0] == "/usr/sbin/screencapture":
            Path(argv[-1]).write_bytes(b"\x89PNG\r\n\x1a\nshot")
            return _cp(argv, 0, "")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_mac)
    monkeypatch.setattr(ios, "crash_reports_dir", lambda: tmp_path / "no-crashes")
    monkeypatch.setattr(ios, "run_gl_sim", lambda args: {"ok": True, "window_id": 99123} if args[:1] == ["window-id"] else {"ok": True, "args": args})
    monkeypatch.setattr(macos_app.os, "kill", lambda pid, _sig: (killed.append(pid), running.__setitem__(0, False)))

    xb = macos_app.build_app(ws)
    assert xb["ok"] is True and xb["bundle_id"] == iso_bid
    xt = macos_app.test_app(ws, only="DeskTests")
    assert xt["ok"] is True and xt["tests"]["passed"] == 4

    xr = macos_app.run_app(ws, launch_args=["--demo"])
    assert xr["ok"] is True and xr["background"] is True and xr["bundle_id"] == iso_bid
    assert "-g" in opened_argv and "--uitest" in opened_argv and "--demo" in opened_argv

    # Non-focus-stealing window snap (also verifies variant path traversal is sanitized)
    import hook_relay
    (gl_home / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(ws))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    relay_sock = hook_relay.listen()
    assert relay_sock is not None
    try:
        sn = macos_app.snap_windows(ws, variants=["light", "dark"], name="main")
        assert [event["event"] for event in hook_relay.receive(relay_sock)] == ["artifact"]
    finally:
        hook_relay.close(relay_sock)
    assert sn["ok"] is True and sn["window_id"] == 99123
    assert Path(sn["evidence"]).is_file() and "main-dark.png" in Path(sn["evidence"]).read_text()

    # Non-isolated hardcoded CFBundleIdentifier is rejected by run_app
    (app_bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.real.prod"}))
    bad_run = macos_app.run_app(ws)
    assert bad_run["ok"] is False and "not worktree-isolated" in bad_run["error"]
    (app_bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": iso_bid}))

    # Stop kills only this worktree's PID
    st_res = macos_app.stop_app(ws)
    assert st_res["ok"] is True and 7777 in st_res["stopped"] and 7777 in killed

    # ade_basement.launch injects macOS isolation env vars
    tmux_calls = []
    monkeypatch.setattr(ade_basement, "outside", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: tmux_calls.append(args) or "%2")
    ade_basement.launch(str(ws), "claude", "check")
    new_sess = next(c for c in tmux_calls if c and c[0] == "new-session")
    assert f"GREENLIGHT_MACOS_BUNDLE_ID={iso_bid}" in new_sess

    # Cleanup wipes data & derived dirs and record; prune_orphans cleans stale dirs
    cln = macos_app.cleanup_workspace(ws)
    assert cln["ok"] is True and cln["had_record"] is True
    assert not macos_app.data_dir(ws).exists()

    gone = tmp_path / "deleted-wt"
    macos_app.save_workspace_record(gone, {"bundle_id": "dev.acme.gl.deleted"})
    orphan = macos_app.macos_root() / "derived" / "orphan-00000000"
    orphan.mkdir(parents=True)
    pruned = macos_app.prune_orphans()
    assert str(gone.resolve()) in pruned["removed_records"]
    assert "derived/orphan-00000000" in pruned["removed_dirs"]


def test_prune_keeps_live_worktree_whose_name_has_no_slug_characters(gl_home, tmp_path):
    """The store's record slug and the folder names must agree, or prune deletes a live worktree's data."""
    ws = tmp_path / "\u65e5\u672c"  # sanitizes to an empty name, so the slug uses its fallback word
    ws.mkdir()
    rec = macos_app.save_workspace_record(ws, {"bundle_id": "dev.acme.gl.nonlatin"})
    assert rec["slug"] == ios.workspace_slug(ws) and rec["slug"].startswith("workspace-")
    data, derived = macos_app.data_dir(ws), macos_app.derived_dir(ws)
    data.mkdir(parents=True)
    derived.mkdir(parents=True)
    pruned = macos_app.prune_orphans()
    assert pruned["removed_dirs"] == [] and data.is_dir() and derived.is_dir()


def test_prune_keeps_live_worktree_whose_stored_slug_predates_the_fallback_fix(gl_home, tmp_path):
    """A record saved under #478 stored "ws-<hash>"; its folders are "workspace-<hash>" and must survive prune."""
    ws = tmp_path / "\u65e5\u672c"
    ws.mkdir()
    real = ios.workspace_slug(ws)
    old = "ws-" + real.rsplit("-", 1)[1]
    rec = macos_app.save_workspace_record(ws, {"bundle_id": "dev.acme.gl.oldslug", "slug": old})
    assert rec["slug"] == old != real
    data, derived = macos_app.data_dir(ws), macos_app.derived_dir(ws)
    data.mkdir(parents=True)
    derived.mkdir(parents=True)
    pruned = macos_app.prune_orphans()
    assert pruned["removed_dirs"] == [] and data.is_dir() and derived.is_dir()


def test_audit_entitlements_verify_release_vm_test_and_cli(gl_home, git_repo, tmp_path, monkeypatch, capsys):
    repo = git_repo("ent-app")
    ent = repo / "Desk.entitlements"
    ent.write_bytes(plistlib.dumps({"com.apple.security.app-sandbox": True}))
    subprocess.run(["git", "-C", str(repo), "add", "Desk.entitlements"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "sandbox on"], check=True)

    clean = macos_app.audit_entitlements(repo, base_ref="HEAD")
    assert clean["ok"] is True and clean["findings"] == []

    # Disable sandbox + enable risky Hardened Runtime relaxation + temp exception
    ent.write_bytes(
        plistlib.dumps({
            "com.apple.security.app-sandbox": False,
            "com.apple.security.cs.disable-library-validation": True,
            "com.apple.security.temporary-exception.files.home-relative-path.read-only": ["/tmp"],
        })
    )
    bad = macos_app.audit_entitlements(repo, base_ref="HEAD")
    assert bad["ok"] is False
    keys = {f["key"] for f in bad["findings"]}
    assert "com.apple.security.app-sandbox" in keys
    assert "com.apple.security.cs.disable-library-validation" in keys
    assert any(f["severity"] == "blocker" for f in bad["findings"])

    # verify_release on a mock .app bundle
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")
    bundle = tmp_path / "Release.app"
    (bundle / "Contents" / "MacOS").mkdir(parents=True)
    (bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.acme.rel"}))
    (bundle / "Contents" / "MacOS" / "Release").write_bytes(b"bin")

    def fake_rel(argv, **_kw):
        if argv[0] == "/usr/bin/lipo":
            return _cp(argv, 0, "arm64 x86_64\n")
        if argv[0] == "tart":
            return _cp(argv, 0, json.dumps([{"Name": "greenlight-macos-base"}]))
        return _cp(argv, 0, "ok\n")

    monkeypatch.setattr(ios, "_run", fake_rel)
    rel = macos_app.verify_release(bundle)
    assert rel["ok"] is True and rel["universal"] is True and rel["stapled"] is True

    # vm_test check & run + CLI regression (dest="vm_cmd" and vm_test.sh --run + GREENLIGHT_VM_IMAGE contract)
    monkeypatch.setattr(macos_app.shutil, "which", lambda t: "/opt/homebrew/bin/tart" if t == "tart" else None)
    vm_calls = []

    def fake_rel_vm(argv, **kw):
        vm_calls.append((argv, kw.get("env") or {}))
        return fake_rel(argv, **kw)

    monkeypatch.setattr(ios, "_run", fake_rel_vm)
    vm_chk = macos_app.vm_test(repo, check_only=True)
    assert vm_chk["ok"] is True and vm_chk["base_image_ready"] is True
    vm_run = macos_app.vm_test(repo, cmd="scripts/vm_hid_smoke.sh")
    assert vm_run["ok"] is True and vm_run["runner"] == "tart"
    assert "--run" in vm_calls[-1][0] and vm_calls[-1][1].get("GREENLIGHT_VM_IMAGE") == "greenlight-macos-base"

    assert macos_app.main(["vm-test", "--cwd", str(repo), "--check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["base_image_ready"] is True
    assert macos_app.main(["vm-test", "--cwd", str(repo), "--cmd", "scripts/vm_hid_smoke.sh", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # CLI paths
    assert macos_app.main(["audit-entitlements", str(repo), "--base", "HEAD", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert macos_app.main(["inspect", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(repo.resolve())

    # Linux without mac_host raises helpful error
    monkeypatch.setattr(macos_app.sys, "platform", "linux")
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    with pytest.raises(RuntimeError, match="macOS desktop build/run commands require macOS"):
        macos_app.build_app(repo)

    # PID-scoped macOS AX ui_action (ax-check, tree, press, set-value, not running)
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "run_gl_sim", lambda args: {"ok": True, "args": args})
    assert macos_app.ui_action("ax-check", repo)["args"] == ["check"]
    assert macos_app.ui_action("tree", repo)["ok"] is False
    macos_app.save_workspace_record(repo, {"app_path": str(bundle), "bundle_id": "dev.acme.rel"})
    monkeypatch.setattr(macos_app, "_pids_for_app", lambda _p: [4242])
    assert macos_app.ui_action("tree", repo)["args"][:3] == ["tree", "--pid", "4242"]
    assert macos_app.ui_action("press", repo, {"id": "save-btn"})["args"][:3] == ["press", "--pid", "4242"]
    assert macos_app.ui_action("set-value", repo, {"label": "Title", "text": "Hi"})["args"][:3] == ["set-value", "--pid", "4242"]
    with pytest.raises(ValueError):
        macos_app.ui_action("press", repo, {})


def test_configured_mac_host_wins_on_a_mac(gl_home, tmp_path, monkeypatch):
    """A Mac with `macos.mac_host` set sends build/run/stop/ui/snap/cleanup to that host instead of locally."""
    repo = tmp_path / "MacApp"
    repo.mkdir()
    (repo / ".greenlight.json").write_text(json.dumps({"macos": {"scheme": "MacApp", "mac_host": "mini"}}))
    (gl_home / "config.json").write_text(json.dumps({"macos": {"mac_host": "mini"}}))
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST", raising=False)
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    monkeypatch.setattr(macos_app.socket, "gethostname", lambda: "laptop.local")
    monkeypatch.setattr(macos_app.socket, "getaddrinfo", lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.5", 0))])
    monkeypatch.setattr(macos_app, "_ssh_hostname", lambda alias: {"mini": "192.168.1.20", "me": "10.0.0.5"}.get(alias, ""))
    calls = []
    monkeypatch.setattr(ios_bridge, "run_remote", lambda host, ws, args, **kw: calls.append((host, args[0])) or {"ok": True, "remote": host})
    monkeypatch.setattr(ios_bridge, "cleanup_mirror", lambda host, ws: {"ok": True})
    assert macos_app.resolve_mac_host(repo) == "mini"
    assert macos_app.run_app(repo)["remote"] == "mini"
    assert macos_app.build_app(repo)["remote"] == "mini"
    assert macos_app.stop_app(repo)["remote"] == "mini"
    assert macos_app.ui_action("tree", repo)["remote"] == "mini"
    assert macos_app.snap_windows(repo)["remote"] == "mini"
    assert macos_app.cleanup_workspace(repo)["ok"] is True
    assert [c[1] for c in calls] == ["run", "build", "stop", "ui", "snap", "cleanup"]

    # Explicit mac_host="local" on run_app stays local for internal build_app/stop_app too (no remote leak).
    local_builds = []
    monkeypatch.setattr(macos_app, "build_app", lambda ws, **kw: local_builds.append(kw.get("mac_host")) or {"ok": False, "error": "stub"})
    assert macos_app.run_app(repo, mac_host="local")["ok"] is False
    assert local_builds == ["local"] and len(calls) == 6

    # The remote side (and an explicit opt-out) runs locally: no ssh loop back to itself, even for missing dirs.
    monkeypatch.setenv("GREENLIGHT_MACOS_HOST", "local")
    assert macos_app.resolve_mac_host(repo) == ""
    assert macos_app.stop_app(repo) == {"ok": True, "stopped": [], "path": ios.canonical_ws_path(repo)}
    assert macos_app.cleanup_workspace(tmp_path / "already-deleted")["ok"] is True
    monkeypatch.delenv("GREENLIGHT_MACOS_HOST")
    assert macos_app.resolve_mac_host(repo, "laptop") == ""
    assert macos_app.is_this_machine("LAPTOP.lan") and macos_app.is_this_machine("alice@localhost")
    assert macos_app.is_this_machine("alice@127.0.0.1") and not macos_app.is_this_machine("127.example.com")
    assert not macos_app.is_this_machine("mini")
    assert len(calls) == 6


def test_mac_host_review_fixes_on_a_mac(gl_home, tmp_path, monkeypatch):
    """#307 review: alias back to this Mac, iOS-only host, verify-release, doctor and stop on a Mac."""
    repo = tmp_path / "MacApp"
    repo.mkdir()
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")
    for v in ("GREENLIGHT_MACOS_HOST", "GREENLIGHT_IOS_HOST"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(macos_app.socket, "gethostname", lambda: "Mac-mini.west")
    monkeypatch.setattr(macos_app.socket, "getaddrinfo", lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.5", 0))])
    aliases = {"mini": "mac-mini.west", "minip": "10.0.0.5", "buildbox": "192.168.1.30"}
    monkeypatch.setattr(macos_app, "_ssh_hostname", lambda alias: aliases.get(alias, ""))
    calls = []
    monkeypatch.setattr(ios_bridge, "run_remote", lambda host, ws, args, **kw: calls.append((host, args[0])) or {"ok": True, "remote": host})
    monkeypatch.setattr(ios_bridge, "status", lambda host, ws, **kw: {"ok": False})

    # On the mini, its own alias (by name or by address) is this machine: no ssh to itself.
    assert macos_app.is_this_machine("mini") and macos_app.is_this_machine("me@minip")
    assert not macos_app.is_this_machine("buildbox")
    (gl_home / "config.json").write_text(json.dumps({"macos": {"mac_host": "mini"}}))
    assert macos_app.resolve_mac_host(repo) == ""

    # An iOS-only build box doesn't take desktop work on a Mac (it still does off a Mac).
    (gl_home / "config.json").write_text(json.dumps({"ios": {"mac_host": "buildbox"}}))
    assert macos_app.resolve_mac_host(repo) == ""
    monkeypatch.setattr(macos_app.sys, "platform", "linux")
    assert macos_app.resolve_mac_host(repo) == "buildbox"
    monkeypatch.setattr(macos_app.sys, "platform", "darwin")

    # verify-release checks the bundle on this Mac unless --mac names a host.
    (gl_home / "config.json").write_text(json.dumps({"macos": {"mac_host": "buildbox"}}))
    assert "not a valid macOS .app bundle" in macos_app.verify_release(tmp_path / "Nope.app")["error"]
    assert macos_app.verify_release(tmp_path / "Nope.app", mac_host="buildbox")["remote"] == "buildbox"

    # doctor checks the host the work goes to.
    monkeypatch.setattr(macos_app.ios, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    bridge = [c for c in macos_app.doctor(repo)["checks"] if c["name"] == "mac_bridge"]
    assert bridge == [{"name": "mac_bridge", "ok": False, "state": "unreachable"}]

    # stop reaches the remote copy and a copy still running here.
    bundle = tmp_path / "MacApp.app"
    macos_app.save_workspace_record(repo, {"app_path": str(bundle), "bundle_id": "dev.acme.app"})
    live = {4242}
    monkeypatch.setattr(macos_app, "_pids_for_app", lambda _p: sorted(live))
    monkeypatch.setattr(macos_app.os, "kill", lambda pid, _sig: live.discard(pid))
    res = macos_app.stop_app(repo)
    assert res["remote"] == "buildbox" and res["stopped_here"] == [4242] and not live
    assert [c[1] for c in calls] == ["verify-release", "stop"]
