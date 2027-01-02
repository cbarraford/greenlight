"""Tests for scripts/ios.py and its Greenlight integrations (lifecycle, doctor, verify screenshots, cleanup, basement)."""
from __future__ import annotations

import http.client
import json
import plistlib
import re
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

import ade_basement
import diag
import greenlight
import ios
import trust


def _cp(argv, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def _sim_list_json(devices=None):
    devs = devices if devices is not None else [
        {"udid": "BASE-16", "name": "iPhone 16", "state": "Shutdown", "isAvailable": True},
        {"udid": "BASE-SE", "name": "iPhone SE (3rd generation)", "state": "Shutdown", "isAvailable": True},
    ]
    return json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-2": devs}})


# ---- Project discovery, scaffolding & bootstrap


def test_scaffold_inspect_and_needs_mac(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(ios.shutil, "which", lambda _tool: None)
    dest = tmp_path / "PulseApp"
    res = ios.scaffold_app("PulseApp", dest_dir=dest, bundle_id="dev.acme.pulse", min_ios="18.0", init_git=True)
    assert res["ok"] is True
    assert res["bundle_id"] == "dev.acme.pulse"
    assert (dest / "project.yml").is_file()
    assert (dest / "Sources" / "PulseAppApp.swift").is_file()
    assert (dest / "Sources" / "ContentView.swift").is_file()
    assert (dest / "Tests" / "PulseAppTests.swift").is_file()
    assert (dest / "UITests" / "PulseAppUITests.swift").is_file()
    assert (dest / ".greenlight.json").is_file()
    assert (dest / ".git").is_dir()

    info = ios.inspect_project(dest)
    assert info["is_ios"] is True
    assert info["generator"] == "xcodegen"
    assert info["scheme"] == "PulseApp"
    assert info["bundle_id"] == "dev.acme.pulse"
    assert info["deployment_target"] == "18.0"
    assert greenlight.needs_mac_reason(dest) in ("Xcode project", "GUI tests")

    # Invalid names & non-empty target refusal
    with pytest.raises(ValueError):
        ios.scaffold_app("123bad", dest_dir=tmp_path / "bad")
    with pytest.raises(ValueError):
        ios.scaffold_app("GoodApp", dest_dir=tmp_path / "badplat", platform="windows")
    with pytest.raises(RuntimeError):
        ios.scaffold_app("PulseApp", dest_dir=dest)

    # Multiplatform (iOS + macOS) scaffolding creates AppIsolation.swift + entitlements
    multi_dir = tmp_path / "UniversalApp"
    multi = ios.scaffold_app("UniversalApp", dest_dir=multi_dir, platform="multiplatform", bundle_id="dev.acme.univ")
    assert multi["ok"] is True and multi["platform"] == "multiplatform"
    assert (multi_dir / "Sources" / "AppIsolation.swift").is_file()
    assert (multi_dir / "UniversalApp.entitlements").is_file()
    multi_cfg = json.loads((multi_dir / ".greenlight.json").read_text())
    assert "ios" in multi_cfg and "macos" in multi_cfg


def test_inspect_xcodeproj_spm_and_greenlight_json(gl_home, tmp_path, monkeypatch):
    # .xcodeproj + shared scheme
    proj_dir = tmp_path / "legacy"
    scheme_dir = proj_dir / "Demo.xcodeproj" / "xcshareddata" / "xcschemes"
    scheme_dir.mkdir(parents=True)
    (scheme_dir / "DemoApp.xcscheme").write_text("<Scheme/>")
    (proj_dir / "Demo.xctestplan").write_text("{}")
    info = ios.inspect_project(proj_dir)
    assert info["is_ios"] is True
    assert info["project"] == "Demo.xcodeproj"
    assert "DemoApp" in info["schemes"]
    assert info["test_plans"] == ["Demo.xctestplan"]

    # Pure SwiftPM iOS package
    spm_dir = tmp_path / "spm"
    spm_dir.mkdir()
    (spm_dir / "Package.swift").write_text('let pkg = Package(name: "Kit", platforms: [.iOS(.v17)])\n')
    assert ios.is_ios_project(spm_dir) is True

    # Non-iOS directory stays is_ios=False even with global GREENLIGHT_IOS_HOST configured
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GREENLIGHT_IOS_HOST", "global-mac")
    assert ios.inspect_project(plain)["is_ios"] is False
    monkeypatch.delenv("GREENLIGHT_IOS_HOST")
    assert ios.is_ios_project(plain) is False
    (plain / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "Custom", "mac_host": "my-mac"}}))
    assert ios.is_ios_project(plain) is True
    assert greenlight.needs_mac_reason(plain) == "iOS app"
    assert ios.load_ios_config(plain) == {}  # unapproved repo ios config is held back
    trust.allow(str(plain))  # approve fixture repo config (ios is now trust-gated)
    assert ios.load_ios_config(plain)["mac_host"] == "my-mac"

    # Global repo_hosts excludes bundled ios.md / macos.md templates
    import dash

    rh = dash.repo_hosts([])
    assert "ios" not in rh and "macos" not in rh

    # Remote UI boolean flags serialize cleanly (--clear omitted when False, flag-only when True)
    assert ios._serialize_ui_args("status-bar", {"clear": False, "time": "9:41", "out": "/local/x.png"}) == ["status-bar", "--time", "9:41"]
    assert ios._serialize_ui_args("status-bar", {"clear": True}) == ["status-bar", "--clear"]

    # verify_html rejects external/data URL schemes in screenshots
    rec_url = greenlight.verify_record("acme/sec", 9, "pass", sha="1234567", screenshots=["https://evil.test/x.png", "data:image/png;base64,AAA"])
    assert "evil.test" not in Path(rec_url["evidence"]).read_text()

    # macOS xcodebuild -list -json discovery
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 0, json.dumps({"project": {"schemes": ["LiveScheme"]}})))
    live_info = ios.inspect_project(proj_dir)
    assert "LiveScheme" in live_info["schemes"]


def test_a_bundle_id_that_is_a_build_setting_is_unknown_until_the_config_says_it(gl_home, tmp_path):
    root = tmp_path / "phone"
    (root / "Greenlight.xcodeproj").mkdir(parents=True)
    (root / "project.yml").write_text("name: App\noptions:\n  bundleIdPrefix: com.other\n"
                                      "targets:\n  App:\n    settings:\n      base:\n        PRODUCT_BUNDLE_IDENTIFIER: $(GL_BUNDLE_ID)\n")
    assert ios.inspect_project(root)["bundle_id"] == ""  # so crashes are matched by the app's name, not by a wrong ID
    (root / ".greenlight.json").write_text('{"ios": {"bundle_id": "org.example.app"}}')
    trust.allow(str(root))  # approve fixture repo config (ios is now trust-gated)
    assert ios.find_crashes(root)["bundle_id"] == "org.example.app"


def test_this_repos_iphone_app_says_its_bundle_id():
    app = Path(__file__).resolve().parent.parent / "ios"
    said = json.loads((app / ".greenlight.json").read_text())["ios"]["bundle_id"]
    assert f"GL_BUNDLE_ID = {said}\n" in (app / "Config/App.xcconfig").read_text()


def test_a_ui_suite_gets_an_hour(gl_home, tmp_path, monkeypatch):
    (tmp_path / "App.xcodeproj").mkdir()
    limits = {}
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "ensure_simulator", lambda *_, **__: {"udid": "U"})
    monkeypatch.setattr(ios, "_run", lambda argv, timeout=300, **_: limits.update({argv[-1]: timeout}) or _cp(argv))
    ios.test_app(tmp_path, scheme="App")
    assert limits["test"] == 3600


def test_a_suite_can_ask_for_longer_and_for_a_limit_on_each_test(gl_home, tmp_path, monkeypatch):
    (tmp_path / "App.xcodeproj").mkdir()
    ran = []
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "ensure_simulator", lambda *_, **__: {"udid": "U"})
    monkeypatch.setattr(ios, "_run", lambda argv, timeout=300, **_: ran.append((argv, timeout)) or _cp(argv))
    def test(*more):
        ran.clear()
        ios.main(["test", "--cwd", str(tmp_path), "--scheme", "App", *more, "--json"])
        return next((" ".join(argv), secs) for argv, secs in ran if argv[-1] == "test")
    argv, secs = test()
    assert secs == 3600 and "-test-timeouts-enabled" not in argv
    argv, secs = test("--each-test-secs", "1200", "--suite-secs", "10800")
    assert secs == 10800 and argv.endswith("-test-timeouts-enabled YES -default-test-execution-time-allowance 1200 "
                                           "-maximum-test-execution-time-allowance 1200 test")
    with pytest.raises(ValueError, match="suite-secs"):
        ios.test_app(tmp_path, scheme="App", suite_secs=0)


def _http_call(url, method, path, body=None, headers=None):
    port = int(url.rsplit(":", 1)[1])
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, resp.getheader("ETag") or "", (json.loads(raw) if raw else {})
    finally:
        conn.close()


def _wait_parked(ctrl_url, want, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _http_call(ctrl_url, "POST", "/state", {})[2]["parked"] == want:
            return
        time.sleep(0.02)
    raise AssertionError(f"expected parked == {want}")


def test_phone_fixture_holds_only_the_requested_reply(tmp_path):
    import ios_fixture

    worker, ctrl_url = ios_fixture._spawn_host_worker("studio", ios_fixture._make_owned_home(tmp_path, "studio"))

    def ctrl(what, body=None):
        code, _, doc = _http_call(ctrl_url, "POST", f"/{what}", body or {})
        assert code == 200, doc
        return doc

    def pair():
        c = ctrl("reset")
        code, _, doc = _http_call(c["url"], "POST", "/v1/pair", {"code": c["code"], "name": "A"})
        assert code == 200, doc
        return c["url"], {"Authorization": f"Bearer {doc['token']}"}

    def start_held(api_url, method, path, hdrs, body=None):
        out: list[tuple[int, str, dict]] = []
        t = threading.Thread(target=lambda: out.append(_http_call(api_url, method, path, body=body, headers=hdrs)), daemon=True)
        t.start()
        _wait_parked(ctrl_url, 1)
        assert t.is_alive()
        return t, out

    try:
        api_url, auth = pair()

        # /v1/questions 200 held; unrelated /v1/chief 200 and /v1/questions 503 pass through.
        ctrl("late", {"path": "/v1/questions"})
        t, out = start_held(api_url, "GET", "/v1/questions", auth)
        assert _http_call(api_url, "GET", "/v1/chief", headers=auth)[0] == 200
        ctrl("fail", {"path": "/v1/questions"})
        assert _http_call(api_url, "GET", "/v1/questions", headers=auth)[0] == 503
        assert t.is_alive()
        ctrl("late", {"on": "no"})
        t.join(timeout=5)
        assert out[0][0] == 200 and out[0][1]
        q_etag = out[0][1]
        _wait_parked(ctrl_url, 0)

        # /v1/questions 304 (real If-None-Match) is also held until released.
        ctrl("late", {"path": "/v1/questions"})
        t, out = start_held(api_url, "GET", "/v1/questions", auth | {"If-None-Match": q_etag})
        ctrl("late", {"on": "no"})
        t.join(timeout=5)
        assert out[0][0] == 304
        _wait_parked(ctrl_url, 0)

        # Default /v1/chief holds 200 (letting /v1/questions pass), does not hold 304, and reset clears it.
        ctrl("late")
        t, out = start_held(api_url, "GET", "/v1/chief", auth)
        assert _http_call(api_url, "GET", "/v1/questions", headers=auth)[0] == 200
        ctrl("late", {"on": "no"})
        t.join(timeout=5)
        assert out[0][0] == 200 and out[0][1]
        c_etag = out[0][1]
        _wait_parked(ctrl_url, 0)
        ctrl("late")
        assert _http_call(api_url, "GET", "/v1/chief", headers=auth | {"If-None-Match": c_etag})[0] == 304
        api_url, auth = pair()
        assert _http_call(api_url, "GET", "/v1/chief", headers=auth)[0] == 200

        # /v1/chief/send holds real fail_tell 500 (letting /v1/chief pass) and does not hold a 200 send.
        ctrl("late", {"path": "/v1/chief/send"})
        ctrl("fail_tell")
        t, out = start_held(api_url, "POST", "/v1/chief/send", auth, {"id": "msg-0001", "text": "Look at search"})
        assert _http_call(api_url, "GET", "/v1/chief", headers=auth)[0] == 200
        ctrl("late", {"on": "no"})
        t.join(timeout=5)
        assert out[0][0] == 500
        _wait_parked(ctrl_url, 0)
        ctrl("late", {"path": "/v1/chief/send"})
        assert _http_call(api_url, "POST", "/v1/chief/send", {"id": "msg-0002", "text": "Where are we?"}, headers=auth)[0] == 200
        assert ctrl("state")["parked"] == 0
    finally:
        ios_fixture._stop_workers([worker])


def test_the_whole_iphone_suite_fits_its_limits():
    """A UI test takes 63 s on the test Mac (the median), and the limit leaves half as much again for the build and a busy Mac.
    The gate must outlast it, or a stuck run leaves no log."""
    import ios_fixture
    import tryout
    repo = Path(__file__).resolve().parent.parent
    tests = sum(len(re.findall(r"^    func test\w+\(\)", f.read_text(), re.M)) for f in (repo / "ios/GreenlightUITests").glob("*.swift"))
    assert tests, "no test found: has their form changed?"
    assert tests * 90 <= ios_fixture.SUITE_SECS, "raise SUITE_SECS (tests/ios_fixture.py) and gate_secs (.greenlight-tryout.json), or drop tests"
    asked = json.loads((repo / ".greenlight-tryout.json").read_text())
    assert tryout.gate_secs(asked, "test-ios") == asked["gate_secs"]["test-ios"] >= ios_fixture.SUITE_SECS + 300


def test_a_remote_mac_gets_the_suites_limits_too_and_ssh_outlasts_them(gl_home, tmp_path, monkeypatch):
    import ios_bridge
    ran = []
    monkeypatch.setattr(ios.sys, "platform", "linux")
    monkeypatch.setattr(ios_bridge, "sync_to_mac", lambda *_: {"ok": True, "remote_path": "/w"})
    monkeypatch.setattr(ios_bridge, "_ssh_run", lambda _host, cmd, timeout=0, **_: ran.append((cmd, timeout)) or subprocess.CompletedProcess([], 0, b'{"ok": false}', b""))
    ios.test_app(tmp_path, mac_host="builder-mac")
    ios.test_app(tmp_path, mac_host="builder-mac", each_test_secs=60, suite_secs=7200)
    ios.build_app(tmp_path, mac_host="builder-mac")
    assert [secs for _, secs in ran] == [4200, 7800, 1200]
    assert "--suite-secs" not in ran[0][0] and "--each-test-secs 60 --suite-secs 7200" in ran[1][0]


def test_only_the_push_tests_restart_springboard():
    """They wait for it to come back. A restart anywhere else leaves the next test's app launch to freeze XCTest."""
    ui = Path(__file__).resolve().parent.parent / "ios/GreenlightUITests"
    uses = {(f.name, line.strip()) for f in ui.glob("*.swift") for line in f.read_text().splitlines() if "com.apple.springboard" in line}
    home = "AnswersOnHome.swift"  # adds a widget to the Home Screen, so it presses SpringBoard's buttons
    assert [line for name, line in uses if name == home] == ['private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")']
    assert not re.search(r"\bphone\s*\.\s*(terminate|launch|activate)\b", (ui / home).read_text()), "it may not restart SpringBoard"
    runway = "RunwayOnHome.swift"  # so does this one, which never stops or starts any app by hand
    assert [line for name, line in uses if name == runway] == ['private let phone = XCUIApplication(bundleIdentifier: "com.apple.springboard")']
    assert not re.search(r"\.\s*(terminate|launch|activate)\b", (ui / runway).read_text()), "it may not restart SpringBoard"
    others = [line for name, line in uses if name not in ("Notifications.swift", home, runway)]
    assert any(name == "Notifications.swift" for name, _ in uses) and all('"com.apple.springboard").statusBars' in line for line in others), others  # measuring its status bar is fine


def test_a_command_that_times_out_keeps_its_output():
    p = ios._run(["sh", "-c", "echo Test Case started; exec sleep 30"], timeout=1)
    assert p.returncode == 124 and p.stdout == "Test Case started\n" and "timed out after 1s" in p.stderr


def test_bootstrap_copies_files_safely_and_runs_generator(gl_home, git_repo, tmp_path, monkeypatch):
    main = git_repo("ios-main")
    (main / "project.yml").write_text("name: Demo\n")
    (main / ".greenlight.json").write_text(json.dumps({"ios": {"copy_files": ["Config/Secrets.xcconfig", "missing.plist"]}}))
    (main / "Config").mkdir()
    (main / "Config" / "Secrets.xcconfig").write_text("API_KEY = test\n")
    subprocess.run(["git", "-C", str(main), "add", "project.yml", ".greenlight.json"], check=True)
    subprocess.run(["git", "-C", str(main), "commit", "-q", "-m", "init"], check=True)
    trust.allow(str(main))  # approve main repo config (ios is now trust-gated)

    wt = tmp_path / "ios-wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "feat/x", str(wt)], check=True)

    ran = []

    def fake_run(argv, cwd=None, **_kw):
        ran.append((argv, str(cwd)))
        if argv[:2] == ["xcodegen", "generate"]:
            (Path(cwd) / "Demo.xcodeproj").mkdir(exist_ok=True)
            return _cp(argv, 0, "Generated")
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True)

    monkeypatch.setattr(ios.shutil, "which", lambda tool: "/opt/homebrew/bin/xcodegen" if tool == "xcodegen" else None)
    monkeypatch.setattr(ios, "_run", fake_run)

    res = ios.bootstrap_worktree(wt)
    assert res["ok"] is True
    assert "Config/Secrets.xcconfig" in res["copied"]
    assert "missing.plist" in res["skipped"]
    assert res["generated"] == ["xcodegen"]
    assert (wt / "Config" / "Secrets.xcconfig").read_text() == "API_KEY = test\n"

    # Path traversal is rejected: wt's unapproved branch config is ignored (never copied), and an approved main config still raises ValueError
    (wt / ".greenlight.json").write_text(json.dumps({"ios": {"copy_files": ["../escape.txt"]}}))
    wt_res = ios.bootstrap_worktree(wt, force=True)
    assert wt_res["ok"] is True and "../escape.txt" not in wt_res["copied"] and not (wt / "escape.txt").exists()
    (main / ".greenlight.json").write_text(json.dumps({"ios": {"copy_files": ["../escape.txt"]}}))
    trust.allow(str(main))  # approve main repo config so copy_files traversal guard is exercised
    with pytest.raises(ValueError):
        ios.bootstrap_worktree(wt, force=True)


# ---- Doctor (macOS + Linux)


def test_doctor_macos_and_linux(gl_home, tmp_path, monkeypatch):
    # macOS with full Xcode, runtimes, signing identity
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios.shutil, "which", lambda t: "/usr/local/bin/" + t if t == "xcodegen" else None)

    def fake_mac_run(argv, **_kw):
        if argv[:2] == ["xcode-select", "-p"]:
            return _cp(argv, 0, "/Applications/Xcode.app/Contents/Developer\n")
        if argv[:2] == ["xcodebuild", "-version"]:
            return _cp(argv, 0, "Xcode 16.2\nBuild version 16C5032a\n")
        if argv[:4] == ["xcrun", "simctl", "list", "runtimes"]:
            return _cp(argv, 0, json.dumps({"runtimes": [{"name": "iOS 18.2", "isAvailable": True}]}))
        if argv[:2] == ["security", "find-identity"]:
            return _cp(argv, 0, '  1) ' + 'A' * 40 + ' "Apple Development: Dev (TEAM123)"\n')
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_mac_run)
    doc = ios.doctor(tmp_path)
    assert doc["platform"] == "macos"
    by_name = {c["name"]: c for c in doc["checks"]}
    assert by_name["xcode_select"]["ok"] is True
    assert by_name["xcodebuild"]["ok"] is True
    assert by_name["ios_runtimes"]["count"] == 1
    assert by_name["signing_identity"]["state"] == "ready"
    assert by_name["tool_xcodegen"]["installed"] is True

    # Linux unconfigured vs configured bridge
    monkeypatch.setattr(ios.sys, "platform", "linux")
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    doc_linux = ios.doctor(tmp_path)
    assert {c["name"]: c for c in doc_linux["checks"]}["ios_mac_bridge"]["state"] == "unconfigured"

    import ios_bridge

    monkeypatch.setenv("GREENLIGHT_IOS_HOST", "my-mac")
    monkeypatch.setattr(ios_bridge, "status", lambda _h: {"ok": True, "xcode_ok": True})
    doc_bridge = ios.doctor(tmp_path)
    assert {c["name"]: c for c in doc_bridge["checks"]}["ios_mac_bridge"]["ok"] is True


# ---- Simulator lifecycle, isolation, cleanup & pruning


def test_prune_keeps_derived_data_of_live_worktree_with_a_stale_stored_slug(gl_home, tmp_path, monkeypatch):
    """A record saved under #478 stored "ws-<hash>"; DerivedData is named "workspace-<hash>" and must survive prune."""
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "\u65e5\u672c"
    ws.mkdir()
    real = ios.workspace_slug(ws)
    old = "ws-" + real.rsplit("-", 1)[1]
    assert ios.save_workspace_record(ws, {"slug": old})["slug"] == old != real
    dd = ios.derived_dir(ws)
    dd.mkdir(parents=True)
    # A temporary GREENLIGHT_HOME doesn't isolate the Mac's simulator inventory (default or testing set).
    with (
        mock.patch.object(ios, "_simctl_devices", return_value=[]),
        mock.patch.object(ios, "_run", side_effect=AssertionError("must not shell out to real simctl")),
    ):
        pruned = ios.prune_orphans()
    assert pruned["removed_derived"] == [] and dd.is_dir()


def test_sim_clone_reuse_actions_and_prune(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "app-wt"
    ws.mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "App", "bundle_id": "com.acme.app"}}))
    devices = [{"udid": "BASE-16", "name": "iPhone 16", "state": "Shutdown", "isAvailable": True}]
    calls = []

    def fake_run(argv, **_kw):
        calls.append(argv)
        if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(argv, 0, _sim_list_json(devices))
        if argv[:3] == ["xcrun", "simctl", "clone"]:
            new_udid = "CLONED-UDID-1"
            devices.append({"udid": new_udid, "name": argv[4], "state": "Shutdown", "isAvailable": True})
            return _cp(argv, 0, new_udid + "\n")
        if argv[:3] == ["xcrun", "simctl", "boot"]:
            devices[-1]["state"] = "Booted"
            return _cp(argv, 0, "")
        if argv[:3] == ["xcrun", "simctl", "bootstatus"]:
            return _cp(argv, 0, "")
        if argv[:3] in (["xcrun", "simctl", "shutdown"], ["xcrun", "simctl", "erase"], ["xcrun", "simctl", "delete"]):
            if argv[2] == "delete":
                devices[:] = [d for d in devices if d["udid"] != argv[3]]
            return _cp(argv, 0, "")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)

    ensured = ios.sim_action("ensure", ws)
    assert ensured["udid"] == "CLONED-UDID-1" and ensured["reused"] is False
    reused = ios.sim_action("ensure", ws)
    assert reused["udid"] == "CLONED-UDID-1" and reused["reused"] is True
    assert ios.workspace_env(ws)["GREENLIGHT_SIM_UDID"] == "CLONED-UDID-1"

    assert ios.sim_action("boot", ws)["state"] == "Booted"
    assert ios.sim_action("shutdown", ws)["ok"] is True
    assert ios.sim_action("erase", ws)["ok"] is True
    assert ios.sim_action("env", ws)["env"]["GREENLIGHT_SIM_UDID"] == "CLONED-UDID-1"
    assert ios.sim_action("list", ws)["ok"] is True

    # Create DerivedData and verify cleanup_workspace removes both simulator and DerivedData
    dd = Path(ensured["derived_data"])
    dd.mkdir(parents=True, exist_ok=True)
    (dd / "marker").write_text("x")
    cleaned = ios.sim_action("delete", ws)
    assert cleaned["removed_sim"] is True and cleaned["removed_derived"] is True
    assert not dd.exists()

    # Orphan pruning removes stale workspace records, stale derived dirs, and stray gl-* simulators
    gone = tmp_path / "gone-wt"
    ios.save_workspace_record(gone, {"sim_udid": "ORPHAN-1", "sim_name": f"gl-{ios.workspace_slug(gone)}"})
    orphan_dd = ios.ios_root() / "derived" / "stale-dir-12345678"
    orphan_dd.mkdir(parents=True)
    devices.append({"udid": "ORPHAN-2", "name": "gl-stray-00000000", "state": "Shutdown", "isAvailable": True})
    pruned = ios.prune_orphans()
    assert str(gone.resolve()) in pruned["removed_records"]
    assert "stale-dir-12345678" in pruned["removed_derived"]
    assert "gl-stray-00000000" in pruned["removed_sims"]


def test_a_killed_runs_clones_go_with_their_workspace(gl_home, tmp_path, monkeypatch):
    """xcodebuild deletes the clones it spread the tests over, unless it was killed. Another workspace's are left alone."""
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    mine, other = tmp_path / "mine", tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    ios.save_workspace_record(mine, {"sim_name": "gl-mine-legacy"})
    ios.save_workspace_record(other, {})
    names = [f"Clone 1 of gl-{ios.workspace_slug(mine)}", "Clone 2 of gl-mine-legacy",
             f"Clone 1 of gl-{ios.workspace_slug(other)}", "Clone 1 of gl-gone-00000000", "Clone 1 of iPhone 16"]
    clones = [{"name": f"Clone 9 of gl-{ios.workspace_slug(mine)}", "isAvailable": False}, *[{"udid": n, "name": n, "isAvailable": False} for n in names]]

    def fake_run(argv, **_kw):
        if argv[:4] == ["xcrun", "simctl", "--set", "testing"]:
            if argv[4] == "list":
                return _cp(argv, 0, _sim_list_json(clones))
            if argv[4] in ("shutdown", "delete"):
                assert argv[5], "must not call simctl with empty udid"
            if argv[4] == "delete":
                clones[:] = [c for c in clones if c.get("udid") != argv[5]]
        return _cp(argv, 0, _sim_list_json([]) if "list" in argv else "")

    monkeypatch.setattr(ios, "_run", fake_run)
    ios.cleanup_workspace(mine)
    assert [c["name"] for c in clones if c.get("udid")] == names[2:]
    assert ios.prune_orphans()["removed_sims"] == ["Clone 1 of gl-gone-00000000"]
    assert [c["name"] for c in clones if c.get("udid")] == [names[2], "Clone 1 of iPhone 16"]
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 0, json.dumps({"devices": None})))
    assert ios._delete_clones(lambda _n: True) == []


# ---- Parsers, build, test, run, crashes


def test_swift_test_output_counts_every_test_once():
    """What `swift test` prints for two XCTest bundles, then Swift Testing: every nested suite repeats its own summary."""
    out = """Test Suite 'All tests' started at 2026-12-24 20:42:40.165.
Test Suite 'FooTests.xctest' started at 2026-12-24 20:42:40.169.
Test Suite 'FooTests' started at 2026-12-24 20:42:40.171.
/src/FooTests.swift:3: error: -[FooTests.FooTests testB] : XCTAssertEqual failed: ("1") is not equal to ("2")
/src/FooTests.swift:4: error: -[FooTests.FooTests testB] : XCTAssertEqual failed: ("3") is not equal to ("4")
Test Case '-[FooTests.FooTests testB]' failed (0.199 seconds).
Test Case '-[FooTests.FooTests testC]' skipped (0.001 seconds).
Test Suite 'FooTests' failed at 2026-12-24 20:42:40.371.
\t Executed 3 tests, with 1 test skipped and 2 failures (0 unexpected) in 0.100 (0.200) seconds
Test Suite 'FooTests.xctest' failed at 2026-12-24 20:42:40.371.
\t Executed 3 tests, with 1 test skipped and 2 failures (0 unexpected) in 0.100 (0.202) seconds
Test Suite 'All tests' failed at 2026-12-24 20:42:40.371.
\t Executed 3 tests, with 1 test skipped and 2 failures (0 unexpected) in 0.100 (0.206) seconds
Test Suite 'All tests' started at 2026-12-24 20:42:40.531.
Test Suite 'BarTests' passed at 2026-12-24 20:42:40.533.
\t Executed 1 test, with 0 failures (0 unexpected) in 0.100 (0.101) seconds
Test Suite 'All tests' passed at 2026-12-24 20:42:40.533.
\t Executed 1 test, with 0 failures (0 unexpected) in 0.100 (0.103) seconds
\u25c7 Test run started.
\u2718 Test "Named one" recorded an issue at St.swift:3:33: Expectation failed: 1 == 2
\u2718 Test par(_:) recorded an issue with 1 argument n \u2192 2 at St.swift:4:105: Expectation failed: n == 1
\u2718 Test par(_:) with 2 test cases failed after 0.001 seconds with 1 issue.
\u2718 Test "Named one" failed after 0.001 seconds with 1 issue.
\u2718 Test run with 5 tests in 1 suite failed after 0.100 seconds with 2 issues.
"""
    assert ios.xctest_seconds("Test Case '-[Phone.Chat testTalk]' passed (2.3 seconds)\n"
                              "Test Case '-[Phone.Chat testStop]' failed (8 seconds)") == {
        "Phone.Chat testTalk": 2.3, "Phone.Chat testStop": 8.0}
    got = ios.parse_xctest_output(out)
    assert {k: got[k] for k in ("executed", "passed", "failed", "skipped", "duration_secs")} == {
        "executed": 9, "passed": 5, "failed": 3, "skipped": 1, "duration_secs": 0.3}
    assert [(f["test"], f["file"], f["line"]) for f in got["failures"]] == [
        ("FooTests.FooTests testB", "/src/FooTests.swift", 3), ("FooTests.FooTests testB", "/src/FooTests.swift", 4),
        ('"Named one"', "St.swift", 3), ("par(_:)", "St.swift", 4)]
    # The new Swift Testing wording alone, and one filtered run
    assert ios.parse_xctest_output("\u2714 Test run with 4 tests in 2 suites passed after 0.001 seconds.")["passed"] == 4
    selected = "Test Suite 'Selected tests' passed at x\n\t Executed 1 test, with 0 failures (0 unexpected) in 0.000 (0.002) seconds\n"
    assert ios.parse_xctest_output(selected)["executed"] == 1


def test_parsers_xcodebuild_xctest_and_xcresult(gl_home, tmp_path, monkeypatch):
    build_out = (
        "/src/App.swift:12:5: warning: unused variable 'x'\n"
        "/src/App.swift:12:5: warning: unused variable 'x'\n"
        "/src/App.swift:20:9: error: cannot find 'foo' in scope\n"
        "ld: error: undefined symbol _bar\n"
        "** BUILD FAILED **\n"
    )
    parsed = ios.parse_xcodebuild_output(build_out)
    assert parsed["succeeded"] is False
    assert parsed["error_count"] == 2
    assert parsed["warning_count"] == 1
    assert parsed["errors"][0]["line"] == 20

    test_out = (
        "/src/AppTests.swift:18: error: -[AppTests testLogin] : XCTAssertEqual failed: (\"1\") is not equal to (\"2\")\n"
        "Test Case '-[AppTests testLogin]' failed (0.123 seconds).\n"
        "Executed 4 tests, with 1 failure (0 unexpected) in 0.456 (0.500) seconds\n"
    )
    tp = ios.parse_xctest_output(test_out)
    assert tp["executed"] == 4 and tp["passed"] == 3 and tp["failed"] == 1
    assert tp["failures"][0]["test"] == "AppTests testLogin"

    swift_testing = "Test run with 5 tests passed after 0.21 seconds.\n"
    st = ios.parse_xctest_output(swift_testing)
    assert st["executed"] == 5 and st["passed"] == 5 and st["failed"] == 0

    bundle = tmp_path / "run.xcresult"
    bundle.mkdir()
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(
        ios,
        "_run",
        lambda argv, **_kw: _cp(
            argv,
            0,
            json.dumps({
                "result": "Failed",
                "totalTestCount": 3,
                "passedTests": 2,
                "failedTests": 1,
                "skippedTests": 0,
                "testFailures": [{"testName": "testBoom", "message": "boom"}],
            }),
        ),
    )
    xc = ios.parse_xcresult(bundle)
    assert xc is not None and xc["failed"] == 1 and xc["failures"][0]["test"] == "testBoom"


def test_build_test_run_and_crashes(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "swiftapp"
    ws.mkdir()
    (ws / "Demo.xcodeproj").mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "Demo", "bundle_id": "com.acme.demo"}}))
    trust.allow(str(ws))  # approve fixture repo config (ios is now trust-gated)

    dd = ios.derived_dir(ws)
    app_bundle = dd / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
    app_bundle.mkdir(parents=True)
    (app_bundle / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.acme.demo"}))

    # Plant a matching .ips crash file
    crashes_dir = tmp_path / "DiagnosticReports"
    crashes_dir.mkdir()
    ips_header = json.dumps({"app_name": "Demo", "bundleID": "com.acme.demo", "timestamp": "2026-11-28 12:00:00"})
    ips_body = json.dumps({
        "exception": {"type": "EXC_CRASH", "signal": "SIGABRT"},
        "faultingThread": 0,
        "threads": [{"frames": [{"imageIndex": 0, "symbol": "Demo.crash()"}]}],
    })
    (crashes_dir / "Demo-2026.ips").write_text(ips_header + "\n" + ips_body)
    monkeypatch.setattr(ios, "crash_reports_dir", lambda: crashes_dir)

    devices = [{"udid": "SIM-1", "name": f"gl-{ios.workspace_slug(ws)}", "state": "Shutdown", "isAvailable": True}]

    asked: list[list[str]] = []

    def fake_run(argv, **_kw):
        if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(argv, 0, _sim_list_json(devices))
        if argv[0] == "xcodebuild" and "-list" in argv:
            return _cp(argv, 0, json.dumps({"project": {"schemes": ["Demo"]}}))
        if argv[0] == "xcodebuild" and "build" in argv:
            return _cp(argv, 0, "** BUILD SUCCEEDED **\n")
        if argv[0] == "xcodebuild" and "test" in argv:
            asked.append(argv)
            return _cp(argv, 0, "Executed 2 tests, with 0 failures (0 unexpected) in 0.20 (0.25) seconds\n** TEST SUCCEEDED **\n")
        if argv[:3] == ["xcrun", "simctl", "launch"]:
            return _cp(argv, 0, "com.acme.demo: 4242\n")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)

    b = ios.build_app(ws)
    assert b["ok"] is True and b["succeeded"] is True and Path(b["log"]).is_file()

    t = ios.test_app(ws, test_plan="All", only="DemoTests/testA")
    assert t["ok"] is True and t["tests"]["passed"] == 2
    ios.test_app(ws, only="DemoTests/testA,OtherTests")
    assert [x for x in asked[-1] if x.startswith("-only")] == ["-only-testing:DemoTests/testA", "-only-testing:OtherTests"]
    assert not any(x.startswith("-parallel") for x in asked[-1])
    ios.test_app(ws, skip="DemoTests/testB,MoreTests")
    assert [x for x in asked[-1] if x.startswith("-skip")] == ["-skip-testing:DemoTests/testB", "-skip-testing:MoreTests"]
    ios.test_app(ws, workers=3)
    assert asked[-1][-5:] == ["-parallel-testing-enabled", "YES", "-parallel-testing-worker-count", "3", "test"]
    with pytest.raises(ValueError, match="workers"):
        ios.test_app(ws, workers=0)

    r = ios.run_app(ws, launch_args=["-uitest"])
    assert r["ok"] is True and r["bundle_id"] == "com.acme.demo"
    assert len(r["crashes"]) == 1 and r["crashes"][0]["signal"] == "SIGABRT"

    # Linux without mac_host raises helpful error
    monkeypatch.setattr(ios.sys, "platform", "linux")
    monkeypatch.delenv("GREENLIGHT_IOS_HOST", raising=False)
    with pytest.raises(RuntimeError, match="macOS or a configured Mac bridge"):
        ios.build_app(ws)


def test_build_for_testing_and_xctestrun(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "swiftapp"
    ws.mkdir()
    (ws / "Demo.xcodeproj").mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "Demo", "bundle_id": "com.acme.demo"}}))
    trust.allow(str(ws))

    devices = [{"udid": "SIM-1", "name": f"gl-{ios.workspace_slug(ws)}", "state": "Shutdown", "isAvailable": True}]
    seen: list[list[str]] = []

    def fake_run(argv, **_kw):
        seen.append(argv)
        if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(argv, 0, _sim_list_json(devices))
        if argv[0] == "xcodebuild" and "-list" in argv:
            return _cp(argv, 0, json.dumps({"project": {"schemes": ["Demo"]}}))
        if argv[0] == "xcodebuild" and "build-for-testing" in argv:
            dd_path = Path(argv[argv.index("-derivedDataPath") + 1])
            products = dd_path / "Build" / "Products"
            products.mkdir(parents=True, exist_ok=True)
            (products / "Demo_iphonesimulator.xctestrun").write_text("<plist/>")
            return _cp(argv, 0, "** TEST BUILD SUCCEEDED **\n")
        if argv[0] == "xcodebuild" and "test-without-building" in argv:
            return _cp(argv, 0, "Executed 1 test, with 0 failures (0 unexpected) in 0.10 (0.12) seconds\n** TEST SUCCEEDED **\n")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)

    # Default build_for_testing preserves info["spm_cache"] when --derived-data is omitted.
    custom_spm = str(tmp_path / "custom-spm")
    orig_inspect = ios.inspect_project
    monkeypatch.setattr(ios, "inspect_project", lambda p: {**orig_inspect(p), "spm_cache": custom_spm})
    default_bft = ios.build_for_testing(ws)
    assert default_bft["ok"] is True
    assert seen[-1][seen[-1].index("-clonedSourcePackagesDirPath") + 1] == custom_spm
    monkeypatch.setattr(ios, "inspect_project", orig_inspect)

    # Explicit --derived-data uses generic simulator destination and discovers the generated .xctestrun.
    bft_dd = tmp_path / "bft-dd"
    bft = ios.build_for_testing(ws, derived_data=str(bft_dd))
    assert bft["ok"] is True and bft["xctestrun"].endswith("Demo_iphonesimulator.xctestrun")
    assert "-destination" in seen[-1] and "generic/platform=iOS Simulator" in seen[-1]
    assert seen[-1][seen[-1].index("-clonedSourcePackagesDirPath") + 1] == str(bft_dd / "SourcePackages")
    assert seen[-1][-1] == "build-for-testing"

    # test_app with xctestrun skips compilation and runs test-without-building.
    twb = ios.test_app(ws, only="DemoTests/testA", xctestrun=bft["xctestrun"])
    assert twb["ok"] is True and seen[-1][-1] == "test-without-building"
    assert "-xctestrun" in seen[-1] and "-only-testing:DemoTests/testA" in seen[-1]
    with pytest.raises(ValueError, match="xctestrun file not found"):
        ios.test_app(ws, xctestrun=str(tmp_path / "missing.xctestrun"))

    # parse_xcodebuild_output recognizes ** TEST BUILD FAILED ** as failure.
    assert ios.parse_xcodebuild_output("** TEST BUILD FAILED **\n")["succeeded"] is False
    assert ios.parse_xcodebuild_output("** TEST BUILD SUCCEEDED **\n** TEST BUILD FAILED **\n")["succeeded"] is False

    # CLI parser does not accept --device on build-for-testing.
    with pytest.raises(SystemExit):
        ios._build_parser().parse_args(["build-for-testing", "--device", "iPhone 18 Pro"])


# ---- UI driving, snap visual evidence, and physical devices


def test_ui_actions_snap_matrix_and_devices(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "uiapp"
    ws.mkdir()
    (ws / "Demo.xcodeproj").mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "Demo", "bundle_id": "com.acme.demo"}}))
    trust.allow(str(ws))  # approve fixture repo config (ios is now trust-gated)
    devices = [{"udid": "SIM-UI", "name": f"gl-{ios.workspace_slug(ws)}", "state": "Booted", "isAvailable": True}]

    def fake_run(argv, **_kw):
        if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(argv, 0, _sim_list_json(devices))
        if argv[:4] == ["xcrun", "simctl", "io", "SIM-UI"] and argv[4] == "screenshot":
            Path(argv[5]).write_bytes(b"\x89PNG\r\n\x1a\nfake")
            return _cp(argv, 0, "")
        if argv[:3] == ["xcrun", "simctl", "spawn"]:
            return _cp(argv, 0, "12:00 Demo[123] launched\n")
        if argv[:4] == ["xcrun", "devicectl", "list", "devices"]:
            out_path = Path(argv[argv.index("--json-output") + 1])
            out_path.write_text(json.dumps({
                "result": {
                    "devices": [{
                        "identifier": "DEV-IPHONE-1",
                        "hardwareProperties": {"platform": "iOS", "marketingName": "iPhone 16 Pro"},
                        "deviceProperties": {"name": "Test iPhone", "osVersionNumber": "18.2"},
                        "connectionProperties": {"transportType": "wired", "tunnelState": "connected"},
                    }]
                }
            }))
            return _cp(argv, 0, "")
        if argv[0] == "xcodebuild" and "build" in argv:
            prod = ios.derived_dir(ws) / "Build" / "Products" / "Debug-iphoneos" / "Demo.app"
            prod.mkdir(parents=True, exist_ok=True)
            (prod / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.acme.demo.branch"}))
            return _cp(argv, 0, "** BUILD SUCCEEDED **\n")
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)

    assert ios.ui_action("open-url", ws, {"url": "demo://home"})["ok"] is True
    assert ios.ui_action("appearance", ws, {"mode": "dark"})["appearance"] == "dark"
    assert ios.ui_action("status-bar", ws, {})["ok"] is True
    assert ios.ui_action("status-bar", ws, {"clear": True})["ok"] is True
    assert ios.ui_action("privacy", ws, {"action": "grant", "service": "photos"})["ok"] is True
    assert ios.ui_action("location", ws, {"lat": "37.77", "lon": "-122.41"})["ok"] is True
    assert ios.ui_action("push", ws, {"payload": "/tmp/p.apns"})["ok"] is True
    assert ios.ui_action("terminate", ws, {})["ok"] is True
    assert "launched" in ios.ui_action("logs", ws, {"last": "5m"})["lines"][0]

    with pytest.raises(ValueError):
        ios.ui_action("appearance", ws, {"mode": "neon"})

    import hook_relay
    (gl_home / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(ws))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    relay_sock = hook_relay.listen()
    assert relay_sock is not None
    try:
        snap = ios.snap_matrix(ws, variants=["light", "dark"], name="home")
        assert [event["event"] for event in hook_relay.receive(relay_sock)] == ["artifact"]
    finally:
        hook_relay.close(relay_sock)
    assert snap["ok"] is True
    assert len(snap["shots"]) == 2
    ev_html = Path(snap["evidence"])
    assert ev_html.is_file()
    text = ev_html.read_text()
    assert "home-light.png" in text and "home-dark.png" in text

    listed = ios.list_devices(ws_path=ws)
    assert listed["ok"] is True and listed["devices"][0]["id"] == "DEV-IPHONE-1"

    dep = ios.deploy_device(ws, bundle_suffix="branch")
    assert dep["ok"] is True and dep["bundle_id"] == "com.acme.demo.branch"


# ---- CLI & Greenlight cross-module integrations


def test_cli_and_greenlight_integrations(gl_home, tmp_path, monkeypatch, capsys):
    # CLI inspect + error path
    dest = tmp_path / "CliApp"
    assert ios.main(["new", "CliApp", "--dir", str(dest), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    assert ios.main(["inspect", str(dest), "--json"]) == 0
    ins = json.loads(capsys.readouterr().out)
    assert ins["scheme"] == "CliApp"

    assert ios.main(["new", "1bad", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Bundled lifecycles/ios.md loads and round-trips cleanly
    doc = greenlight.lifecycle_doc("acme/ios")
    assert doc["source"] == "bundled"
    assert doc["options"].get("host") == "auto"
    assert any(s["key"] == "verified" for s in doc["stages"])
    assert "ios.py" in doc["rules"] and "ios.py" in doc["checklist"]
    md = greenlight.lifecycle_md("ios", doc)
    assert "Options: `host=auto`" in md and "## Rules" in md and "## Checklist" in md

    # greenlight.verify_record embeds screenshots in verify HTML
    shot = tmp_path / "screen-dark.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    rec = greenlight.verify_record(
        "acme/iosapp", 12, "pass", sha="abcdef1", summary="looks great", screenshots=[str(shot)]
    )
    assert rec["screenshots"] == [str(shot)]
    assert "screen-dark.png" in Path(rec["evidence"]).read_text()

    # diag.doctor() includes optional ios check cleanly on macOS & Linux (skipped in quick mode)
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    monkeypatch.setattr(diag, "crash_dir", lambda: gl_home / "crashes")
    with (
        mock.patch.object(diag.sys, "platform", "darwin"),
        mock.patch.object(diag.bins, "find", return_value=None),
        mock.patch.object(diag.shutil, "which", side_effect=lambda c: "/usr/bin/xcode-select" if c == "xcode-select" else None),
        mock.patch.object(diag.subprocess, "run", return_value=_cp(["/usr/bin/xcode-select", "-p"], 0, "/Applications/Xcode.app/Contents/Developer\n")),
    ):
        d = diag.doctor(quick=False)
        assert any(c.get("check") == "ios_xcode" and c["ok"] is True for c in d["checks"])
        dq = diag.doctor(quick=True)
        assert not any(c.get("check") == "ios_xcode" for c in dq["checks"])

    # ade_basement.launch passes GREENLIGHT_SIM_UDID / GREENLIGHT_DERIVED_DATA via tmux -e
    ios.save_workspace_record(dest, {"sim_udid": "UDID-99", "derived_data": "/tmp/dd"})
    tmux_calls = []
    monkeypatch.setattr(ade_basement, "outside", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: tmux_calls.append(args) or "%1")
    ade_basement.launch(str(dest), "claude", "hi")
    new_sess = next(c for c in tmux_calls if c and c[0] == "new-session")
    assert "GREENLIGHT_SIM_UDID=UDID-99" in new_sess
    assert "GREENLIGHT_DERIVED_DATA=/tmp/dd" in new_sess

    # Human output formatting branches & extra CLI subcommands
    ios._print_human("sim", {"env": {"GREENLIGHT_SIM_UDID": "U1"}})
    assert "export GREENLIGHT_SIM_UDID=U1" in capsys.readouterr().out
    ios._print_human("build", {"ok": False, "scheme": "App", "secs": 1.2, "error_count": 1, "warning_count": 0, "errors": [{"file": "A.swift", "line": 3, "message": "oops"}]})
    assert "FAIL: build App" in capsys.readouterr().out
    ios._print_human("test", {"ok": True, "scheme": "App", "secs": 2.0, "tests": {"passed": 4, "failed": 1, "failures": [{"test": "t1", "message": "bad"}]}})
    assert "ok: test App" in capsys.readouterr().out
    def fake_cli_run(argv, **_kw):
        if argv[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(argv, 0, _sim_list_json([{"udid": "BASE-1", "name": "iPhone 16", "state": "Shutdown", "isAvailable": True}]))
        if argv[:3] == ["xcrun", "simctl", "clone"]:
            return _cp(argv, 0, "CLONED-1\n")
        return _cp(argv, 0, "")

    with mock.patch.object(ios, "_run", side_effect=fake_cli_run):
        assert ios.main(["doctor", "--cwd", str(dest), "--json"]) in (0, 1)
        assert "checks" in json.loads(capsys.readouterr().out)
        assert ios.main(["crashes", "--cwd", str(dest), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
        assert ios.main(["cleanup", str(dest), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
        assert ios.main(["sim", "env", "--cwd", str(dest)]) == 0
        capsys.readouterr()


def test_ios_error_branches_and_remote_delegation(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "err-app"
    ws.mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "ErrApp", "mac_host": "builder-mac"}}))
    trust.allow(str(ws))  # approve fixture repo config (ios is now trust-gated)

    # Linux remote delegation via ios_bridge
    monkeypatch.setattr(ios.sys, "platform", "linux")
    import ios_bridge

    seen = []
    monkeypatch.setattr(ios_bridge, "run_remote", lambda host, p, args, **_kw: seen.append((host, args)) or {"ok": True, "bridge": host})
    assert ios.build_app(ws)["bridge"] == "builder-mac"
    assert ios.test_app(ws)["bridge"] == "builder-mac"
    assert ios.run_app(ws)["bridge"] == "builder-mac"
    assert ios.snap_matrix(ws)["bridge"] == "builder-mac"
    assert ios.list_devices(ws_path=ws)["bridge"] == "builder-mac"
    assert ios.deploy_device(ws)["bridge"] == "builder-mac"
    assert ios.sim_action("shutdown", ws)["bridge"] == "builder-mac"
    assert len(seen) == 7

    # Invalid scheme, invalid bundle suffix, missing simulator base, bad UI subcommands
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "_maybe_delegate_mac", lambda *_a, **_kw: None)
    with pytest.raises(ValueError):
        ios._xcodebuild_base_argv({"derived_data": "/tmp/d", "spm_cache": "/tmp/s"}, "../bad", "U1")
    with pytest.raises(ValueError):
        ios.sim_action("explode", ws)
    with mock.patch.object(ios, "ensure_simulator", return_value={"udid": "U1"}):
        with pytest.raises(ValueError):
            ios.ui_action("privacy", ws, {"action": "bad", "service": "photos"})
        with pytest.raises(ValueError):
            ios.ui_action("unknown-op", ws, {})
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 0, _sim_list_json([])))
    with pytest.raises(RuntimeError, match="No available iOS Simulator"):
        ios.ensure_simulator(ws)
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 1, "", "simctl boom"))
    with pytest.raises(RuntimeError, match="simctl list devices failed"):
        ios._simctl_devices()
    with pytest.raises(RuntimeError, match="simctl boot failed"):
        ios.boot_simulator("U1")

    # deploy_device bad suffix & no device connected
    monkeypatch.setattr(ios, "list_devices", lambda **_kw: {"ok": True, "devices": []})
    assert ios.deploy_device(ws)["ok"] is False
    with pytest.raises(ValueError):
        ios.deploy_device(ws, device_id="D1", bundle_suffix="bad suffix!")


def test_gl_sim_ax_driver_and_dash_preview_thumbs(gl_home, tmp_path, monkeypatch):
    import dash

    ws = tmp_path / "axapp"
    ws.mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "AxApp", "bundle_id": "dev.acme.ax"}}))

    # gl_sim_bin falls back to /Applications when ~/Applications lacks an executable helper, and prefers ~/Applications when both exist
    sys_helper = tmp_path / "sys_apps" / "Greenlight.app" / "Contents" / "Helpers" / "gl-sim"
    sys_helper.parent.mkdir(parents=True)
    sys_helper.write_text("#!/bin/sh\n")
    sys_helper.chmod(0o755)
    monkeypatch.setattr(ios.Path, "home", classmethod(lambda _c: tmp_path / "home"))
    monkeypatch.setattr(ios, "_SYSTEM_APPS_DIR", tmp_path / "sys_apps")
    assert ios.gl_sim_bin() == sys_helper
    user_helper = tmp_path / "home" / "Applications" / "Greenlight.app" / "Contents" / "Helpers" / "gl-sim"
    user_helper.parent.mkdir(parents=True)
    user_helper.write_text("#!/bin/sh\n")
    user_helper.chmod(0o644)  # non-executable user helper is skipped in favour of /Applications
    assert ios.gl_sim_bin() == sys_helper
    user_helper.chmod(0o755)
    assert ios.gl_sim_bin() == user_helper

    # gl_sim_bin + run_gl_sim + ios.ui_action (ax-check, tree, tap, type)
    fake_bin = tmp_path / "gl-sim"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    monkeypatch.setattr(ios, "gl_sim_bin", lambda: fake_bin)
    monkeypatch.setattr(ios, "ensure_simulator", lambda *_a, **_kw: {"udid": "SIM-AX", "name": "gl-axapp"})
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 0, json.dumps({"ok": True, "trusted": True, "cmd": argv[1]})))

    assert ios.ui_action("ax-check", ws)["trusted"] is True
    assert ios.ui_action("tree", ws, {"max_depth": "6"})["cmd"] == "tree"
    assert ios.ui_action("tap", ws, {"id": "increment-button"})["cmd"] == "press"
    assert ios.ui_action("type", ws, {"label": "Email", "text": "user@example.com"})["cmd"] == "set-value"
    with pytest.raises(ValueError):
        ios.ui_action("tap", ws, {})

    # dash._verify_thumbs loads valid PNG inside $GREENLIGHT_HOME/verify and ignores outside paths
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    vdir = ios.verify_ios_dir(ws)
    vdir.mkdir(parents=True, exist_ok=True)
    inside = vdir / "home-dark.png"
    inside.write_bytes(b"\x89PNG\r\n\x1a\ninside")
    thumbs = dash._verify_thumbs(str(ws), {"screenshots": [str(outside), str(inside)]})
    assert len(thumbs) == 1 and thumbs[0]["label"] == "home-dark"
    assert thumbs[0]["data_uri"].startswith("data:image/png;base64,")

    # dash.tree_preview status / run / snap / stop
    monkeypatch.setattr(ios, "run_app", lambda _p: {"ok": True, "sim_udid": "SIM-AX", "bundle_id": "dev.acme.ax", "crashes": []})
    monkeypatch.setattr(ios, "sim_action", lambda _act, _p: {"ok": True})
    monkeypatch.setattr(ios, "find_crashes", lambda _p, **_kw: {"ok": True, "crashes": []})
    st = dash.tree_preview(str(ws), json.dumps({"action": "status"}))
    assert st["ok"] is True and st["platform"] == "ios" and len(st["shots"]) == 1
    assert dash.tree_preview(str(ws), json.dumps({"action": "run"}))["ok"] is True
    # The detached capture worker would run ios.py without this test's mocks.
    with mock.patch("preview_runs._spawn") as spawn:
        snap = dash.tree_preview(str(ws), json.dumps({"action": "snap"}))
        assert snap["ok"] is True and snap["run"]["platform"] == "ios"
        spawn.assert_called_once()
    assert dash.tree_preview(str(ws), json.dumps({"action": "stop"}))["ok"] is True


def test_no_library_copies_an_objective_c_header():
    """XcodeGen's script for that can't replace a header it copied before: the script sandbox refuses it, and every later build fails."""
    spec = (Path(__file__).resolve().parents[1] / "ios/project.yml").read_text(encoding="utf-8")
    targets = re.split(r"(?m)^  (?=\w+:)", spec.partition("\ntargets:\n")[2])
    libraries = [t for t in targets if "type: library.static" in t]
    assert libraries
    for t in libraries:
        assert 'SWIFT_OBJC_INTERFACE_HEADER_NAME: ""' in t, t.partition(":")[0]


def test_parse_xcresult_detects_suite_setup_failure_dropping_unexecuted_tests(tmp_path, monkeypatch):
    """Issue #1186.3: XCTest Suite Set Up failures drop unexecuted suites with skippedTests=0 and must be flagged."""
    bundle = tmp_path / "setup-fail.xcresult"
    bundle.mkdir()
    monkeypatch.setattr(ios.sys, "platform", "darwin")

    # 1. Summary testFailures reports Suite Set Up with failedTests=0, skippedTests=0.
    def fake_summary_setup(argv, **_kw):
        if argv[4] == "summary":
            return _cp(argv, 0, json.dumps({
                "result": "Failed",
                "totalTestCount": 5,
                "passedTests": 5,
                "failedTests": 0,
                "skippedTests": 0,
                "testFailures": [{
                    "testName": "Suite Set Up",
                    "testIdentifierString": "BrokenSuite/Suite Set Up",
                    "message": "failed - class setUp crashed",
                }],
            }))
        return _cp(argv, 0, json.dumps({"testNodes": []}))

    monkeypatch.setattr(ios, "_run", fake_summary_setup)
    xc = ios.parse_xcresult(bundle)
    assert xc is not None
    assert xc["unexecuted_suites_dropped"] is True
    assert xc["failed"] == 1 and xc["passed"] == 5 and xc["skipped"] == 0
    assert len(xc["suite_setup_failures"]) == 1
    assert xc["suite_setup_failures"][0]["test"] == "BrokenSuite/Suite Set Up"
    assert "setUp crashed" in xc["suite_setup_failures"][0]["message"]

    # 2. Summary omits testFailures, while test-results tests tree shows Suite Set Up and a failed empty Test Suite.
    def fake_tree_setup(argv, **_kw):
        if argv[4] == "summary":
            return _cp(argv, 0, json.dumps({
                "result": "Failed",
                "totalTestCount": 4,
                "passedTests": 4,
                "failedTests": 0,
                "skippedTests": 0,
                "testFailures": [],
            }))
        return _cp(argv, 0, json.dumps({
            "testNodes": [{
                "nodeType": "Unit test bundle",
                "name": "DemoTests",
                "result": "Failed",
                "children": [
                    {
                        "nodeType": "Test Suite",
                        "name": "PassingSuite",
                        "result": "Passed",
                        "children": [{"nodeType": "Test Case", "name": "testOk()", "result": "Passed"}],
                    },
                    {
                        "nodeType": "Test Suite",
                        "name": "CrashSuite",
                        "result": "Failed",
                        "children": [{
                            "nodeType": "Test Case",
                            "name": "Suite Set Up",
                            "nodeIdentifier": "CrashSuite/Suite Set Up",
                            "result": "Failed",
                            "children": [{"nodeType": "Failure Message", "name": "CrashSuite.swift:10: failed - fixture init"}],
                        }],
                    },
                    {
                        "nodeType": "Test Suite",
                        "name": "EmptyFailSuite",
                        "result": "Failed",
                        "children": [],
                    },
                ],
            }],
        }))

    monkeypatch.setattr(ios, "_run", fake_tree_setup)
    xc_tree = ios.parse_xcresult(bundle)
    assert xc_tree is not None
    assert xc_tree["unexecuted_suites_dropped"] is True
    assert xc_tree["failed"] == 2 and xc_tree["skipped"] == 0
    names = [f["test"] for f in xc_tree["suite_setup_failures"]]
    assert "CrashSuite/Suite Set Up" in names and "EmptyFailSuite/Suite Set Up" in names

    # 3. Summary says Failed with failedTests=0 and test-results tests fails: fallback still flags dropped suites.
    def fake_fallback(argv, **_kw):
        if argv[4] == "summary":
            return _cp(argv, 0, json.dumps({
                "result": "Failed", "totalTestCount": 3, "passedTests": 3, "failedTests": 0, "skippedTests": 0, "testFailures": [],
            }))
        return _cp(argv, 1, "", "xcresulttool tests unavailable")

    monkeypatch.setattr(ios, "_run", fake_fallback)
    xc_fb = ios.parse_xcresult(bundle)
    assert xc_fb is not None and xc_fb["unexecuted_suites_dropped"] is True and xc_fb["failed"] == 1

    # 4. Clean passing run does not flag suite setup failures or run a second xcresulttool query.
    calls: list[list[str]] = []
    monkeypatch.setattr(
        ios,
        "_run",
        lambda argv, **_kw: calls.append(argv) or _cp(argv, 0, json.dumps({
            "result": "Passed", "totalTestCount": 5, "passedTests": 5, "failedTests": 0, "skippedTests": 0, "testFailures": [],
        })),
    )
    xc_ok = ios.parse_xcresult(bundle)
    assert xc_ok is not None and xc_ok["unexecuted_suites_dropped"] is False
    assert xc_ok["suite_setup_failures"] == [] and xc_ok["failed"] == 0 and len(calls) == 1

    # 5. Non-list scalar children / testFailures in xcresult JSON never raise TypeError.
    assert ios._node_failure_message({"name": "Suite Set Up", "children": 1}) == ""
    assert ios._summary_failures({"testFailures": 1}) == ([], [])
    monkeypatch.setattr(
        ios,
        "_run",
        lambda argv, **_kw: _cp(
            argv, 0,
            json.dumps({
                "result": "Failed", "totalTestCount": 0, "passedTests": 0, "failedTests": 0,
                "skippedTests": 0, "testFailures": 1,
            }) if argv[4] == "summary" else json.dumps({
                "testNodes": [{"nodeType": "Test Suite", "name": "ScalarSuite", "result": "Failed",
                               "children": [{"nodeType": "Failure Message", "name": "Suite Set Up", "result": "Failed", "children": 1}]}],
            }),
        ),
    )
    xc_scalar = ios.parse_xcresult(bundle)
    assert xc_scalar is not None and xc_scalar["unexecuted_suites_dropped"] is True


def test_test_app_fails_with_diagnostic_on_suite_setup_failure(gl_home, tmp_path, monkeypatch, capsys):
    """Issue #1186.3: test_app marks ok=False with a clear diagnostic when Suite Set Up drops unexecuted tests."""
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "suiteapp"
    ws.mkdir()
    (ws / "Demo.xcodeproj").mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "Demo", "bundle_id": "com.acme.demo"}}))
    trust.allow(str(ws))  # approve fixture repo config (ios is now trust-gated)
    monkeypatch.setattr(ios, "ensure_simulator", lambda *_a, **_kw: {"udid": "SIM-1"})

    def fake_run(argv, **_kw):
        if argv[0] == "xcodebuild" and "test" in argv:
            bundle = Path(argv[argv.index("-resultBundlePath") + 1])
            bundle.mkdir(parents=True, exist_ok=True)
            return _cp(argv, 0, "Executed 4 tests, with 0 failures (0 unexpected) in 0.20 seconds\n** TEST SUCCEEDED **\n")
        if argv[:4] == ["xcrun", "xcresulttool", "get", "test-results"] and argv[4] == "summary":
            return _cp(argv, 0, json.dumps({
                "result": "Failed",
                "totalTestCount": 4,
                "passedTests": 4,
                "failedTests": 0,
                "skippedTests": 0,
                "testFailures": [{
                    "testName": "Suite Set Up",
                    "testIdentifierString": "AuthSuite/Suite Set Up",
                    "message": "failed - keychain unavailable",
                }],
            }))
        if argv[:4] == ["xcrun", "xcresulttool", "get", "test-results"] and argv[4] == "tests":
            return _cp(argv, 0, json.dumps({"testNodes": []}))
        return _cp(argv, 0, "")

    monkeypatch.setattr(ios, "_run", fake_run)
    res = ios.test_app(ws)
    assert res["ok"] is False
    assert res["tests"]["unexecuted_suites_dropped"] is True
    assert res["tests"]["failed"] == 1 and res["tests"]["skipped"] == 0
    assert "Suite Set Up" in res["error"] and "AuthSuite/Suite Set Up" in res["error"] and "skipped=0" in res["error"]

    ios._print_human("test", res)
    printed = capsys.readouterr().out
    assert "FAIL: test Demo" in printed and "Suite Set Up" in printed


@pytest.mark.parametrize("cold", [False, True])
def test_only_a_caller_that_asks_gets_a_cold_simulators_time(gl_home, tmp_path, monkeypatch, cold):
    """The limits follow `--cold`, never a guess from the environment that a test or CI is running."""
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("TEST_RUNNER_GL_CONTROL", "http://127.0.0.1:1")
    monkeypatch.setattr(ios.sys, "platform", "darwin")
    ws = tmp_path / "ws"
    ws.mkdir()
    asked = {}

    def run(argv, **kw):
        asked[argv[2] if argv[0] == "xcrun" else argv[0]] = kw.get("timeout")
        return _cp(argv, stdout="U2\n" if "clone" in argv else _sim_list_json())

    monkeypatch.setattr(ios, "_run", run)
    flag = ["--cold"] if cold else []
    parse = ios._build_parser().parse_args
    assert ios._dispatch(parse(["sim", "boot", "--cwd", str(ws), *flag]))["ok"]
    assert (asked["list"], asked["bootstatus"]) == ((120, 420) if cold else (20, 120))
    for args in (["test", "--cwd", str(ws)], ["sim", "list"], ["sim", "ensure", "--cwd", str(ws)]):
        asked.clear()
        ios._dispatch(parse([*args, *flag]))
        assert asked["list"] == (120 if cold else 20), args
    sent = []
    monkeypatch.setattr(ios, "_maybe_delegate_mac", lambda _op, _ws, _mac, extra, **_kw: sent.append(extra) or {"ok": True})
    ios.sim_action("boot", ws, mac_host="mini", cold=cold)
    ios.test_app(ws, mac_host="mini", cold=cold)
    assert ["--cold" in extra for extra in sent] == [cold, cold]


def test_a_simulator_listing_that_times_out_is_an_error(gl_home, monkeypatch):
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _cp(argv, 124, stderr="xcrun timed out"))
    with pytest.raises(RuntimeError, match="simctl list devices failed"):
        ios._simctl_devices(cold=True)
