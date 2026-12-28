"""The opt-in global hook installer preserves user hooks and remains reversible."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import hook_setup
import hook_relay


def test_install_is_idempotent_preserves_other_hooks_and_remove_restores_them(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    codex, agy = hook_setup.codex_path(), hook_setup.agy_path()
    codex.parent.mkdir(parents=True)
    agy.parent.mkdir(parents=True)
    original_codex = {"description": "mine", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}
    original_agy = {"my-hook": {"Stop": [{"type": "command", "command": "true"}]}}
    codex.write_text(json.dumps(original_codex))
    agy.write_text(json.dumps(original_agy))

    hook_setup.main(["install"])
    first_codex, first_agy = codex.read_text(), agy.read_text()
    hook_setup.main(["install"])
    assert codex.read_text() == first_codex and agy.read_text() == first_agy
    got_codex, got_agy = json.loads(first_codex), json.loads(first_agy)
    assert got_codex["description"] == "mine"
    assert got_codex["hooks"]["Stop"][0] == original_codex["hooks"]["Stop"][0]
    assert got_codex["hooks"]["PreToolUse"][-2]["matcher"] == "^Bash$"
    assert "--claude-guard-rm" in got_codex["hooks"]["PreToolUse"][-2]["hooks"][0]["command"]
    assert got_codex["hooks"]["PreToolUse"][-1]["matcher"] == "^request_user_input$"
    assert got_codex["hooks"]["PostToolUse"][-1]["matcher"] == "^apply_patch$"
    assert "--relay artifact" in got_codex["hooks"]["PostToolUse"][-1]["hooks"][0]["command"]
    assert got_agy["my-hook"] == original_agy["my-hook"]
    assert got_agy[hook_setup.AGY_NAME]["PreToolUse"][0]["matcher"] == "^ask_question$"
    assert got_agy[hook_setup.AGY_NAME]["PreToolUse"][1]["matcher"] == "^run_command$"
    assert "--agy-guard-rm" in got_agy[hook_setup.AGY_NAME]["PreToolUse"][1]["hooks"][0]["command"]
    assert "--relay artifact" in got_agy[hook_setup.AGY_NAME]["PostToolUse"][0]["hooks"][-1]["command"]
    assert all("--relay" in hook_setup.command(token) for _, token in hook_setup.EVENTS.values())

    hook_setup.main(["remove"])
    assert json.loads(codex.read_text()) == original_codex
    assert json.loads(agy.read_text()) == original_agy


def test_hooks_left_behind_by_a_deleted_checkout_never_stop_the_agent(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    gone = tmp_path / "old checkout" / "agent_hook.py"
    monkeypatch.setattr(hook_setup, "stable_script", lambda *_: gone)
    hook_setup.main(["install"])
    codex, agy = json.loads(hook_setup.codex_path().read_text()), json.loads(hook_setup.agy_path().read_text())
    for handler in (
        codex["hooks"]["PreToolUse"][-2]["hooks"][0],
        codex["hooks"]["PreToolUse"][-1]["hooks"][0],
        agy[hook_setup.AGY_NAME]["PreToolUse"][0]["hooks"][0],
        agy[hook_setup.AGY_NAME]["PreToolUse"][1]["hooks"][0],
    ):
        assert subprocess.run(["sh", "-c", handler["command"]], capture_output=True, stdin=subprocess.DEVNULL).returncode == 0
    capsys.readouterr()
    hook_setup.main(["status"])
    out = capsys.readouterr().out
    assert out.count(f"installed, but {gone} is gone") == 2

    gone.parent.mkdir()
    gone.touch()
    hook_setup.main(["status"])
    assert capsys.readouterr().out == "Codex: installed\nAntigravity: installed\n"


def test_invalid_hook_file_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    codex = hook_setup.codex_path()
    codex.parent.mkdir(parents=True)
    codex.write_text("[]")
    with pytest.raises(ValueError, match="JSON object"):
        hook_setup.main(["install"])
    assert codex.read_text() == "[]"


def test_invalid_second_hook_file_leaves_first_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    codex, agy = hook_setup.codex_path(), hook_setup.agy_path()
    codex.parent.mkdir(parents=True)
    agy.parent.mkdir(parents=True)
    codex.write_text('{"hooks": {}}')
    agy.write_text("[]")
    with pytest.raises(ValueError, match="JSON object"):
        hook_setup.main(["install"])
    assert codex.read_text() == '{"hooks": {}}'


def test_remove_preserves_user_command_in_shared_codex_group():
    shared = {"matcher": "^tool$", "description": "mine", "hooks": [
        {"type": "command", "command": hook_setup.command("stop")},
        {"type": "command", "command": "echo user-stop"},
    ]}
    original = {"hooks": {"Stop": [shared]}}
    expected = {"hooks": {"Stop": [{**shared, "hooks": [shared["hooks"][1]]}]}}
    assert hook_setup._codex(original.copy(), False) == expected
    installed = hook_setup._codex(original.copy(), True)
    assert installed["hooks"]["Stop"][0] == expected["hooks"]["Stop"][0]
    assert len(installed["hooks"]["Stop"]) == 2


def test_installed_codex_hook_survives_delayed_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("GREENLIGHT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_SESSION", "mc-1234abcd")
    with tempfile.TemporaryDirectory(prefix="gl-hook-", dir="/tmp") as home:
        monkeypatch.setenv("GREENLIGHT_HOME", home)
        Path(home, "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
        hook_setup.main(["install"])
        old = json.loads(hook_setup.codex_path().read_text())
        old["hooks"]["PermissionRequest"][-1]["hooks"][0]["timeout"] = 2
        hook_setup.codex_path().write_text(json.dumps(old))
        hook_setup.main(["install"])
        installed = json.loads(hook_setup.codex_path().read_text())
        handler = installed["hooks"]["PermissionRequest"][-1]["hooks"][0]
        assert handler["timeout"] > 2
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python3"
        python.write_text(f"#!/bin/sh\nsleep 2.2\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        python.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        sock = hook_relay.listen()
        assert sock is not None
        try:
            result = subprocess.run(["sh", "-c", handler["command"]], capture_output=True, text=True,
                                    timeout=handler["timeout"], check=True)
            assert result.stdout == "{}\n"
            assert [event["event"] for event in hook_relay.receive(sock)] == ["permission"]
        finally:
            hook_relay.close(sock)


def test_a_broken_hook_file_is_named_without_a_traceback_and_a_linked_one_stays_a_link(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex"), "GREENLIGHT_HOME": str(tmp_path / "gl")}
    run = lambda *a: subprocess.run([sys.executable, hook_setup.__file__, *a], capture_output=True, text=True, env=env)  # noqa: E731
    dotfile, link = tmp_path / "dotfiles.json", tmp_path / "codex" / "hooks.json"
    link.parent.mkdir()
    link.symlink_to(dotfile)
    dotfile.write_text('{"hooks": {},}')
    for action in ("install", "status", "remove"):
        r = run(action)
        assert r.returncode == 1 and "Traceback" not in r.stderr and f"{link} isn't valid JSON" in r.stderr
    assert dotfile.read_text() == '{"hooks": {},}'
    dotfile.write_text("{}")
    assert run("install").returncode == 0
    assert link.is_symlink() and "Stop" in json.loads(dotfile.read_text())["hooks"]
