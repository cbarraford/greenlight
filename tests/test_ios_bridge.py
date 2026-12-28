"""Tests for scripts/ios_bridge.py: Linux <-> Mac SSH sync, remote ios.py execution, and artifact pulling."""
from __future__ import annotations

import io
import os
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

import ios
import ios_bridge


def _bcp(argv, rc=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def _tcp(argv, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def test_validate_host_and_paths(gl_home, tmp_path):
    assert ios_bridge.validate_host("macbook") == "macbook"
    assert ios_bridge.validate_host("builder@example.com") == "builder@example.com"
    for bad in ("", "-oProxyCommand=x", "host name", "a;rm -rf /"):
        with pytest.raises(ValueError):
            ios_bridge.validate_host(bad)

    assert ios_bridge._remote_shell_path("~") == '"$HOME"'
    assert ios_bridge._remote_shell_path("~/foo/bar") == '"$HOME"/foo/bar'
    assert ios_bridge._remote_shell_path("/abs/path") == "/abs/path"
    assert ios_bridge.mirror_path_expr(tmp_path).startswith("~/.greenlight-ios/mirrors/")


def test_collect_sync_files_and_tar_bytes(gl_home, git_repo, tmp_path):
    repo = git_repo("ios-sync")
    (repo / "Sources").mkdir()
    (repo / "Sources" / "App.swift").write_text("import SwiftUI\n")
    (repo / ".gitignore").write_text("DerivedData/\n")
    (repo / "DerivedData").mkdir()
    (repo / "DerivedData" / "cache.bin").write_bytes(b"ignore-me")
    subprocess.run(["git", "-C", str(repo), "add", ".gitignore", "Sources/App.swift"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    files = ios_bridge._collect_sync_files(repo)
    rels = {str(f) for f in files}
    assert "Sources/App.swift" in rels
    assert "DerivedData/cache.bin" not in rels

    blob = ios_bridge._tar_bytes(repo, files)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "Sources/App.swift" in names

    # Non-git directory fallback walk
    plain = tmp_path / "plain"
    (plain / "Sources").mkdir(parents=True)
    (plain / "Sources" / "Main.swift").write_text("// ok\n")
    (plain / ".DS_Store").write_text("junk")
    (plain / "run.xcresult").mkdir()
    (plain / "run.xcresult" / "info").write_text("junk")
    plain_files = {str(f) for f in ios_bridge._collect_sync_files(plain)}
    assert plain_files == {"Sources/Main.swift"}


def test_sync_mirrors_only_safe_symlinks(gl_home, git_repo, tmp_path):
    repo = git_repo("ios-links")
    outside = tmp_path / "secret.txt"
    outside.write_text("private\n")
    (repo / "App.swift").write_text("import SwiftUI\n")
    (repo / "Alias.swift").symlink_to("App.swift")
    (repo / "escape").symlink_to(os.path.relpath(outside, repo))
    (repo / "absolute").symlink_to(repo / "App.swift")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    blob = ios_bridge._tar_bytes(repo, ios_bridge._collect_sync_files(repo))
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
    assert members["Alias.swift"].issym() and members["Alias.swift"].linkname == "App.swift"
    assert "escape" not in members and "absolute" not in members


def test_sync_to_mac_rsync_and_tar_fallback(gl_home, tmp_path, monkeypatch):
    ws = tmp_path / "wt"
    ws.mkdir()
    (ws / "App.swift").write_text("// hi\n")

    # rsync path
    monkeypatch.setattr(ios_bridge.shutil, "which", lambda t: "/usr/bin/rsync" if t == "rsync" else None)
    monkeypatch.setattr(ios_bridge, "_ssh_run", lambda _h, _cmd, **_kw: _bcp(["ssh"], 0, b"/opt/mock-mac/.greenlight-ios/mirrors/wt-123\n"))
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: _tcp(argv, 0, ""))
    res = ios_bridge.sync_to_mac("my-mac", ws)
    assert res["ok"] is True and res["method"] == "rsync"
    assert res["remote_path"] == "/opt/mock-mac/.greenlight-ios/mirrors/wt-123"

    # tar-over-SSH fallback when rsync is unavailable
    monkeypatch.setattr(ios_bridge.shutil, "which", lambda _t: None)
    received_tar = []

    def fake_ssh(_h, cmd, input_bytes=None, **_kw):
        if "pwd" in cmd:
            return _bcp(["ssh"], 0, b"/opt/mock-mac/.greenlight-ios/mirrors/wt-123\n")
        received_tar.append(input_bytes)
        return _bcp(["ssh"], 0, b"")

    monkeypatch.setattr(ios_bridge, "_ssh_run", fake_ssh)
    res_tar = ios_bridge.sync_to_mac("my-mac", ws)
    assert res_tar["ok"] is True and res_tar["method"] == "tar" and res_tar["files"] == 1
    assert received_tar and len(received_tar[0]) > 0

    with pytest.raises(RuntimeError):
        ios_bridge.sync_to_mac("my-mac", tmp_path / "nonexistent")


def test_status_run_remote_artifact_pull_and_cli(gl_home, tmp_path, monkeypatch, capsys):
    ws = tmp_path / "remote-app"
    ws.mkdir()
    (ws / ".greenlight.json").write_text(json.dumps({"ios": {"scheme": "RemoteApp", "mac_host": "my-mac"}}))

    # Bridge status ok
    doc_payload = json.dumps({"ok": True, "platform": "macos", "checks": []}).encode()
    monkeypatch.setattr(ios_bridge, "_ssh_run", lambda _h, _cmd, **_kw: _bcp(["ssh"], 0, b"Darwin\n" + doc_payload))
    st = ios_bridge.status("my-mac", ws)
    assert st["ok"] is True and st["os"] == "Darwin" and st["xcode_ok"] is True

    # Remote snap + screenshot pull
    monkeypatch.setattr(ios_bridge, "sync_to_mac", lambda _h, _p: {"ok": True, "remote_path": "/opt/mock-mac/.greenlight-ios/mirrors/app"})

    def fake_ssh(_h, cmd, **_kw):
        if "scripts/ios.py snap" in cmd:
            payload = {
                "ok": True,
                "udid": "MAC-SIM-1",
                "shots": [
                    {"label": "home (light)", "variant": "light", "path": "/opt/mock-mac/.greenlight/verify/ios/app/home-light.png"},
                    {"label": "home (dark)", "variant": "dark", "path": "/opt/mock-mac/.greenlight/verify/ios/app/home-dark.png"},
                ],
                "evidence": "/opt/mock-mac/.greenlight/verify/ios/app/evidence.html",
            }
            return _bcp(["ssh"], 0, json.dumps(payload).encode())
        if cmd.startswith("cat -- "):
            return _bcp(["ssh"], 0, b"\x89PNG\r\n\x1a\nremote-img")
        if "scripts/ios.py ui screenshot" in cmd or "scripts/macos_app.py snap" in cmd:
            return _bcp(["ssh"], 0, json.dumps({"ok": True, "path": "/opt/mock-mac/shot.png"}).encode())
        return _bcp(["ssh"], 1, b"", b"boom")

    monkeypatch.setattr(ios_bridge, "_ssh_run", fake_ssh)

    snapped = ios_bridge.run_remote("my-mac", ws, ["snap", "--variants", "light,dark"])
    assert snapped["ok"] is True and snapped["bridge"] == "my-mac"
    assert len(snapped["shots"]) == 2
    assert Path(snapped["shots"][0]["path"]).is_file()
    assert Path(snapped["evidence"]).is_file()
    assert "home-light.png" in Path(snapped["evidence"]).read_text()

    shot_res = ios_bridge.run_remote("my-mac", ws, ["ui", "screenshot"])
    assert shot_res["ok"] is True and Path(shot_res["path"]).is_file()

    # CLI exec, status, sync, and error handling
    assert ios_bridge.main(["sync", "my-mac", str(ws)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert ios_bridge.main(["exec", "my-mac", str(ws), "--", "ui", "screenshot"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert ios_bridge.main(["exec", "--script", "macos_app.py", "my-mac", str(ws), "--", "snap"]) == 0
    out_mac = json.loads(capsys.readouterr().out)
    assert out_mac["ok"] is True
    assert "/verify/macos/" in out_mac["path"]

    # Positional-path and no-cwd remote command formatting
    cmd_rel = ios_bridge._build_remote_cmd('"$HOME"/gl', "macos_app.py", ["verify-release", "/Applications/A.app"], "/m")
    assert "--cwd" not in cmd_rel and "/opt/homebrew/bin" in cmd_rel
    cmd_stop = ios_bridge._build_remote_cmd('"$HOME"/gl', "macos_app.py", ["stop"], "/m")
    assert "stop /m --json" in cmd_stop

    assert ios_bridge.main(["exec", "my-mac", str(ws), "--"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    with pytest.raises(ValueError):
        ios_bridge.run_remote("my-mac", ws, ["build"], script="evil.py")


def test_remote_macos_cmd_pins_local_host(monkeypatch):
    cmd = ios_bridge._build_remote_cmd("~/gl", "macos_app.py", ["run"], "/m/ws")
    assert "GREENLIGHT_MACOS_HOST=local python3 ~/gl/scripts/macos_app.py run --cwd /m/ws --json" in cmd
    assert "GREENLIGHT_MACOS_HOST" not in ios_bridge._build_remote_cmd("~/gl", "ios.py", ["run"], "/m/ws")

    seen = []
    monkeypatch.setattr(
        ios_bridge, "_ssh_run",
        lambda host, remote_cmd, **_kw: seen.append(remote_cmd) or subprocess.CompletedProcess(["ssh"], 0, b'Darwin\n{"ok":true}\n', b""),
    )
    assert ios_bridge.status("mini", script="macos_app.py")["ok"] is True
    assert "GREENLIGHT_MACOS_HOST=local python3 " in seen[-1]
