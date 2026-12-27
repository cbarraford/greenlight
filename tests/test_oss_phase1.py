"""Regression tests for Phase 1 OSS first-run & contributor fixes."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_malformed_config_json_warns_and_falls_back_to_defaults(tmp_path):
    home = tmp_path / "gl"
    home.mkdir()
    (home / "config.json").write_text("{bad json,")
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    p = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import greenlight; print(greenlight.CONFIG['merge_method'])"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "merge"
    assert "invalid" in p.stderr.lower()

    (home / "config.json").write_text("[]")
    p2 = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import greenlight; print(greenlight.CONFIG['auto_merge'])"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )
    assert p2.returncode == 0, p2.stderr
    assert p2.stdout.strip() == "False"
    assert "expected a json object" in p2.stderr.lower()


def test_opt_in_auto_ready_and_auto_merge_options(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import greenlight

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setitem(greenlight.CONFIG, "auto_ready", False)
    monkeypatch.setitem(greenlight.CONFIG, "auto_merge", False)

    assert greenlight.repo_auto_ready({}) is False
    assert greenlight.repo_auto_merge({}) is False
    assert greenlight.repo_auto_ready({"auto_ready": ""}) is True
    assert greenlight.repo_auto_merge({"auto_merge": ""}) is True
    assert greenlight.repo_auto_ready({"automerge": ""}) is True
    assert greenlight.repo_auto_merge({"automerge": ""}) is True
    assert greenlight.repo_auto_ready({"automerge": "", "auto_ready": "false"}) is False
    assert greenlight.repo_auto_merge({"automerge": "", "auto_merge": "false"}) is False

    # _merge_approval respects auto_merge=false even when automerge + custom checks are present
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda proj: {"stages": [{"key": "reviewed"}, {"key": "merge"}]})
    monkeypatch.setattr(greenlight, "_me", lambda: "alice")
    monkeypatch.setattr(greenlight, "repo_bot", lambda proj: None)
    ws = {"project": "acme/widgets", "forge": "github"}
    mr = {"iid": 1, "sha": "abc1234", "target_branch": "main", "_approved_by": [], "_approvals_required": 0, "_approvals_left": 0}
    owner, _, _ = greenlight._merge_approval(ws, mr, {"automerge": "", "auto_merge": "false"}, ["gh", "pr", "merge", "1"])
    assert owner == "me"


def test_doctor_fresh_install_non_claude_and_empty_automations(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import diag

    monkeypatch.setattr(diag, "_cli", lambda name: name == "codex")
    monkeypatch.setattr(diag.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "  1 01:00 /bin/zsh\n", ""))
    monkeypatch.setattr(diag.sys, "platform", "linux")
    monkeypatch.setattr(diag, "_doctor_ade", lambda add, quick=False: None)
    monkeypatch.setattr(diag, "_doctor_ios", lambda add, quick=False: None)
    res = diag.doctor(quick=True)
    checks = {c["check"]: c for c in res["checks"]}
    assert res["ok"] is True, checks
    assert checks["python"]["ok"] is True
    assert checks["agent_cli"]["ok"] is True and checks["agent_cli"]["n"] == 1
    assert checks["system_one"] == {"check": "system_one", "state": "local"}

    # Fresh install with no automations and no pending microticks: tick_driver is informational (ok=None)
    out = []
    diag._doctor_driver(lambda check, ok, **kw: out.append({"check": check, "ok": ok, **kw}), {}, now=1400.0)
    d = {c["check"]: c for c in out}
    assert d["tick_driver"] == {"check": "tick_driver", "ok": None, "state": "none"}

    # Invalid config.json is flagged by doctor
    (tmp_path / "config.json").write_text("{broken")
    res_bad = diag.doctor(quick=True)
    checks_bad = {c["check"]: c for c in res_bad["checks"]}
    assert checks_bad["config_json"] == {"check": "config_json", "ok": False, "state": "invalid"}
    assert res_bad["ok"] is False


def test_audit_no_model_error_includes_actionable_hint(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import audit
    import decide

    monkeypatch.setattr(decide, "HOME", tmp_path)
    msg = audit._no_model_error()
    assert "decide.py config --provider haiku" in msg
    assert "audit.require_model=false" in msg

    (tmp_path / "config.json").write_text(json.dumps({"system_one": {"provider": "haiku"}}))
    assert audit._no_model_error() == "a contract has no model answer (config audit.require_model)"


def test_greenlight_lifecycle_is_in_repo_not_bundled():
    assert not (ROOT / "lifecycles" / "greenlight.md").exists()
    assert (ROOT / ".greenlight" / "lifecycle.md").is_file()
