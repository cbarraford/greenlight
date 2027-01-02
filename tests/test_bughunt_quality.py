"""Tests for scripts/bughunt_quality.py (Phase 3 quality & compounding-loop helpers)."""
from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import audit
import bughunt_quality as bq
import diag
import harness
import pytest
import tryout


def _make_png(path: Path, rgb: tuple[int, int, int], size: int = 4) -> Path:
    """Write a minimal valid 8-bit RGB PNG using stdlib only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = bytearray()
    row = bytes(rgb) * size
    for _ in range(size):
        raw.append(0)
        raw.extend(row)

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    path.write_bytes(png)
    return path


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return p.stdout.strip()


# ---------------------------------------------------------------------------
# 1. build_track_b_context
# ---------------------------------------------------------------------------

def test_build_track_b_context_hunks_coverage_and_checklist(git_repo, tmp_path, monkeypatch, gl_home):
    repo = git_repo("tb-repo")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "isolated-tmp"))
    (tmp_path / "isolated-tmp").mkdir()

    (repo / "lifecycles").mkdir()
    (repo / "lifecycles" / "greenlight.md").write_text(
        "# Lifecycle\n\n## Rules\n- Keep stdlib only.\n\n## Checklist\n\n"
        "- `scripts/*.py`: Run `make lint` and `make test-py`.\n"
        "- `app/dashboard.html`: Run `node tests/test_dashboard.cjs`.\n"
        "- `app/Sources/*.swift`: Run `make typecheck`.\n"
    )
    (repo / "scripts").mkdir()
    (repo / "app").mkdir()

    commits = []
    for idx in range(7):
        f = repo / "scripts" / f"mod_{idx}.py"
        f.write_text(f"VAL = {idx}\n# path /Users/alice/secret_{idx}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"commit {idx}")
        sha = _git(repo, "rev-parse", "--short", "HEAD")
        commits.insert(0, {"sha": sha, "subject": f"commit {idx}", "files": [f"scripts/mod_{idx}.py"]})

    # Cached coverage files (Cobertura XML + Istanbul JS JSON)
    (repo / "coverage.xml").write_text(
        '<coverage><packages><package><classes>'
        '<class filename="scripts/mod_6.py"><lines>'
        '<line number="1" hits="1"/><line number="2" hits="0"/><line number="3" hits="0"/><line number="4" hits="0"/>'
        '<line number="9" hits="0"/>'
        '</lines></class>'
        '<class filename="scripts/ignored.py"><lines><line number="5" hits="0"/></lines></class>'
        '</classes></package></packages></coverage>'
    )
    (repo / "js-cov.json").write_text(json.dumps({
        "app/dashboard.html": {
            "statementMap": {"0": {"start": {"line": 42}}, "1": {"start": {"line": 43}}, "2": {"start": {"line": 50}}},
            "s": {"0": 0, "1": 0, "2": 3},
        },
    }))

    ctx = bq.build_track_b_context(repo, commits, {"scripts/mod_6.py", "app/dashboard.html"}, max_diff_lines=25)
    assert "commit 6" in ctx["diff_hunks"]
    assert "commit 0" not in ctx["diff_hunks"]  # only newest 5 commits
    assert "/Users/alice" not in ctx["diff_hunks"]
    assert len(ctx["diff_hunks"].splitlines()) <= 26  # 25 + truncation line

    assert "scripts/mod_6.py: 2-4, 9" in ctx["uncovered_lines"]
    assert "app/dashboard.html: 42-43" in ctx["uncovered_lines"]
    assert all("ignored.py" not in x for x in ctx["uncovered_lines"])

    assert any("scripts/*.py" in item for item in ctx["checklist_items"])
    assert any("app/dashboard.html" in item for item in ctx["checklist_items"])
    assert not any("app/Sources/*.swift" in item for item in ctx["checklist_items"])


def test_build_track_b_context_no_coverage_cache_returns_empty(git_repo, tmp_path, monkeypatch, gl_home):
    repo = git_repo("no-cov-repo")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "empty-tmp"))
    (tmp_path / "empty-tmp").mkdir()
    ctx = bq.build_track_b_context(repo, [], {"scripts/missing.py"})
    assert ctx == {"diff_hunks": "", "uncovered_lines": [], "checklist_items": []}


def test_match_lifecycle_checklist_reads_combined_checklist_files(git_repo, gl_home):
    repo = git_repo("combined-checklist")
    (repo / ".greenlight" / "checklist").mkdir(parents=True)
    (repo / ".greenlight" / "checklist.md").write_text("- `scripts/*.py`: Legacy item.\n")
    (repo / ".greenlight" / "checklist" / "b-pr.md").write_text("- `scripts/*.py`: Item B.\n")
    (repo / ".greenlight" / "checklist" / "a-pr.md").write_text("- `scripts/*.py`: Item A.\n")
    hits = bq._match_lifecycle_checklist(repo, {"scripts/foo.py"})
    assert hits == [
        "`scripts/*.py`: Legacy item.",
        "`scripts/*.py`: Item A.",
        "`scripts/*.py`: Item B.",
    ]
    # Also works with only .greenlight/checklist/*.md (no legacy checklist.md).
    (repo / ".greenlight" / "checklist.md").unlink()
    assert bq._match_lifecycle_checklist(repo, {"scripts/foo.py"}) == [
        "`scripts/*.py`: Item A.",
        "`scripts/*.py`: Item B.",
    ]
    # An existing but empty checklist file suppresses fallback to lifecycle.md.
    (repo / ".greenlight" / "checklist" / "a-pr.md").unlink()
    (repo / ".greenlight" / "checklist" / "b-pr.md").unlink()
    (repo / ".greenlight" / "checklist.md").write_text("# Checklist\n")
    (repo / ".greenlight" / "lifecycle.md").write_text("## Checklist\n- `scripts/*.py`: Lifecycle fallback.\n")
    assert bq._match_lifecycle_checklist(repo, {"scripts/foo.py"}) == []


def test_match_lifecycle_checklist_rejects_symlinked_fallback(git_repo, tmp_path, gl_home):
    repo = git_repo("symlink-fallback")
    outside = tmp_path / "outside-gl"
    outside.mkdir()
    (outside / "lifecycle.md").write_text("## Checklist\n- `scripts/*.py`: External leak.\n")
    (repo / ".greenlight").symlink_to(outside)
    assert bq._match_lifecycle_checklist(repo, {"scripts/foo.py"}) == []


def test_build_track_b_context_coverage_py_json(git_repo, tmp_path, monkeypatch, gl_home):
    repo = git_repo("cov-json-repo")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "empty-tmp"))
    (tmp_path / "empty-tmp").mkdir()
    (repo / ".coverage.json").write_text(json.dumps({
        "files": {"scripts/foo.py": {"missing_lines": [10, 11, 12, 25]}}
    }))
    ctx = bq.build_track_b_context(repo, [], {"scripts/foo.py"})
    assert ctx["uncovered_lines"] == ["scripts/foo.py: 10-12, 25"]


# ---------------------------------------------------------------------------
# 2. pick_cross_model_reviewer
# ---------------------------------------------------------------------------

def test_pick_cross_model_reviewer_swaps_codex_and_claude(synthetic_controls, monkeypatch, gl_home):
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng in ("claude", "codex") else "missing")
    assert bq.pick_cross_model_reviewer("claude", agents=["claude", "codex"]) == ("codex", True)
    assert bq.pick_cross_model_reviewer("codex", agents=["claude", "codex"]) == ("claude", True)
    assert bq.pick_cross_model_reviewer("claude-code", agents=["claude", "codex"]) == ("codex", True)


def test_pick_cross_model_reviewer_falls_back_when_single_or_unavailable(monkeypatch, gl_home):
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng == "claude" else "missing")
    assert bq.pick_cross_model_reviewer("claude", agents=["claude", "codex"]) == ("claude", False)
    assert bq.pick_cross_model_reviewer("claude", agents=["claude"]) == ("claude", False)


def test_is_harness_ready_checks_install_cap_and_auth(monkeypatch, tmp_path, gl_home):
    monkeypatch.setattr(harness, "installed", lambda eng: eng in ("codex", "claude"))
    monkeypatch.setattr(harness, "binary", lambda eng: str(tmp_path / "missing"))
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert harness.unavailable("codex") == "auth"
    for invalid in ("{", "{}", "null", '{"tokens":"invalid"}', '{"tokens":{"access_token":"","refresh_token":null}}'):
        (codex_home / "auth.json").write_text(invalid)
        assert harness.unavailable("codex") == "auth"
    (codex_home / "auth.json").write_text('{"token":"ok"}')
    assert harness.unavailable("codex") is None
    assert harness.unavailable("agy") == "missing"  # not installed in this test


def test_review_uses_an_uncapped_model_on_the_same_harness(synthetic_controls, monkeypatch, gl_home):
    monkeypatch.setattr(harness, "installed", lambda eng: eng in ("codex", "claude"))
    monkeypatch.setenv("CODEX_API_KEY", "fixture")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    monkeypatch.setitem(harness.CONFIG, "harnesses", {"claude": {"model": "opus"}})
    harness.record_limit("claude", "You have exhausted your daily quota on this model.", model="opus")
    assert harness.unavailable("claude") is None
    assert bq.pick_cross_model_reviewer("codex", ["codex", "claude"]) == ("codex", False)
    monkeypatch.setitem(harness.CONFIG, "model_fallbacks", {"review": ["claude:sonnet"]})
    assert bq.pick_cross_model_reviewer("codex", ["codex", "claude"]) == ("claude", True)


# ---------------------------------------------------------------------------
# 3. review_and_grade_patch
# ---------------------------------------------------------------------------

def _make_patch_repo(git_repo, name: str, rel_file: str, content: str) -> Path:
    repo = git_repo(name)
    target = repo / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("initial\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "base-ref")
    target.write_text(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "patch")
    return repo


def test_review_and_grade_patch_passes_cross_model(git_repo, monkeypatch, gl_home):
    wt = _make_patch_repo(git_repo, "rev-pass", "scripts/foo.py", "def fix():\n    return 42\n")
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng in ("claude", "codex") else "missing")
    monkeypatch.setattr(audit, "contracts", lambda *a, **kw: {"ok": True, "failed": [], "checks": {}})

    seen_calls: list[dict] = []

    def fake_runner(prompt, cwd=None, timeout_mins=8, agents=None, mode="review"):
        seen_calls.append({"cwd": cwd, "agents": agents, "mode": mode, "prompt": prompt, "cwd_exists": Path(cwd).is_dir() if cwd else False, "cwd_entries": list(Path(cwd).iterdir()) if cwd else []})
        resp = {
            "verdict": "pass",
            "scores": {"root_cause": 4.5, "test_rigor": 4.0, "minimalism": 4.5, "safety": 4.0},
            "defects": [],
            "feedback": "",
            "summary": "Solid targeted root-cause fix.",
        }
        return f"Review complete:\n```review-json\n{json.dumps(resp)}\n```", 0, "codex"

    finding = {
        "title": "Fix foo bug in /Users/alice/secret-repo",
        "oracle": "python_exception",
        "summary": "Crash on /home/bob/work/foo.py",
        "where": "/Users/alice/secret-repo/scripts/foo.py",
    }
    res = bq.review_and_grade_patch(wt, "base-ref", finding, author_engine="claude", runner=fake_runner, agents=["claude", "codex"])
    assert res["ok"] is True
    assert res["verdict"] == "pass"
    assert res["score"] == 4.25
    assert res["reviewer"] == "codex"
    assert res["cross_model"] is True
    assert res["gates_failed"] == 0
    assert "cross-model vs `claude`" in res["summary_md"]
    assert seen_calls and seen_calls[0]["agents"] == ["codex", "claude"] and seen_calls[0]["mode"] == "review"
    assert seen_calls[0]["cwd"] != wt and seen_calls[0]["cwd_exists"] is True and seen_calls[0]["cwd_entries"] == []
    assert "/Users/alice" not in seen_calls[0]["prompt"]
    assert "/home/bob" not in seen_calls[0]["prompt"]


def test_review_falls_back_across_multiple_subscription_caps(synthetic_controls, signed_in_agents, monkeypatch, tmp_path, gl_home):
    import bughunt

    engines = []

    def run(cmd, **kwargs):
        engines.append(cmd[0])
        if cmd[0] == "codex":
            return subprocess.CompletedProcess(cmd, 1, "You've hit your weekly usage limit")
        if cmd[0] == "agy":
            result = {"status": "ERROR", "response": "You have exhausted your daily quota"}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"event": "result", "result": result}))
        return subprocess.CompletedProcess(cmd, 0, "Review complete")

    monkeypatch.setattr(harness, "binary", lambda h: h)
    monkeypatch.setattr(bughunt.subprocess, "run", run)
    reviewed = bughunt.run_agent_with_fallback("Review this patch", tmp_path, agents=["codex", "agy", "gemini", "claude"], mode="review")
    assert reviewed == ("Review complete", 0, "gemini")
    assert engines == ["codex", "agy", "gemini"]


def test_review_and_grade_patch_app_requires_ux_craft(git_repo, monkeypatch, gl_home):
    wt = _make_patch_repo(git_repo, "rev-app", "app/dashboard.html", "<div>fixed</div>\n")
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng in ("claude", "codex") else "missing")
    monkeypatch.setattr(audit, "contracts", lambda *a, **kw: {"ok": True, "failed": [], "checks": {}})

    # Missing ux_craft -> demoted
    def missing_ux(_prompt):
        return json.dumps({"verdict": "pass", "scores": {"root_cause": 4.5, "test_rigor": 4.0, "minimalism": 4.0, "safety": 4.0}}), 0, "codex"

    finding = {"title": "Fix layout", "oracle": "layout_issue", "summary": "Overflow", "where": "app/dashboard.html"}
    res_bad = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=missing_ux, agents=["claude", "codex"])
    assert res_bad["ok"] is False
    assert res_bad["verdict"] == "demote"
    assert "ux_craft" in res_bad["feedback"]

    # Supplying ux_craft >= 3.0 -> passes
    def with_ux(_prompt):
        return json.dumps({
            "verdict": "pass",
            "scores": {"root_cause": 4.0, "test_rigor": 4.0, "minimalism": 4.0, "safety": 4.0, "ux_craft": 4.5},
            "summary": "Clean dark/light fix.",
        }), 0, "codex"

    res_ok = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=with_ux, agents=["claude", "codex"])
    assert res_ok["ok"] is True
    assert res_ok["verdict"] == "pass"
    assert res_ok["score"] == 4.1


def test_review_and_grade_patch_repair_and_demote_thresholds(git_repo, monkeypatch, gl_home):
    wt = _make_patch_repo(git_repo, "rev-thresh", "scripts/foo.py", "def fix():\n    return 1\n")
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng in ("claude", "codex") else "missing")
    monkeypatch.setattr(audit, "contracts", lambda *a, **kw: {"ok": True, "failed": [], "checks": {}})
    finding = {"title": "Bug", "oracle": "python_exception", "summary": "Boom", "where": "scripts/foo.py"}

    # Sub-floor dimension (2.5 < 3.0) with decent average -> repair
    def sub_floor(_p):
        return json.dumps({
            "verdict": "pass",  # agent tries to rubber-stamp; rubric must override!
            "scores": {"root_cause": 4.0, "test_rigor": 2.5, "minimalism": 4.0, "safety": 4.0},
            "feedback": "Add edge case test",
        }), 0, "codex"

    r1 = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=sub_floor, agents=["claude", "codex"])
    assert r1["ok"] is False
    assert r1["verdict"] == "repair"

    # Borderline average (3.25 < 3.5 ship bar) -> repair
    def borderline(_p):
        return json.dumps({
            "verdict": "pass",
            "scores": {"root_cause": 3.5, "test_rigor": 3.0, "minimalism": 3.5, "safety": 3.0},
        }), 0, "codex"

    r2 = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=borderline, agents=["claude", "codex"])
    assert r2["ok"] is False
    assert r2["verdict"] == "repair"

    # Severe score (< 2.0 floor) -> demote
    def severe(_p):
        return json.dumps({
            "verdict": "repair",
            "scores": {"root_cause": 1.5, "test_rigor": 2.0, "minimalism": 2.0, "safety": 2.0},
        }), 0, "codex"

    r3 = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=severe, agents=["claude", "codex"])
    assert r3["ok"] is False
    assert r3["verdict"] == "demote"


def test_review_and_grade_patch_fail_closed_on_critical_contract(git_repo, monkeypatch, gl_home):
    # Secret leaked into diff -> fails closed immediately without invoking LLM runner
    fake_tok = "ghp_" + "A" * 36
    wt = _make_patch_repo(git_repo, "rev-secret", "scripts/foo.py", f'TOKEN = "{fake_tok}"\n')
    called = []

    def should_not_run(*_a, **_kw):
        called.append(True)
        return "{}", 0, "codex"

    finding = {"title": "Leak", "oracle": "security", "summary": "Bad", "where": "scripts/foo.py"}
    res = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=should_not_run, agents=["claude", "codex"])
    assert res["ok"] is False
    assert res["verdict"] == "demote"
    assert res["gates_failed"] >= 1
    assert not called
    # The label names the reviewer that would run, not an unready configured harness.
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng == "claude" else "missing")
    fallbacks: list[tuple] = []
    monkeypatch.setattr(harness, "_emit_fallback", lambda *args: fallbacks.append(args))
    res_missing = bq.review_and_grade_patch(wt, "base-ref", finding, "claude", runner=should_not_run, agents=["claude", "codex"])
    assert (res_missing["reviewer"], res_missing["cross_model"]) == ("claude", False)
    assert "same-model fallback" in res_missing["summary_md"] and not called
    assert fallbacks == []  # naming a reviewer launches nothing, so it records no model_fallback

    # Non-critical NoScopeCreep contract failure -> repair with gates_failed=1
    wt2 = _make_patch_repo(git_repo, "rev-scope", "scripts/foo.py", "def fix():\n    return 2\n")
    monkeypatch.setattr(
        audit,
        "contracts",
        lambda *a, **kw: {
            "ok": False,
            "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": 0.91}],
            "checks": {},
        },
    )
    res_scope = bq.review_and_grade_patch(
        wt2, "base-ref", finding, "claude",
        runner=lambda _p: (json.dumps({"verdict": "pass", "scores": {"root_cause": 4.0, "test_rigor": 4.0, "minimalism": 4.0, "safety": 4.0}}), 0, "codex"),
        agents=["claude", "codex"],
    )
    assert res_scope["ok"] is False
    assert res_scope["verdict"] == "repair"
    assert res_scope["gates_failed"] == 1


# ---------------------------------------------------------------------------
# 4. collect_app_tryout_evidence
# ---------------------------------------------------------------------------

def test_collect_app_tryout_evidence_skips_non_darwin_or_non_app(tmp_path, monkeypatch, gl_home):
    finding = {"fingerprint": "abc123", "title": "Py bug", "oracle": "python_exception"}
    monkeypatch.setattr(sys, "platform", "linux")
    res_linux = bq.collect_app_tryout_evidence(tmp_path, "main", finding, tmp_path / "run", ["app/dashboard.html"])
    assert res_linux == {"ran": False, "markdown": "", "shots": [], "checklist_suggestion": ""}

    monkeypatch.setattr(sys, "platform", "darwin")
    res_py = bq.collect_app_tryout_evidence(tmp_path, "main", finding, tmp_path / "run", ["scripts/bughunt.py"])
    assert res_py == {"ran": False, "markdown": "", "shots": [], "checklist_suggestion": ""}


def test_collect_app_tryout_evidence_before_after_diff_and_privacy(git_repo, tmp_path, monkeypatch, gl_home):
    wt = _make_patch_repo(git_repo, "ev-repo", "app/dashboard.html", "<div>after</div>\n")
    monkeypatch.setattr(sys, "platform", "darwin")

    def fake_capture(cwd: Path, out_dir: Path):
        shot_dir = out_dir / "screenshots"
        is_after = out_dir.name == "after"
        light = _make_png(shot_dir / "dashboard-light-1280x820.png", (10, 20, 30) if not is_after else (200, 20, 30))
        dark = _make_png(shot_dir / "dashboard-dark-1280x820.png", (5, 5, 5))
        return [str(light), str(dark)], {"page_errors": 0}, []

    monkeypatch.setattr(tryout, "_capture_uitest_shots", fake_capture)
    run_dir = tmp_path / "run"
    finding = {
        "fingerprint": "deadbeef01",
        "title": "Fix layout clip in /Users/alice/dev/app/dashboard.html",
        "oracle": "layout_issue",
    }
    res = bq.collect_app_tryout_evidence(wt, "base-ref", finding, run_dir, ["app/dashboard.html", "tests/test_dash.cjs"])
    assert res["ran"] is True
    assert len(res["shots"]) == 4
    assert "dashboard-light-1280x820" in res["markdown"]
    assert "100.00%" in res["markdown"]
    assert "0.00%" in res["markdown"]
    assert "/Users/" not in res["markdown"]
    assert "/home/" not in res["markdown"]
    assert "/Users/" not in res["checklist_suggestion"]
    assert "`app/dashboard.html`" in res["checklist_suggestion"]


# ---------------------------------------------------------------------------
# 5. reap_fixed_draft_prs
# ---------------------------------------------------------------------------

def test_reap_fixed_draft_prs_closes_fixed_and_keeps_failing(git_repo, tmp_path, monkeypatch, gl_home):
    bare = git_repo("origin.git", bare=True)
    repo = git_repo("work")
    _git(repo, "remote", "add", "origin", str(bare))
    (repo / "scripts").mkdir()
    (repo / "scripts" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "main fixed")
    _git(repo, "push", "-q", "-u", "origin", "main")

    # PR #101: test passes on origin/main and verifies isolated reaper env (bug already fixed!)
    _git(repo, "checkout", "-q", "-b", "bughunt/2026-11-30-aaa111")
    (repo / "tests" / "test_already_fixed.py").write_text(
        "import os, sys; sys.path.insert(0, 'scripts'); import calc\n"
        "def test_ok():\n"
        "    assert os.environ['GREENLIGHT_USAGE'] == 'off'\n"
        "    assert os.environ['GREENLIGHT_TMUX_SOCKET'].startswith('gl-reap-')\n"
        f"    assert os.environ['GREENLIGHT_HOME'] != {str(gl_home)!r}\n"
        "    assert calc.add(1, 2) == 3\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pr 101")
    _git(repo, "push", "-q", "origin", "bughunt/2026-11-30-aaa111")

    # PR #102: test still fails on origin/main
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "bughunt/2026-11-30-bbb222")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_still_buggy.py").write_text(
        "def test_fail():\n    assert 1 == 2\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pr 102")
    _git(repo, "push", "-q", "origin", "bughunt/2026-11-30-bbb222")

    # PR #107: empty test file must never exit 0 and falsely close the PR
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "bughunt/2026-11-30-eee555")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_empty_only.py").write_text('"""No tests here."""\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "pr 107")
    _git(repo, "push", "-q", "origin", "bughunt/2026-11-30-eee555")
    _git(repo, "checkout", "-q", "main")

    prs_json = json.dumps([
        {"number": 101, "headRefName": "bughunt/2026-11-30-aaa111", "title": "Fixed bug", "isDraft": True,
         "isCrossRepository": False, "files": [{"path": "tests/test_already_fixed.py"}, {"path": "scripts/calc.py"}]},
        {"number": 102, "headRefName": "bughunt/2026-11-30-bbb222", "title": "Still open bug", "isDraft": True,
         "isCrossRepository": False, "files": [{"path": "tests/test_still_buggy.py"}]},
        {"number": 103, "headRefName": "bughunt/2026-11-30-ccc333", "title": "Ready PR", "isDraft": False,
         "isCrossRepository": False, "files": [{"path": "tests/test_already_fixed.py"}]},
        {"number": 104, "headRefName": "bughunt/2026-11-30-ddd444", "title": "No tests", "isDraft": True,
         "isCrossRepository": False, "files": [{"path": "scripts/calc.py"}]},
        {"number": 105, "headRefName": "bughunt/2026-11-30-aaa111", "title": "Fork PR", "isDraft": True,
         "isCrossRepository": True, "files": [{"path": "tests/test_already_fixed.py"}]},
        {"number": 106, "headRefName": "feature/manual-pr", "title": "Manual branch", "isDraft": True,
         "isCrossRepository": False, "files": [{"path": "tests/test_already_fixed.py"}]},
        {"number": 107, "headRefName": "bughunt/2026-11-30-eee555", "title": "Empty test", "isDraft": True,
         "isCrossRepository": False, "files": [{"path": "tests/test_empty_only.py"}]},
    ])

    gh_calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd and cmd[0] == "gh":
            gh_calls.append(list(cmd))
            if cmd[:3] == ["gh", "pr", "list"]:
                assert "isCrossRepository" in " ".join(cmd)
                return subprocess.CompletedProcess(cmd, 0, prs_json, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, *a, **kw)

    real_which = bq.shutil.which
    monkeypatch.setattr(bq.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else real_which(name))
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Dry-run: never posts comment or closes PR
    dry = bq.reap_fixed_draft_prs(repo, base_ref="origin/main", dry_run=True)
    by_pr_dry = {r["pr"]: r["action"] for r in dry}
    assert by_pr_dry == {
        101: "would_close", 102: "kept", 103: "skipped", 104: "skipped",
        105: "skipped", 106: "skipped", 107: "skipped",
    }
    assert not any(c[:3] in (["gh", "pr", "close"], ["gh", "pr", "comment"]) for c in gh_calls)

    # Live run: comments with short SHA and closes PR #101 with --delete-branch
    gh_calls.clear()
    live = bq.reap_fixed_draft_prs(repo, base_ref="origin/main", dry_run=False)
    by_pr_live = {r["pr"]: r["action"] for r in live}
    assert by_pr_live == {
        101: "closed", 102: "kept", 103: "skipped", 104: "skipped",
        105: "skipped", 106: "skipped", 107: "skipped",
    }
    comment_calls = [c for c in gh_calls if c[:3] == ["gh", "pr", "comment"]]
    close_calls = [c for c in gh_calls if c[:3] == ["gh", "pr", "close"]]
    assert len(comment_calls) == 1 and "101" in comment_calls[0]
    assert len(close_calls) == 1 and "101" in close_calls[0] and "--delete-branch" in close_calls[0]


# ---------------------------------------------------------------------------
# 6. render_nightly_html
# ---------------------------------------------------------------------------

def test_render_nightly_html_escapes_xss_and_strips_pii(tmp_path, gl_home):
    run_dir = tmp_path / "runs" / "2026-11-30_023000"
    latest_path = tmp_path / "latest.html"
    b_png = _make_png(run_dir / "evidence" / "fp1" / "before" / "screenshots" / "dashboard-light.png", (10, 10, 10))
    a_png = _make_png(run_dir / "evidence" / "fp1" / "after" / "screenshots" / "dashboard-light.png", (90, 90, 90))

    ranked = [{
        "fingerprint": "fp1",
        "priority": 95,
        "auto_pr": True,
        "oracle": "security",
        "title": '<script>alert("xss")</script> in /Users/alice/repo',
        "summary": 'Bad output "/home/bob/secret" <img src=x onerror=alert(1)>',
        "where": "app/dashboard.html",
        "trace_path": "/Users/alice/.greenlight/bughunt/runs/x/traces/min.jsonl",
    }]
    pr_outcomes = [
        {"status": "opened", "priority": 95, "fingerprint": "fp1", "title": "Fix <b>xss</b>", "pr_url": "https://github.com/o/r/pull/1"},
        {"status": "demoted_review", "priority": 70, "fingerprint": "fp2", "title": "Bad link", "pr_url": "javascript:alert(1)", "note": "/Users/alice/tmp"},
    ]
    metrics = {"soak": {"rss_max_mb": 142.5, "rpc_p95_ms": 18.2}}
    track_status = {
        "baseline": {"status": "ok", "detail": "1.2s"},
        "llm_diff": {"status": "error", "detail": "failed in /Users/alice/work"},
    }
    evidence_map = {
        "fp1": {
            "ran": True,
            "shots": [str(b_png), str(a_png)],
            "checklist_suggestion": "- `app/dashboard.html`: check <script> escaping",
        }
    }

    out = bq.render_nightly_html(run_dir, ranked, pr_outcomes, metrics, track_status, evidence_map=evidence_map, latest_path=latest_path)
    assert out == run_dir / "report.html"
    assert out.is_file()
    assert latest_path.is_file()

    for html_text in (out.read_text(), latest_path.read_text()):
        assert "<script>alert" not in html_text
        assert "&lt;script&gt;alert" in html_text
        assert "javascript:alert" not in html_text
        assert 'href=\'https://github.com/o/r/pull/1\'' in html_text
        assert "/Users/alice" not in html_text
        assert "/home/bob" not in html_text
        assert "&lt;run-dir&gt;/traces/min.jsonl" in html_text
        assert "dashboard-light.png" in html_text
        assert "Suggested Lifecycle Checklist Triggers" in html_text


def test_cli_pick_reviewer_and_reap(synthetic_controls, monkeypatch, capsys, gl_home):
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng == "codex" else "missing")
    assert bq.main(["pick-reviewer", "claude"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"reviewer": "codex", "cross_model": True}

    monkeypatch.setattr(bq, "reap_fixed_draft_prs", lambda *a, **kw: [{"pr": 7, "action": "would_close", "reason": "ok"}])
    assert bq.main(["reap", "--dry-run"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2[0]["pr"] == 7


# ---------------------------------------------------------------------------
# 7. Regression tests for PR #268 review findings (#86 & #87)
# ---------------------------------------------------------------------------

def test_deterministic_contracts_strict_skip_regex_and_malformed_diff(monkeypatch, gl_home):
    # Benign "skip" tokens in tests (CLI flags, comments) must NOT trigger hard demote
    benign_diff = (
        "diff --git a/tests/test_flags.py b/tests/test_flags.py\n"
        "--- a/tests/test_flags.py\n"
        "+++ b/tests/test_flags.py\n"
        "@@ -1,2 +1,7 @@\n"
        " def test_cli_flags():\n"
        "+    # Graceful skip when bq is None\n"
        "+    flags = ['--skip-git-repo-check', '--dangerously-skip-permissions', '--skip-llm', '--skip-reap']\n"
        "+    assert len(flags) == 4\n"
    )
    ok, reasons = bq._check_deterministic_contracts(benign_diff, goal="Test CLI flags")
    assert ok is True and reasons == [], reasons

    # Real test-skip/focus directives MUST trigger GenuineFix hard-demote
    for directive in (
        "@pytest.mark.skip(reason='flaky')",
        "pytest.skip('later')",
        "@unittest.skip('later')",
        "@unittest.skipIf(True, 'no')",
        "@pytest.mark.xfail",
        "it.skip('broken', () => {})",
        "describe.only('focus', () => {})",
        "t.Skip('go')",
        "@Disabled",
        "@Ignore",
    ):
        bad_diff = (
            "diff --git a/tests/test_bad.py b/tests/test_bad.py\n"
            "--- a/tests/test_bad.py\n"
            "+++ b/tests/test_bad.py\n"
            "@@ -1 +1,2 @@\n"
            f"+{directive}\n"
        )
        ok_bad, reasons_bad = bq._check_deterministic_contracts(bad_diff, goal="Fix")
        assert ok_bad is False and any("Skip/only directive added" in r for r in reasons_bad), (directive, reasons_bad)

    # ValueError from audit.secrets on malformed diff header is caught cleanly inside _run_patch_contracts
    monkeypatch.setattr(audit, "secrets", lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("ambiguous diff header")))
    ok_err, crit_err, reasons_err = bq._run_patch_contracts("diff --git a/x b/x\n", "Fix", ["x"])
    assert ok_err is False and crit_err is True and any("SafeToPublish:" in r for r in reasons_err)


def test_leak_re_pre_send_guard_and_sanitization(git_repo, monkeypatch, gl_home):
    # Private term in leak.re blocks BEFORE audit.contracts or reviewer is called
    (gl_home / "leak.re").write_text("topsecretcodename\n")
    diag._leak = False
    try:
        wt = _make_patch_repo(git_repo, "rev-leak", "scripts/foo.py", "VAL = 'topsecretcodename'\n")
        contracts_called: list[bool] = []
        runner_called: list[bool] = []
        monkeypatch.setattr(audit, "contracts", lambda *a, **kw: contracts_called.append(True) or {"ok": True, "failed": []})

        finding = {"title": "Fix bug", "oracle": "python_exception", "summary": "Clean summary", "where": "scripts/foo.py"}
        res = bq.review_and_grade_patch(
            wt, "base-ref", finding, "claude",
            runner=lambda *_a, **_kw: runner_called.append(True) or ("{}", 0, "codex"),
            agents=["claude", "codex"],
        )
        assert res["ok"] is False and res["verdict"] == "demote"
        assert not contracts_called and not runner_called
        assert "topsecretcodename" not in res["feedback"]
        assert "topsecretcodename" not in res["summary_md"]

        # Private term in finding metadata also blocks before sending
        wt_clean = _make_patch_repo(git_repo, "rev-leak-finding", "scripts/foo.py", "VAL = 1\n")
        finding_leak = {"title": "Crash in topsecretcodename", "oracle": "python_exception", "summary": "Boom", "where": "scripts/foo.py"}
        res_f = bq.review_and_grade_patch(
            wt_clean, "base-ref", finding_leak, "claude",
            runner=lambda *_a, **_kw: runner_called.append(True) or ("{}", 0, "codex"),
            agents=["claude", "codex"],
        )
        assert res_f["ok"] is False and res_f["verdict"] == "demote" and not contracts_called and not runner_called

        # _sanitize_text redacts leak.re matches
        assert "topsecretcodename" not in bq._sanitize_text("see topsecretcodename here")
        assert "<redacted>" in bq._sanitize_text("see topsecretcodename here")

        # Invalid leak.re fails closed
        (gl_home / "leak.re").write_text("[unclosed\n")
        diag._leak = False
        res_inv = bq.review_and_grade_patch(
            wt_clean, "base-ref", finding, "claude",
            runner=lambda *_a, **_kw: runner_called.append(True) or ("{}", 0, "codex"),
            agents=["claude", "codex"],
        )
        assert res_inv["ok"] is False and res_inv["verdict"] == "demote" and not contracts_called and not runner_called
    finally:
        (gl_home / "leak.re").unlink(missing_ok=True)
        diag._leak = False


def test_review_verdict_precedence_nan_scores_agy_ndjson_and_base_ref(git_repo, monkeypatch, gl_home):
    # Severe scores must demote even when gates_failed > 0
    ok_v, verd_v = bq._decide_review_verdict(
        {"average": 1.5, "min_score": 1.5, "verdict": "fail"},
        req_verdict="repair",
        critical_contract=False,
        gates_failed=1,
    )
    assert (ok_v, verd_v) == (False, "demote")

    # Non-finite scores (NaN, inf, -inf) must be ignored, never clamped to 5.0
    parsed = bq._extract_patch_scores({"root_cause": "NaN", "test_rigor": "inf", "minimalism": "-inf", "safety": 4.2})
    assert list(parsed.keys()) == ["safety"] and parsed["safety"]["score"] == 4.2

    # agy stream-json NDJSON output is unwrapped via harness.answer before JSON parsing
    wt = _make_patch_repo(git_repo, "rev-agy", "scripts/foo.py", "def ok():\n    return 1\n")
    monkeypatch.setattr(harness, "unavailable", lambda eng, **kw: None if eng in ("claude", "agy") else "missing")
    monkeypatch.setattr(audit, "contracts", lambda *a, **kw: {"ok": True, "failed": [], "checks": {}})
    review_json = json.dumps({
        "verdict": "pass",
        "scores": {"root_cause": 4.5, "test_rigor": 4.0, "minimalism": 4.5, "safety": 4.0},
        "summary": "Looks good from agy.",
    })
    agy_ndjson = "\n".join([
        json.dumps({"event": "thought", "text": "reviewing"}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": f"```review-json\n{review_json}\n```"}}),
    ])
    res_agy = bq.review_and_grade_patch(
        wt, "base-ref", {"title": "Fix", "oracle": "python_exception", "summary": "Ok", "where": "scripts/foo.py"},
        author_engine="claude",
        runner=lambda *_a, **_kw: (agy_ndjson, 0, "agy"),
        agents=["claude", "agy"],
    )
    assert res_agy["ok"] is True and res_agy["verdict"] == "pass" and res_agy["score"] == 4.25

    # Invalid base_ref fails closed upfront
    for bad_ref in ("--exec=id", "-bad", "main..HEAD", "bad ref"):
        with pytest.raises(ValueError):
            bq.review_and_grade_patch(wt, bad_ref, {}, "claude", agents=["claude"])
        with pytest.raises(ValueError):
            bq.reap_fixed_draft_prs(wt, base_ref=bad_ref)


def test_reaper_isolation_provenance_helpers_both_symlink_and_worktree_prune(git_repo, tmp_path, monkeypatch, gl_home):
    # Provenance: missing isCrossRepository fails closed; helper-only & UI-suite PRs skipped
    assert bq._check_reaper_pr_eligible({
        "isDraft": True, "headRefName": "bughunt/2026-11-30-aaa", "files": [{"path": "tests/test_a.py"}],
    })[0] is None
    assert bq._check_reaper_pr_eligible({
        "isDraft": True, "isCrossRepository": False, "headRefName": "bughunt/2026-11-30-aaa",
        "files": [{"path": "tests/conftest.py"}, {"path": "tests/js_harness.cjs"}, {"path": "tests/diff_fuzz.cjs"}, {"path": "tests/test_uitest.py"}, {"path": "tests/test_uitest_l1.py"}],
    })[0] is None

    # Helper + runnable test: checkout both, run only test_*.py
    head_ref, checkout_files, runnable_files, err = bq._check_reaper_pr_eligible({
        "isDraft": True, "isCrossRepository": False, "headRefName": "bughunt/2026-11-30-aaa",
        "files": [{"path": "tests/conftest.py"}, {"path": "tests/test_real.py"}, {"path": "tests/test_uitest.py"}],
    })
    assert head_ref == "bughunt/2026-11-30-aaa" and err == ""
    assert checkout_files == ["tests/conftest.py", "tests/test_real.py", "tests/test_uitest.py"]
    assert runnable_files == ["tests/test_real.py"]

    # _build_reaper_env strips host credentials and isolates HOME while keeping PATH/UV_CACHE_DIR
    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret2")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    monkeypatch.setenv("GREENLIGHT_RUN", "run-123")
    env_tmp = tmp_path / "reap-env"
    env = bq._build_reaper_env(tmp_path, env_tmp)
    for stripped in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SSH_AUTH_SOCK", "GREENLIGHT_RUN"):
        assert stripped not in env
    assert env["HOME"] == str(env_tmp / "home")
    assert env["GREENLIGHT_HOME"] == str(env_tmp / "gl-home")
    assert env["GREENLIGHT_DEV_HOME"] == str(env_tmp / "dev-home")
    assert env.get("PATH") and env.get("UV_CACHE_DIR")

    # Symlink under tests/ is rejected; kind=="both" runs both pytest AND script
    wt = tmp_path / "fake-wt"
    (wt / "tests").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("def test_escape():\n    assert True\n")
    (wt / "tests" / "test_sym.py").symlink_to(outside)
    assert bq._reap_test_cmds(wt, "tests/test_sym.py") is None

    both_file = wt / "tests" / "test_both.py"
    both_file.write_text(
        "def test_pytest_part():\n    assert True\n\n"
        "if __name__ == '__main__':\n    raise SystemExit(1)\n"
    )
    both_cmds = bq._reap_test_cmds(wt, "tests/test_both.py")
    assert both_cmds is not None and len(both_cmds) == 2
    real_kill = bq._kill_tmux_socket
    tmux_killed: list[str] = []
    monkeypatch.setattr(bq, "_kill_tmux_socket", lambda sock: tmux_killed.append(sock))
    ok_both, ran_both = bq._run_reaper_tests(wt, ["tests/test_both.py"])
    assert ok_both is False and ran_both == 2  # pytest passed, __main__ failed!
    assert len(tmux_killed) == 1 and tmux_killed[0].startswith("gl-reap-")

    # Low disk skips reaper evaluation & evidence before-worktree
    monkeypatch.setattr(bq, "_has_disk_space", lambda *_a, **_kw: (False, 1.1))
    pr_skip = bq._evaluate_one_draft_pr(
        tmp_path,
        {"number": 99, "isDraft": True, "isCrossRepository": False, "headRefName": "bughunt/2026-11-30-aaa", "files": [{"path": "tests/test_a.py"}]},
        "origin/main", "abc1234", dry_run=True, repo_args=[],
    )
    assert pr_skip["action"] == "skipped" and "low disk" in pr_skip["reason"]

    # _temp_detached_worktree runs worktree remove --force AND worktree prune when add times out
    git_cmds: list[list[str]] = []

    def fake_wt_run(cmd, *a, **kw):
        git_cmds.append(list(cmd))
        if "add" in cmd:
            raise subprocess.TimeoutExpired(cmd, 60)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_wt_run)
    with pytest.raises(subprocess.TimeoutExpired), bq._temp_detached_worktree(tmp_path, "origin/main"):
        pass
    assert any("remove" in c and "--force" in c for c in git_cmds), git_cmds
    assert any("prune" in c for c in git_cmds), git_cmds

    # _kill_tmux_socket invokes tmux kill-server when socket exists in TMUX_TMPDIR
    fake_tmux_root = tmp_path / "tmux-tmp"
    sock_dir = fake_tmux_root / f"tmux-{bq.os.getuid()}"
    sock_dir.mkdir(parents=True)
    (sock_dir / "gl-reap-test").write_text("")
    monkeypatch.setenv("TMUX_TMPDIR", str(fake_tmux_root))
    kill_calls: list[list[str]] = []
    monkeypatch.setattr(bq.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **kw: kill_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    real_kill("gl-reap-test")
    assert kill_calls == [["/usr/bin/tmux", "-L", "gl-reap-test", "kill-server"]]
