"""The opt-in global hook installer preserves user hooks and remains reversible."""
import json

import pytest

import hook_setup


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
    assert got_codex["hooks"]["PreToolUse"][-1]["matcher"] == "^request_user_input$"
    assert got_codex["hooks"]["PostToolUse"][-1]["matcher"] == "^apply_patch$"
    assert "--relay artifact" in got_codex["hooks"]["PostToolUse"][-1]["hooks"][0]["command"]
    assert got_agy["my-hook"] == original_agy["my-hook"]
    assert got_agy[hook_setup.AGY_NAME]["PreToolUse"][0]["matcher"] == "^ask_question$"
    assert "--relay artifact" in got_agy[hook_setup.AGY_NAME]["PostToolUse"][0]["hooks"][-1]["command"]
    assert all("--relay" in hook_setup.command(token) for _, token in hook_setup.EVENTS.values())

    hook_setup.main(["remove"])
    assert json.loads(codex.read_text()) == original_codex
    assert json.loads(agy.read_text()) == original_agy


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
