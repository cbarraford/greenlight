"""Regression tests for Phase 4 OSS onboarding, daemon uninstall, and config examples."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_example_config_is_valid_json_with_safe_defaults():
    p = ROOT / "examples" / "config.example.json"
    data = json.loads(p.read_text())
    assert isinstance(data, dict)
    assert data["auto_ready"] is False
    assert data["auto_merge"] is False
    assert data["require_human_approval"] is True
    assert "system_one" in data and "audit" in data and "forges" in data


def test_auto_systemd_unit_exports_path_and_uninstall_removes_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    monkeypatch.setenv("PATH", "/usr/local/bin:/opt/my tools/bin")
    import auto

    fake_home = tmp_path / "home"
    unit_dir = fake_home / ".config" / "systemd" / "user"

    monkeypatch.setattr(auto.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(auto._paths, "own_home", lambda: True)  # this temporary home plays the account's own
    monkeypatch.setattr(auto.sys, "platform", "linux")
    calls = []
    monkeypatch.setattr(auto.subprocess, "run", lambda argv, **kw: (calls.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1])

    monkeypatch.setattr(auto.sys, "argv", ["auto.py", "install"])
    auto.main()
    svc_text = (unit_dir / "greenlight-auto.service").read_text()
    assert 'Environment="PATH=/usr/local/bin:/opt/my tools/bin"' in svc_text

    monkeypatch.setattr(auto.sys, "argv", ["auto.py", "uninstall"])
    auto.main()
    assert not (unit_dir / "greenlight-auto.timer").exists()
    assert not (unit_dir / "greenlight-auto.service").exists()
    assert any("disable" in c for c in calls)
    assert "removed" in capsys.readouterr().out


def test_diag_bug_repo_respects_env_override(monkeypatch):
    import importlib

    import diag

    monkeypatch.setenv("GREENLIGHT_BUG_REPO", "acme/greenlight-fork")
    importlib.reload(diag)
    assert diag.REPO == "acme/greenlight-fork"
    monkeypatch.delenv("GREENLIGHT_BUG_REPO", raising=False)
    importlib.reload(diag)
    assert diag.REPO == "cbarraford/greenlight"
