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


def test_installed_hooks_work_with_minimal_system_path_and_missing_saved_python(tmp_path, monkeypatch):
    """Installed guard and relay hooks enforce exit-2 denials and relay wakeups under minimal PATH,
    even when the saved Python path is gone or replaced by a directory and the wrapper falls back to `python3`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    sys_py_ok = (
        os.path.isfile("/usr/bin/python3") and os.access("/usr/bin/python3", os.X_OK)
        and subprocess.run(["/usr/bin/python3", "-c", "pass"], capture_output=True, check=False).returncode == 0
    )
    if sys_py_ok:
        minimal_path = "/usr/bin:/bin"
    else:
        fallback_bin = tmp_path / "sysbin"
        fallback_bin.mkdir()
        (fallback_bin / "python3").symlink_to(sys.executable)
        minimal_path = f"{fallback_bin}{os.pathsep}/usr/bin:/bin"

    with tempfile.TemporaryDirectory(prefix="gl-hook39-", dir="/tmp") as home:
        monkeypatch.setenv("GREENLIGHT_HOME", home)
        Path(home, "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}))
        for saved_py in (None, "/nonexistent/greenlight-python3", str(tmp_path)):
            with monkeypatch.context() as mp:
                if saved_py is not None:
                    mp.setattr(hook_setup.bins, "python", lambda p=saved_py: p)
                hook_setup.main(["install"])
            codex = json.loads(hook_setup.codex_path().read_text())
            agy = json.loads(hook_setup.agy_path().read_text())
            bash_guard = next(g for g in codex["hooks"]["PreToolUse"] if g.get("matcher") == "^Bash$")["hooks"][0]["command"]
            agy_guard = next(g for g in agy[hook_setup.AGY_NAME]["PreToolUse"] if g.get("matcher") == "^run_command$")["hooks"][0]["command"]
            relay_cmd = codex["hooks"]["PermissionRequest"][-1]["hooks"][0]["command"]
            bare_env = {
                "PATH": minimal_path,
                "HOME": str(tmp_path),
                "GREENLIGHT_HOME": home,
                "GREENLIGHT_WORKSPACE": str(tmp_path),
                "GREENLIGHT_SESSION": "mc-1234abcd",
            }
            denied = subprocess.run(
                ["/bin/sh", "-c", bash_guard],
                input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "rm -rf $FOO/bar"}}),
                capture_output=True, text=True, env=bare_env, check=False,
            )
            assert denied.returncode == 2 and "Blocked:" in denied.stderr, (saved_py, denied.returncode, denied.stderr)

            agy_res = subprocess.run(
                ["/bin/sh", "-c", agy_guard],
                input=json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf $FOO/bar"}}}),
                capture_output=True, text=True, env=bare_env, check=False,
            )
            assert agy_res.returncode == 0 and json.loads(agy_res.stdout)["decision"] == "deny", (saved_py, agy_res.stdout, agy_res.stderr)

            sock = hook_relay.listen()
            assert sock is not None
            try:
                relay_res = subprocess.run(["/bin/sh", "-c", relay_cmd], input="", capture_output=True, text=True, env=bare_env, check=False)
                assert relay_res.returncode == 0 and relay_res.stdout == "{}\n", (saved_py, relay_res.returncode, relay_res.stderr)
                assert [ev["event"] for ev in hook_relay.receive(sock)] == ["permission"]
            finally:
                hook_relay.close(sock)
