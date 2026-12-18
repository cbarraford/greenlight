"""Regression tests for Phase 2 OSS decoupling (verify, tryout, prompts, audit review, paths)."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_verify_grade_classifies_generic_stacks_without_greenlight_defaults():
    import verify_grade

    go_info = verify_grade.classify_diff(["cmd/server/main.go", "internal/auth.go"])
    assert go_info["tier"] == "code"
    assert go_info["required_gates"] == []

    rs_info = verify_grade.classify_diff(["src/lib.rs"])
    assert rs_info["tier"] == "code"
    assert rs_info["required_gates"] == []

    tsx_info = verify_grade.classify_diff(["src/components/Button.tsx"])
    assert tsx_info["tier"] == "web"

    assert "Greenlight's design spec" not in verify_grade.DIM_MAP["ux_craft"]["rubric"]

    scores = {"goal_fit": 4.5, "surface_realism": 4.5, "ergonomics": 4.5, "proof_completeness": 4.5}
    g_pass = verify_grade.evaluate_grade(
        scores=scores, gates=[{"name": "go-test", "ok": True}], tier="code",
        required_gates=["go-test"], gate_floor=True,
    )
    assert g_pass["verdict"] == "pass", g_pass
    assert g_pass["required_gates"] == ["go-test"]

    g_none = verify_grade.evaluate_grade(
        scores=scores, gates=[], tier="code", required_gates=[], gate_floor=True,
    )
    assert g_none["verdict"] == "uncertain"


def test_tryout_make_plan_filters_missing_makefile_targets(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    import tryout

    repo = tmp_path / "ext-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    (repo / "app.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    (repo / "app.py").write_text("x = 2\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "change"], check=True)

    plan = tryout.make_plan(repo, base="origin/main")
    assert plan["tier"] == "code"
    assert plan["required_gates"] == []


def test_prompts_are_stack_agnostic_and_resolve_scripts_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import greenlight
    import prompt_store

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    verify_md = (ROOT / "prompts" / "verify.md").read_text()
    assert "mini" not in verify_md
    assert "brand/DESIGN.md" not in verify_md
    assert "~/.claude/skills/greenlight" not in verify_md
    assert "{scripts_dir}" in verify_md

    gl_verify_md = (ROOT / ".greenlight" / "prompts" / "verify.md").read_text()
    assert "brand/DESIGN.md" in gl_verify_md
    assert "{scripts_dir}" in gl_verify_md

    for name in ("ci.md", "conflicts.md", "threads.md"):
        text = (ROOT / "prompts" / name).read_text()
        assert "~/.claude/skills/greenlight" not in text, name
        assert "{scripts_dir}" in text, name

    row = {
        "project": "acme/widgets", "branch": "feat", "path": str(tmp_path), "goal": "ship it",
        "mr": {"ref": "#1", "web_url": "https://example.test/1", "title": "t", "target_branch": "main", "sha": "abc1234", "iid": 1},
    }
    filled, _ = prompt_store.filled_prompt(row, "verify")
    assert str(greenlight.HERE) in filled
    assert "{scripts_dir}" not in filled


def test_audit_review_works_on_external_repo_without_greenlight_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path / "gl"))
    import audit

    repo = tmp_path / "ext-go"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "main.go").write_text("package main\n")
    rc = audit._cmd_review(str(repo), "main", det_only=True)
    assert rc == 0
    assert "audit review passed" in capsys.readouterr().out

    # Invalid ## Local Checks section fails closed instead of silently passing
    import greenlight

    gl_home = tmp_path / "gl"
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    monkeypatch.setattr(audit, "row_for", lambda path: {"project": "acme/ext-go"})
    greenlight._LIFECYCLE_CACHE.clear()
    lc = gl_home / "lifecycles" / "ext-go.md"
    lc.parent.mkdir(parents=True, exist_ok=True)
    lc.write_text("# lc\n\n## Local Checks\n- `bad` — `echo hi` UnknownFlag: `yes`\n")
    rc_bad = audit._cmd_review(str(repo), "main", det_only=True)
    assert rc_bad == 3
    assert "failed" in capsys.readouterr().out.lower()


def test_dash_repo_hosts_excludes_bundled_web_template(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    import dash
    import greenlight

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    hosts = dash.repo_hosts(tree_rows=[])
    assert "web" not in hosts
    assert "ios" not in hosts
    assert "macos" not in hosts
