"""Direct unit tests and architectural invariants for `scripts/gl_core/`."""
from __future__ import annotations

import ast
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
GL_CORE_DIR = SCRIPTS / "gl_core"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from gl_core import evaluator, forge, lifecycle, report, verify_store  # noqa: E402


# ---- Architectural invariants ------------------------------------------------


def test_gl_core_is_stdlib_only_and_never_mutates_sys_path() -> None:
    stdlib = sys.stdlib_module_names
    top_scripts = {p.stem for p in SCRIPTS.glob("*.py") if p.stem != "__init__"}
    files = sorted(GL_CORE_DIR.glob("*.py"))
    assert {p.name for p in files} >= {"__init__.py", "lifecycle.py", "verify_store.py", "evaluator.py", "report.py", "forge.py"}

    for path in files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "path" and isinstance(node.value, ast.Name) and node.value.id == "sys":
                pytest.fail(f"{path.name}:{node.lineno} must not access or mutate sys.path")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    assert root in stdlib or root == "gl_core", f"{path.name}:{node.lineno}: non-stdlib import {alias.name}"
                    assert root not in top_scripts, f"{path.name}:{node.lineno}: upward import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    continue
                assert node.level == 0, f"{path.name}:{node.lineno}: relative import escapes gl_core"
                if node.module:
                    root = node.module.split(".", 1)[0]
                    assert root in stdlib or root == "gl_core", f"{path.name}:{node.lineno}: non-stdlib import {node.module}"
                    assert root not in top_scripts, f"{path.name}:{node.lineno}: upward import {node.module}"


def test_evaluator_has_zero_subprocess_io() -> None:
    src = (GL_CORE_DIR / "evaluator.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="evaluator.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] != "subprocess"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".", 1)[0] != "subprocess"
        elif isinstance(node, ast.Name):
            assert node.id != "subprocess"


# ---- gl_core.lifecycle -------------------------------------------------------


def _fake_lifecycle_gl(tmp_path: Path, *, trusted: tuple[dict[str, Any] | None, bool] = (None, False)) -> Any:
    root = tmp_path / "root"
    state = tmp_path / "state"
    (root / "lifecycles").mkdir(parents=True, exist_ok=True)
    (state / "lifecycles").mkdir(parents=True, exist_ok=True)
    (root / "lifecycles" / "default.md").write_text(
        "# default lifecycle\n\nOptions: `solo` `milestone=Rel-`\n\n"
        "1. `mr_open` — Open MR\n2. `ci_green` — CI green\n3. `merge` — Merge\n\n"
        "## Rules\n\nBe careful.\n",
        encoding="utf-8",
    )
    trust_store = state / "trust.json"
    trust_store.write_text("{}", encoding="utf-8")
    warned: list[Any] = []
    trust_mod = SimpleNamespace(
        LIFECYCLE=".greenlight/lifecycle.md",
        PROMPTS=".greenlight/prompts",
        STORE=trust_store,
        trusted=lambda _m: trusted,
        warn=lambda snap, kind: warned.append((snap, kind)),
    )
    gl = SimpleNamespace(
        ROOT=root,
        STATE=state,
        UNTRUSTED={},
        REPO_IDS={},
        REPO_MAIN_TTL=300,
        _CACHE_LOCK=threading.Lock(),
        _LIFECYCLE_CACHE={},
        warned=warned,
        _mod=lambda _name: trust_mod,
        _repo_config=SimpleNamespace(read_repo=lambda _m: None),
        repo_main=lambda _p: None,
        ade_common=SimpleNamespace(git=lambda *_a: "git" + "@github.com:Org/Repo.git",
                                   _primary_remote_url=lambda _p: "git" + "@github.com:Org/Repo.git"),
        _file_stat_key=lambda p: lifecycle.file_stat_key(p, stat_key_fn=lambda _p, st: (st.st_mtime_ns, st.st_size, st.st_ino)),
        _prompts_stat_key=lambda m: lifecycle.prompts_stat_key(m, stat_key_fn=lambda _p, st: (st.st_mtime_ns, st.st_size, st.st_ino)),
    )
    gl._own_lifecycle = lambda p: lifecycle.own_lifecycle(p, state=gl.STATE)
    gl._repo_lifecycle = lambda p: lifecycle.repo_lifecycle(p, gl=gl)
    gl._base_source = lambda p, repo=True: lifecycle.base_source(p, repo=repo, gl=gl)
    gl._kind_base = lambda p, src: lifecycle.kind_base(p, src, gl=gl)
    gl.lifecycle_source = lambda p: lifecycle.lifecycle_source(p, gl=gl)
    gl._base_id = lambda p, k, f=None: lifecycle.base_id(p, k, f, gl=gl)
    gl._follow_base = lambda p, d, st: lifecycle.follow_base(p, d, st, gl=gl)
    gl._lifecycle_cache_key = lambda p: lifecycle.lifecycle_cache_key(p, gl=gl)
    gl.lifecycle_doc = lambda p: lifecycle.lifecycle_doc(p, gl=gl)
    return gl


def test_lifecycle_parse_format_options_and_validation(tmp_path: Path) -> None:
    assert lifecycle.lifecycle_names("acme/app") == ["acme__app.md", "app.md"]
    assert lifecycle.lifecycle_names("/tmp/myrepo") == ["myrepo.md"]
    assert lifecycle.lifecycle_names("") == []

    md = (
        "# acme lifecycle\n\nIntro line.\n\n"
        "Options: `solo` `merge_method=squash`\n\n"
        "1. `precheck` — Run local check Done: `signoff` Run: `make check` Owner: `me` Phase: `build`\n"
        "2. `mr_open` — Open MR\n"
        "3. `qa` — QA check Done: `label=qa-ok` Owner: `reviewers` Phase: `verify`\n"
        "4. `ci_job` — Custom CI Done: `check=unit` Phase: `verify`\n"
        "5. `merge` — Merge\n"
        "6. `deploy` — Deploy Done: `signoff`\n\n"
        "## Rules\n\nRule A\n\n## Rules\n\nRule B\n\n## Checklist\n\n- item\n\n## Local Checks\n\n- make lint\n"
    )
    doc = lifecycle.parse_lifecycle(tmp_path / "acme.md", md, "yours", root=tmp_path)
    assert doc["intro"] == "Intro line."
    assert doc["options"] == {"solo": "", "merge_method": "squash"}
    assert doc["rules"] == "Rule A\n\nRule B"
    assert doc["checklist"] == "- item"
    assert doc["local_checks"] == "- make lint"
    assert [s["key"] for s in doc["stages"]] == ["precheck", "mr_open", "qa", "ci_job", "merge", "deploy"]
    assert lifecycle.split_merge([s["key"] for s in doc["stages"]]) == (
        ["precheck", "mr_open", "qa", "ci_job", "merge"],
        ["deploy"],
    )

    rendered = lifecycle.lifecycle_md("acme", doc)
    reparsed = lifecycle.parse_lifecycle(tmp_path / "acme.md", rendered, "yours", root=tmp_path)
    assert reparsed["stages"] == doc["stages"]
    assert reparsed["options"] == doc["options"]

    # Validation errors
    assert not lifecycle.writes("acme", {"stages": []})
    with pytest.raises(ValueError, match=r"digits and _ only: qa, my stage$"):
        lifecycle.lifecycle_md("acme", {"stages": [{"key": "qa"}, {"key": "qa"}, {"key": "my stage"}, {"key": "merge"}]})
    assert not lifecycle.writes("acme", {"stages": [{"key": "merge"}, {"key": "ci_green"}]})
    assert not lifecycle.writes("acme", {"stages": [{"key": "merge"}, {"key": "post", "done": "check=x"}]})
    assert not lifecycle.writes("acme", {"stages": [{"key": "early", "done": "label=x"}, {"key": "mr_open"}]})
    with pytest.raises(ValueError):
        lifecycle.format_stage(1, {"key": "custom", "done": "bad"})
    with pytest.raises(ValueError):
        lifecycle.format_stage(1, {"key": "custom", "done": "signoff", "run": "echo `hi`"})
    with pytest.raises(ValueError):
        lifecycle.format_stage(1, {"key": "custom", "done": "signoff", "owner": "nobody"})
    with pytest.raises(ValueError):
        lifecycle.format_stage(1, {"key": "custom", "done": "signoff", "phase": "bogus"})
    with pytest.raises(ValueError):
        lifecycle.format_options({"bad-key": "1"})
    with pytest.raises(ValueError):
        lifecycle.format_options({"ok": "bad`val"})


def test_lifecycle_options_helpers_and_urls() -> None:
    assert lifecycle.opt_val({"a": "1"}, "a") == "1"
    assert lifecycle.opt_val({"a"}, "a", "d") == "d"
    assert lifecycle.repo_bot({"review_bot": "none"}, default_bot="bot") is None
    assert lifecycle.repo_bot({"review_bot": "coderabbit"}, default_bot="bot") == "coderabbit"
    assert lifecycle.repo_bot({}, default_bot="bot") == "bot"
    assert lifecycle.repo_merge_method({"merge_method": "rebase"}, default_method="squash") == "rebase"
    assert lifecycle.repo_merge_method({"merge_method": "bogus"}, default_method="squash") == "squash"
    assert lifecycle.repo_auto_stack({"auto_stack": "false"}, config={"auto_stack": True}) is False
    assert lifecycle.repo_auto_stack({}, config={"auto_stack": True}) is True
    assert lifecycle.repo_auto_opt({"automerge": ""}, "auto_merge", config={}) is True
    assert lifecycle.repo_auto_opt({"auto_merge": "off", "automerge": ""}, "auto_merge", config={}) is False
    assert lifecycle.repo_auto_opt({}, "auto_merge", config={"auto_merge": True}) is True
    assert lifecycle.repo_human_approval({"human_approval": "false"}, require_human_approval=True) is False
    assert lifecycle.repo_human_approval({"no_human_approval": ""}, require_human_approval=True) is False
    assert lifecycle.repo_human_approval({}, require_human_approval=True) is True
    for no in ("false", "no", "off", "0"):  # a flag written as off is off, not on because its name is there
        assert lifecycle.repo_auto_opt({"automerge": no}, "auto_merge", config={"auto_merge": True}) is False
        assert lifecycle.repo_human_approval({"no_human_approval": no}, require_human_approval=True) is True

    assert lifecycle.scp_url("git@github.com:Org/Repo.git") == "ssh://git@github.com/~/Org/Repo.git"
    assert lifecycle.scp_url("host:/abs/path") == "ssh://host/abs/path"
    assert lifecycle.scp_url("https://github.com/a/b") is None
    assert lifecycle.forge_key("git@ssh.github.com:Org/Repo.git") == "github.com/org/repo"
    assert lifecycle.forge_key("ssh://alice@mybox:2222/~/proj.git") == "alice@mybox:2222/proj"
    assert lifecycle.forge_key("ssh://~bad@mybox/~/proj") == ""
    assert lifecycle.forge_key("/local/path") == ""


def test_lifecycle_doc_stamping_following_and_trust(tmp_path: Path) -> None:
    gl = _fake_lifecycle_gl(tmp_path)
    doc = lifecycle.lifecycle_doc("acme/app", gl=gl)
    assert doc["source"] == "default"
    assert doc["tracks_src"] == "default"
    # Second call hits cache and clones
    doc2 = lifecycle.lifecycle_doc("acme/app", gl=gl)
    assert doc2 == doc and doc2 is not doc

    # Stamp a user copy over default, then mutate default so follow_base triggers
    stamped = lifecycle.stamped_lifecycle_md("acme/app", doc, gl=gl)
    assert lifecycle.stamp(stamped)["src"] == "default"
    own_path = gl.STATE / "lifecycles" / "acme__app.md"
    own_path.write_text(stamped, encoding="utf-8")
    (gl.ROOT / "lifecycles" / "default.md").write_text(
        "# default lifecycle\n\nOptions: `solo` `milestone=Rel-`\n\n"
        "1. `mr_open` — Open MR\n2. `ci_green` — CI green\n3. `merge` — Merge\n\n"
        "## Rules\n\nUpdated rule.\n",
        encoding="utf-8",
    )
    followed_doc = lifecycle.lifecycle_doc("acme/app", gl=gl)
    assert "rules" in followed_doc.get("follows_base", [])
    assert followed_doc["rules"] == "Updated rule."
    assert lifecycle.clone_lifecycle_doc(followed_doc)["saved"]["rules"] == "Be careful."

    # Unsent preserves followed base text
    resaved = lifecycle.stamped_lifecycle_md("acme/app", {**followed_doc, "intro": "My intro"}, unsent=("rules",), gl=gl)
    assert "Be careful." in resaved

    # Repo trust & untrusted handling + prompts
    repo_dir = tmp_path / "repo"
    (repo_dir / ".greenlight" / "prompts").mkdir(parents=True)
    (repo_dir / ".greenlight" / "prompts" / "verify.md").write_text("Check it", encoding="utf-8")
    snap = {"repo": str(repo_dir), "files": {".greenlight/lifecycle.md": "1. `merge` — M\n", ".greenlight/prompts/verify.md": "Check it"}}
    gl_untrusted = _fake_lifecycle_gl(tmp_path / "u", trusted=(snap, False))
    gl_untrusted.repo_main = lambda _p: str(repo_dir)
    assert lifecycle.repo_lifecycle("acme/app", gl=gl_untrusted) is None
    assert lifecycle.is_repo_untrusted(str(repo_dir), gl_untrusted.UNTRUSTED) is True
    assert lifecycle.repo_prompt_entry("acme/app", "verify", gl=gl_untrusted) is None
    lifecycle.warn_untrusted(gl=gl_untrusted)
    assert len(gl_untrusted.warned) == 1
    assert not gl_untrusted.UNTRUSTED

    gl_trusted = _fake_lifecycle_gl(tmp_path / "t", trusted=(snap, True))
    gl_trusted.repo_main = lambda _p: str(repo_dir)
    assert lifecycle.repo_lifecycle("acme/app", gl=gl_trusted) is not None
    assert lifecycle.repo_prompt_entry("acme/app", "verify", gl=gl_trusted) == "Check it"
    assert lifecycle.base_id("acme/app", "repo", gl=gl_trusted) is not None
    assert lifecycle.keeps_stamp("acme/app", {"src": "repo", "id": "abc"}, "repo", None, gl=gl_trusted) is True
    assert lifecycle.keeps_stamp("acme/app", {"src": "default"}, "default", "x", gl=gl_trusted) is False


def test_lifecycle_needs_mac_and_host_resolution(tmp_path: Path) -> None:
    d_plain = tmp_path / "plain"
    d_plain.mkdir()
    assert lifecycle.needs_mac_reason(d_plain) is None

    d_xcode = tmp_path / "xcode"
    (d_xcode / "App.xcodeproj").mkdir(parents=True)
    assert lifecycle.scan_mac_tree(d_xcode) == "Xcode project"

    d_ui = tmp_path / "ui"
    (d_ui / "AppUITests").mkdir(parents=True)
    assert lifecycle.scan_mac_tree(d_ui) == "GUI tests"

    d_plan = tmp_path / "plan"
    d_plan.mkdir()
    (d_plan / "App.xctestplan").write_text("{}", encoding="utf-8")
    assert lifecycle.scan_mac_tree(d_plan) == "Xcode test plan"

    d_cfg = tmp_path / "cfg"
    d_cfg.mkdir()
    (d_cfg / ".greenlight.json").write_text('{"ios": {"scheme": "App"}}', encoding="utf-8")
    assert lifecycle.scan_mac_sources(d_cfg) == "iOS app"
    (d_cfg / ".greenlight.json").write_text('{"macos": {"scheme": "App"}}', encoding="utf-8")
    assert lifecycle.scan_mac_sources(d_cfg) == "macOS app"

    d_pkg = tmp_path / "pkg"
    d_pkg.mkdir()
    (d_pkg / "Package.swift").write_text("platforms: [.macOS(.v14)]", encoding="utf-8")
    assert lifecycle.scan_mac_sources(d_pkg) == "Apple Swift package"

    d_build = tmp_path / "build"
    d_build.mkdir()
    (d_build / "Makefile").write_text("all:\n\txcodebuild test\n", encoding="utf-8")
    assert lifecycle.scan_mac_sources(d_build) == "macOS app build"

    d_swift = tmp_path / "swift"
    (d_swift / "Sources").mkdir(parents=True)
    (d_swift / "Sources" / "Main.swift").write_text("import SwiftUI\n", encoding="utf-8")
    cache: dict[str, tuple[float, str | None]] = {}
    assert lifecycle.needs_mac_reason(d_swift, cache=cache) == "macOS/iOS app"
    assert lifecycle.needs_mac_reason(d_swift, cache=cache) == "macOS/iOS app"

    assert lifecycle.repo_host_mode({"host": "auto"}) == "auto"
    assert lifecycle.repo_host_mode({"host": "bogus"}) == "server"
    res = lifecycle.resolve_repo_host("auto", d_swift)
    assert res == {"mode": "auto", "target": "mac", "needs_mac": True, "reason": "macOS/iOS app"}


# ---- gl_core.verify_store ----------------------------------------------------


def _fake_verify_grade(verdict: str = "pass", clean_verdict: str = "pass") -> Any:
    def evaluate_grade(**kw: Any) -> dict[str, Any]:
        unp = kw.get("unproven") or ()
        v = clean_verdict if not unp else verdict
        return {
            "verdict": v,
            "average": 4.5,
            "min_score": 4.0,
            "reason": f"computed {v}",
            "scores": kw.get("scores") or {},
            "gates": kw.get("gates") or [],
        }

    return SimpleNamespace(
        MAKE_TARGETS={"lint", "test-py"},
        evaluate_grade=evaluate_grade,
        blocking_defects=lambda defs: [d for d in defs if not str(d).startswith("minor:")],
        render_dossier_html=lambda p, iid, rec, out, max_rounds=3: str(out),
        scenario_outcomes=lambda pins, _sc, _at: ["missing"] if "need" in pins else [],
        producer_profile=lambda req, _tier: bool(req),
        tier_gates=lambda tier: ["test-py"] if tier == "python" else [],
        stricter_tier=lambda a, b: a or b or "",
        repo_make_targets=lambda _root: {"lint", "test-py"},
        classify_diff=lambda _files: {"tier": "python", "required_gates": ["test-py"]},
    )


def test_verify_store_lifecycle_and_cli(tmp_path: Path, capsys: Any) -> None:
    state = tmp_path / "state"
    state.mkdir()

    def load_vs() -> dict[str, Any]:
        f = state / "verify.json"
        return json.loads(f.read_text()) if f.exists() else {}

    assert verify_store.verify_phase("pass", False, 0) == "pass"
    assert verify_store.verify_phase("pass", True, 0) == "verify"
    assert verify_store.verify_phase("fail", False, 1) == "fix"
    assert verify_store.verify_phase("fail", True, 1) == "verify"
    assert verify_store.verify_phase("fail", False, 3) == "escalated"
    assert verify_store.verify_phase("uncertain", False, 1) == "escalated"
    assert verify_store.verify_phase("uncertain", True, 1) == "verify"
    assert verify_store.verify_phase("uncertain", False, 1, {"fs_triage": {"provable": ["a"]}}) == "fix"
    assert verify_store.verify_phase("other", False, 0) == "verify"

    assert verify_store.note_line("  bug  ") == "bug"
    assert verify_store.note_line({"severity": "minor", "description": "typo", "file": "a.py", "line": 3}) == "minor: typo (a.py) — line: 3"
    assert verify_store.note_line({"severity": "major", "extra": 1}) == 'major: {"extra": 1}'

    vg = _fake_verify_grade(verdict="uncertain", clean_verdict="pass")
    assert verify_store.waivable([], ["no macOS VM"], config={"verify": {"waivers": ["macOS VM"]}}, verify_grade_mod=vg) == ["no macOS VM"]
    assert verify_store.waivable(["major: x"], ["no macOS VM"], config={"verify": {"waivers": ["macOS VM"]}}, verify_grade_mod=vg) == []
    assert verify_store.waivable([], ["gap"], config={"verify": {"waivers": ["[invalid"]}}, verify_grade_mod=vg) == []

    # Build a waived pass receipt
    rec = verify_store.build_verify_rec(
        "auto", {}, "aaaa111", "", "", [], ["no macOS VM"], ["shot.png"],
        {"correctness": 5}, [{"name": "lint", "ok": True}], "python", "local",
        [{"name": "s1"}], {"ms": 10}, [{"a": 1}], "claude",
        config={"verify": {"waivers": ["macOS VM"]}}, verify_grade_mod=vg,
        waivable_fn=lambda d, u: verify_store.waivable(d, u, config={"verify": {"waivers": ["macOS VM"]}}, verify_grade_mod=vg),
        revision_verified=False,
    )
    assert rec["verdict"] == "pass"
    assert rec["waived"] == ["no macOS VM"]
    assert rec["screenshots"] == ["shot.png"]
    assert rec["revision_verified"] is False

    # Diag emission
    events: list[tuple[str, dict[str, Any]]] = []
    diag_mod = SimpleNamespace(h=lambda s: f"h_{s}", event=lambda k, **kw: events.append((k, kw)))
    verify_store.emit_verify_diag("acme/app", 1, rec, diag_mod=diag_mod)
    assert events and events[0][0] == "verify" and events[0][1]["score"] == 4.5

    # Write an uncertain receipt, triage it to pass, answer, status, drop
    (state / "last.json").write_text(json.dumps({"rows": [{"project": "acme/app", "mr": {"iid": 1}, "path": str(tmp_path)}]}))
    assert verify_store.workspace_path_for_mr("acme/app", 1, state=state) == str(tmp_path)
    assert verify_store.workspace_path_for_mr("acme/app", 1, "/explicit", state=state) == "/explicit"

    lifestage_mod = SimpleNamespace(scenarios_for=lambda _w: {"items": ["need"]})
    assert verify_store.verification_pins("acme/app", 1, str(tmp_path), state=state, lifestage_mod=lifestage_mod) == ["need", "need"]

    mt_mod = SimpleNamespace(config=lambda: {"verify": True}, enqueue=lambda *a, **kw: {"ok": True}, orchestrator_busy=lambda: True)
    assert verify_store.trigger_verify_microtick("acme/app", 1, spawn=False, state=state, microtick_mod=mt_mod, diag_mod=diag_mod, microtick_script=tmp_path / "mt.py") is True

    logged: list[Any] = []
    gl = SimpleNamespace(
        STATE=state,
        _ensure_state_dir=lambda: state.mkdir(parents=True, exist_ok=True),
        verifications=load_vs,
        _verification_pins=lambda *_a: [],
        _build_verify_rec=lambda *a, **kw: verify_store.build_verify_rec(*a, config={}, verify_grade_mod=vg, waivable_fn=lambda _d, _u: [], **kw),
        verify_html=lambda p, iid, r: verify_store.verify_html(p, iid, r, state=state, verify_grade_mod=vg),
        _emit_verify_diag=lambda p, iid, r: verify_store.emit_verify_diag(p, iid, r, diag_mod=diag_mod),
        _log_verdict=lambda *a: logged.append(a),
        _trigger_verify_microtick=lambda *a, **kw: True,
        _load_grade_files=lambda paths: verify_store.load_grade_files(paths, verify_grade_mod=vg),
        _verify_tier_and_gates=lambda a, gf: verify_store.verify_tier_and_gates(a, gf, diff_plan_fn=lambda *_a: {}, verify_grade_mod=vg),
    )
    gl.verify_record = lambda *a, **kw: verify_store.verify_record(*a, gl=gl, **kw)

    stored = verify_store.verify_record("acme/app", 1, "auto", gl=gl, sha="abcdef1", unproven=["no rig"])
    assert stored is not None and stored["verdict"] == "uncertain"
    assert verify_store.fs_acceptable(stored) is True
    assert logged == [("acme/app", 1, stored)]

    triaged = verify_store.verify_triage("acme/app", 1, "abcdef1", [], rig_only=["no rig"], state=state, verifications_fn=load_vs)
    assert triaged is not None and triaged["verdict"] == "pass"

    st = verify_store.verify_status("acme/app", 1, "abcdef1", workspace={"path": "x"}, verifications_fn=load_vs, lifestage_mod=lifestage_mod, verify_grade_mod=vg)
    assert st is not None and st["phase"] == "verify" and st["pins_changed"] is True

    # Fail + answer
    verify_store.verify_record("acme/app", 2, "fail", gl=gl, sha="1234567", defects=["broken"])
    assert verify_store.verify_answer("acme/app", 2, "1234567", "fix", "me", state=state, verifications_fn=load_vs) is True
    assert verify_store.verify_answer("acme/app", 2, "1234567", "accept", "me", state=state, verifications_fn=load_vs) is True
    verify_store.verify_drop("acme/app#2", state=state, verifications_fn=load_vs)
    assert "acme/app#2" not in load_vs()

    # Grade file loading + CLI
    gf1 = tmp_path / "g1.json"
    gf2 = tmp_path / "g2.json"
    gf1.write_text(json.dumps({"tier": "python", "sha": "abcdef1", "gates": [{"name": "lint", "ok": True}], "scores": {"a": 5}}))
    gf2.write_text(json.dumps({"tier": "python", "sha": "abcdef1", "defects": ["minor: x"], "revision_verified": False}))
    merged = verify_store.load_grade_files([str(gf1), str(gf2)], verify_grade_mod=vg)
    assert merged["revision_verified"] is False and len(merged["shas"]) == 2

    verify_store.verify_cli(["acme/app", "3", "auto", "--sha", "abcdef1", "--grade-file", str(gf1)], gl=gl)
    assert '"verdict": "pass"' in capsys.readouterr().out


# ---- gl_core.evaluator -------------------------------------------------------


def _fake_eval_gl(**overrides: Any) -> Any:
    decide_mod = SimpleNamespace(configured=lambda: "local", batch=lambda _t, _q: {})
    trust_mod = SimpleNamespace(LIFECYCLE=".greenlight/lifecycle.md", trusted=lambda _m: (None, False))
    fullsend_mod = SimpleNamespace(peer_hold=lambda _row: "")
    base = SimpleNamespace(
        HERE=SCRIPTS,
        _me=lambda: "alice",
        mr_state=lambda _f, _p, _n: {"state": "opened"},
        _ref_resolved=lambda _f, _p, _s, _n: False,
        _mod=lambda name: {"decide": decide_mod, "fullsend": fullsend_mod}.get(name, trust_mod),
        when=evaluator.when,
        lifecycle=lambda _p: ("default.md", ["mr_open", "ci_green", "no_conflicts", "verified", "review_bot", "milestone", "ready", "threads", "approved", "merge"]),
        lifecycle_doc=lambda _p: {"stages": [{"key": "merge", "done": "", "req": ""}]},
        lifecycle_opts=lambda _p: {},
        signoffs=dict,
        verify_status=lambda _p, _i, _s, _w=None: {"phase": "pass", "verdict": "pass"},
        _carry_verify=lambda _p, _m, _w: None,
        unresolved=evaluator.unresolved,
        awaiting_me=lambda d: evaluator.awaiting_me(d, me="alice"),
        forge_repo=lambda p: p,
        repo_bot=lambda _p: "bot",
        repo_auto_ready=lambda _o: True,
        repo_auto_merge=lambda _o: False,
        repo_merge_method=lambda _p, _o=None: "squash",
        repo_human_approval=lambda _o: False,
        approvals_needed=lambda _m: False,
        _repo_default_branch=lambda _p: "main",
        repo_main=lambda _p: None,
        ref=forge.ref,
        stack_step=lambda _w, _m: None,
        _full_send_is_member=lambda _w: False,
        _audit_merge_verdict=lambda _w, _m: {"ok": True, "target_oid": "deadbeef"},
        _audit_summary=lambda _v: "audit failed",
    )
    for k, v in overrides.items():
        setattr(base, k, v)
    base.intents = overrides.get("intents", lambda ws, mr=None: evaluator.intents(ws, mr, gl=base))
    base._full_send_may_merge = overrides.get("_full_send_may_merge", lambda ws, mr, proj, checks: evaluator.full_send_may_merge(ws, mr, proj, checks, gl=base))
    base.check = overrides.get("check", lambda step, mr, ws, ms: evaluator.check(step, mr, ws, ms, gl=base))
    return base


def test_evaluator_date_parsing_and_goal_clauses() -> None:
    ref = dt.date(2026, 6, 10)  # Wednesday
    assert evaluator.when("revisit 2026-07-01", ref) == "2026-07-01"
    assert evaluator.when("tomorrow", ref) == "2026-06-11"
    assert evaluator.when("in two weeks", ref) == "2026-06-24"
    assert evaluator.when("in 1 month", ref) == "2026-07-10"
    assert evaluator.when("next week", ref) == "2026-06-15"
    assert evaluator.when("until friday", ref) == "2026-06-12"
    assert evaluator.when("after 2026-06-15", ref) == "2026-06-16"
    assert evaluator.when("next monday after June 15", ref) == "2026-06-22"
    assert evaluator.when("15th jul 2026", ref) == "2026-07-15"
    assert evaluator.when("no date here", ref) is None

    assert evaluator.paused_on_mr("pause until !12 merges") == 12
    assert evaluator.without_pause("Pause until !12 merges and ship it", 12) == "ship it"
    assert evaluator.without_pause("Pause until !12 merges and QA signs off", 12) == "Pause until QA signs off"
    assert evaluator.work_resumes_on("pause until 2099-01-05") == "2099-01-05"
    assert evaluator.work_resumes_on("revisit 2099-01-05") == "2099-01-05"
    assert evaluator.work_resumes_on("hold merge until 2099-01-05") is None
    assert evaluator.work_resumes_on("pause until QA approves; revisit 2099-01-05") is None
    assert evaluator.work_resumes_on("revisit 2099-01-05 for a status check") is None


def test_a_merge_uses_a_method_the_repository_allows() -> None:
    squash_only = {"viewerDefaultMergeMethod": "SQUASH", "mergeCommitAllowed": False, "squashMergeAllowed": True, "rebaseMergeAllowed": False}
    every = dict.fromkeys(("mergeCommitAllowed", "squashMergeAllowed", "rebaseMergeAllowed"), True)
    assert forge.gh_merge_methods(squash_only) == ["squash"]
    assert forge.gh_merge_methods({**every, "viewerDefaultMergeMethod": "REBASE"}) == ["rebase", "merge", "squash"]
    assert forge.gh_merge_methods({}) == []
    ws = {"project": "acme/app", "forge": "github", "goal": "Ship it"}
    base = {"iid": 1, "title": "Fix", "state": "opened", "detailed_merge_status": "mergeable", "target_branch": "main", "_default_branch": "main"}

    def flag(allowed: list[str] | None, opts: dict[str, str], default: str = "merge") -> str:
        gl = _fake_eval_gl(lifecycle_opts=lambda _p: opts, repo_merge_method=lambda _p, o=None: lifecycle.repo_merge_method(o or {}, default_method=default))
        owner, _, cmd = evaluator.check_merge({**base, **({} if allowed is None else {"_merge_methods": allowed})}, ws, gl=gl)
        assert owner == "me"
        return str(cmd[-1])

    assert flag(["squash"], {}) == "--squash"  # the configured "merge" would be refused
    assert flag(["rebase", "merge"], {}) == "--merge"  # allowed: the configured method stays
    assert flag([], {}) == flag(None, {}) == "--merge"  # GitHub didn't say, or data from before this field
    assert flag(["squash"], {"merge_method": "rebase"}) == "--squash"  # also when it's set for this repository
    assert flag(["squash", "rebase"], {"merge_method": "rebase"}) == "--rebase"
    assert flag(["squash"], {"merge_method": "bogus"}) == "--squash"
    assert flag(["merge", "squash"], {}, " SQUASH") == "--squash"  # config.json's own value isn't checked when it loads
    assert flag(["merge", "squash"], {}, "sqaush") == "--sqaush"  # a typo fails instead of merging some other way
    assert flag(["squash"], {}, "HELP") == "--HELP"  # refused by gh; "--help" would exit 0 without merging


def test_evaluator_intents_and_threads() -> None:
    mr = {"title": "Fix hold bug", "state": "opened", "_discussions": [
        {"notes": [
            {"resolvable": True, "resolved": False, "author": {"username": "bob", "login": "bob"}, "body": "fix this\nline2",
             "position": {"new_path": "a.py", "new_line": 10}},
        ]}
    ]}
    ds = evaluator.unresolved(mr)
    assert len(ds) == 1
    assert evaluator.awaiting_me(ds[0], me="alice") is True
    assert evaluator.thread_line(ds[0]) == 'bob, a.py:10: "fix this"'
    assert evaluator.publish_stop({"goal": "Merge !1: Fix hold bug (hold)"}, mr) is True
    for n, words in ((1, "1 thread answered"), (2, "2 threads answered")):
        gl = SimpleNamespace(unresolved=lambda _m, n=n: ds * n, awaiting_me=lambda _d: False)
        assert evaluator.check_threads(mr, gl=gl) == ("reviewers", f"{words}, waiting on reviewer re-review", None)

    # Model-assisted intents with confirmation and resolved pause/builds_on
    decide_mod = SimpleNamespace(
        configured=lambda: "claude",
        batch=lambda _t, q: {k: {"provider": "claude", "prob": 0.95} for k in q},
    )
    gl = _fake_eval_gl(
        _mod=lambda n: decide_mod if n == "decide" else SimpleNamespace(LIFECYCLE="", trusted=lambda _m: (None, False)),
        mr_state=lambda _f, _p, _n: {"state": "merged"},
        _ref_resolved=lambda _f, _p, _s, _n: True,
    )
    ws: dict[str, Any] = {"project": "acme/app", "forge": "gitlab", "goal": "Pause until !9 merges. Builds on #2: wait for #2 to merge. Revisit 2099-05-01"}
    got = evaluator.intents(ws, {"state": "opened", "title": ""}, gl=gl)
    assert got["revisit_date"] == "2099-05-01"
    assert got["is_parked"] is False


def test_evaluator_checks_and_evaluate() -> None:
    ws = {"project": "acme/app", "forge": "gitlab", "branch": "feat", "goal": "Ship feature", "path": "/tmp/ws"}
    mr: dict[str, Any] = {
        "iid": 7, "state": "opened", "draft": False, "has_conflicts": False, "sha": "abc1234",
        "author": {"username": "alice"}, "assignees": [{"username": "bot"}], "reviewers": [{"username": "bot"}],
        "milestone": {"title": "Release-1.0.0"}, "head_pipeline": {"status": "success", "web_url": "https://ci/1"},
        "detailed_merge_status": "mergeable", "target_branch": "main", "_default_branch": "main",
        "_discussions": [], "_approved_by": ["bob"], "labels": [],
    }
    gl = _fake_eval_gl()
    res = evaluator.evaluate(ws, mr, {"title": "Release-1.0.0"}, gl=gl)
    assert res["step"] == "merge" and res["owner"] == "me"

    # Pipeline, conflicts, metadata, threads, blocked_merge, audited_merge
    assert evaluator.check_pipeline({"head_pipeline": {"status": "running", "web_url": "u"}})[0] == "ci"  # type: ignore[index]
    assert evaluator.check_pipeline({"head_pipeline": {"status": "failed", "web_url": "u"}})[0] == "agent"  # type: ignore[index]
    assert evaluator.blocked_merge({"detailed_merge_status": "need_rebase"}, {"auto_rebase": ""})[0] == "agent"
    assert evaluator.blocked_merge({"detailed_merge_status": "need_rebase"}, {})[0] == "me"
    assert evaluator.blocked_merge({"detailed_merge_status": "ci_must_pass"}, {})[0] == "ci"
    assert evaluator.blocked_merge({"detailed_merge_status": "merge_request_blocked", "_blocked_by": [4]}, {})[0] == "dependency"
    old_cache = {"detailed_merge_status": "merge_request_blocked", "_blocked_by": [1, 3], "_blocked_by_refs": [["acme/widgets", 3]]}
    assert evaluator.blocked_merge(old_cache, {}, "acme/widgets")[1] == "waiting on !1, !3 to merge first"  # none is left out
    assert evaluator.blocked_merge({"detailed_merge_status": "blocked_status"}, {})[0] == "me"
    assert evaluator.audited_merge(ws, mr, ["glab", "mr", "merge"], gl=gl)[0] == "greenlight"
    assert evaluator.audited_merge(ws, mr, ["glab", "mr", "merge"], gl=_fake_eval_gl(_audit_merge_verdict=lambda *_: {"pending": True}))[0] == "ci"
    assert evaluator.audited_merge(ws, mr, ["glab", "mr", "merge"], gl=_fake_eval_gl(_audit_merge_verdict=lambda *_: {"closed": True}))[0] == "done"
    assert evaluator.audited_merge(ws, mr, ["glab", "mr", "merge"], gl=_fake_eval_gl(_audit_merge_verdict=lambda *_: {"ok": False}))[0] == "me"
    # a PR another host drives waits before its merge audit: the stand-in has no audit to call
    held = _fake_eval_gl(_mod=lambda _name: SimpleNamespace(peer_hold=lambda row: "far already drives this PR" if row["mr"] is mr else ""),
                         _audit_merge_verdict=None)
    assert evaluator.audited_merge(ws, mr, ["glab", "mr", "merge"], gl=held) == ("dependency", "waiting on another host: far already drives this PR", None)

    # Custom stages (label, check, signoff)
    gl_custom = _fake_eval_gl(lifecycle_doc=lambda _p: {"stages": [
        {"key": "qa", "req": "QA", "done": "label=qa", "phase": "verify"},
        {"key": "ci_c", "req": "CI", "done": "check=unit"},
        {"key": "sign", "req": "Sign", "done": "signoff"},
    ]})
    assert evaluator.check_custom("qa", mr, ws, gl=gl_custom)[0] == "agent"  # type: ignore[index]
    assert evaluator.check_custom("ci_c", {**mr, "_checks": [{"name": "unit", "status": "running"}]}, ws, gl=gl_custom)[0] == "ci"  # type: ignore[index]
    assert evaluator.check_custom("sign", mr, ws, gl=gl_custom)[0] == "me"  # type: ignore[index]

    # Verify check branches
    for status, expected_owner in [
        (None, "agent"),
        ({"phase": "pass", "verdict": "pass"}, None),
        ({"phase": "verify", "verdict": "pass", "pins_changed": True}, "agent"),
        ({"phase": "escalated", "verdict": "uncertain", "summary": "hmm"}, "me"),
        ({"phase": "escalated", "verdict": "fail", "round": 3, "summary": "bad"}, "me"),
        ({"phase": "fix", "verdict": "uncertain", "unproven": ["x"]}, "agent"),
        ({"phase": "fix", "verdict": "fail", "round": 1, "summary": "bad"}, "agent"),
        ({"phase": "verify", "verdict": "fail", "round": 1}, "agent"),
    ]:
        gl_v = _fake_eval_gl(verify_status=lambda *_a, _s=status: _s)
        got = evaluator.check_verify("acme/app", mr, ws, gl=gl_v)
        assert (got[0] if got else None) == expected_owner

    # Goal step, parked step, review step
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "Plan: design"}, None, None, gl=gl)["step"] == "plan"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": ""}, None, None, gl=gl)["step"] == "goal"
    assert evaluator.evaluate({"project": "acme/app", "branch": "auto-1", "goal": ""}, None, None, gl=gl)["step"] == "automation"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "(automation) run"}, None, None, gl=gl)["owner"] == "working"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "x", "branch_gone": True}, None, None, gl=gl)["step"] == "done"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "Goal met: already done"}, None, None, gl=gl)["step"] == "done"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "Build feature"}, None, None, gl=gl)["step"] == "freeform"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "(parked) later"}, None, None, gl=gl)["step"] == "parked"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "revisit 2099-01-01"}, None, None, gl=gl)["step"] == "parked"
    assert evaluator.evaluate({"project": "acme/app", "branch": "f", "goal": "pause until !5 merges"}, None, None, gl=gl)["step"] == "parked"

    other_mr = {**mr, "author": {"username": "bob"}, "_approved_by": []}
    assert evaluator.evaluate(ws, other_mr, None, gl=gl)["step"] == "review"
    assert evaluator.evaluate(ws, {**other_mr, "_approved_by": ["alice"]}, None, gl=gl)["step"] == "done"
    assert evaluator.evaluate(ws, {**other_mr, "_can_approve": False}, None, gl=gl)["owner"] == "reviewers"
    disc_mine = [{"notes": [{"resolvable": True, "resolved": False, "author": {"username": "alice"}}, {"author": {"username": "bob"}}]}]
    assert evaluator.evaluate(ws, {**other_mr, "_discussions": disc_mine}, None, gl=gl)["owner"] == "me"
    disc_wait = [{"notes": [{"resolvable": True, "resolved": False, "author": {"username": "alice"}}]}]
    assert evaluator.evaluate(ws, {**other_mr, "_discussions": disc_wait}, None, gl=gl)["owner"] == "author"
    assert evaluator.evaluate(ws, {**mr, "state": "merged"}, None, gl=gl)["step"] == "done"

    # Metadata checks (review_bot, milestone, ready), threads, merge_approval, check_merge, full_send_may_merge
    assert evaluator.check_metadata("review_bot", {**mr, "assignees": [], "reviewers": []}, ws, None, gl=gl)[0] == "greenlight"  # type: ignore[index]
    assert evaluator.check_metadata("milestone", {**mr, "milestone": None}, ws, None, gl=gl)[0] == "me"  # type: ignore[index]
    assert evaluator.check_metadata("milestone", {**mr, "milestone": None}, ws, {"title": "Release-1.0.0"}, gl=gl)[0] == "greenlight"  # type: ignore[index]
    assert evaluator.check_metadata("ready", {**mr, "draft": True}, ws, None, gl=gl)[0] == "greenlight"  # type: ignore[index]
    ws_fresh = {k: v for k, v in ws.items() if k != "_intents"}
    assert evaluator.check_metadata("ready", {**mr, "draft": True}, {**ws_fresh, "goal": "keep draft"}, None, gl=gl)[0] == "me"  # type: ignore[index]
    assert evaluator.check_metadata("ready", {**mr, "draft": True}, ws_fresh, None, gl=_fake_eval_gl(repo_auto_ready=lambda _o: False))[0] == "me"  # type: ignore[index]
    assert evaluator.check_threads({**mr, "_discussions": disc_mine}, gl=gl)[0] == "agent"  # type: ignore[index]
    assert evaluator.check_threads({**mr, "_discussions": disc_wait}, gl=gl)[0] == "reviewers"  # type: ignore[index]

    assert evaluator.check_merge({**mr, "target_branch": "side", "_base_mr": 4}, ws_fresh, gl=gl)[0] == "dependency"
    assert evaluator.check_merge({**mr, "target_branch": "side"}, ws_fresh, gl=gl)[0] == "me"
    assert evaluator.check_merge(mr, {**ws_fresh, "goal": "hold"}, gl=gl)[0] == "me"
    gl_ha = _fake_eval_gl(repo_human_approval=lambda _o: True, repo_auto_merge=lambda _o: True, lifecycle_doc=lambda _p: {"stages": [{"key": "verified"}, {"key": "merge"}]})
    assert evaluator.merge_approval(ws, {**mr, "_approved_by": []}, {"automerge": ""}, ["glab"], gl=gl_ha)[0] == "greenlight"
    assert evaluator.merge_approval(ws, {**mr, "_approved_by": []}, {"solo": ""}, ["glab"], gl=gl_ha)[0] == "me"
    assert evaluator.merge_approval(ws, {**mr, "_approved_by": []}, {"human_approval": "true"}, ["glab"], gl=gl_ha)[0] == "reviewers"
    assert evaluator.full_send_may_merge(ws, mr, "acme/app", ["verified"], gl=_fake_eval_gl(_full_send_is_member=lambda _w: True)) is True
    assert evaluator.full_send_may_merge(ws, mr, "acme/app", [], gl=gl) is False
    assert evaluator.check("no_conflicts", {**mr, "_forge": "github", "has_conflicts": None}, ws, None, gl=gl)[0] == "ci"  # type: ignore[index]
    assert evaluator.check("approved", {**mr, "detailed_merge_status": "not_approved"}, ws, None, gl=gl)[0] == "reviewers"  # type: ignore[index]


# ---- gl_core.report ----------------------------------------------------------


def test_report_html_and_history(tmp_path: Path) -> None:
    res = {
        "ts": 1700000000,
        "skipped": 2,
        "gone": ["old-ws"],
        "rows": [
            {
                "name": "ws-1", "project": "acme/app", "branch": "feat", "goal": "Fix <bug>",
                "changed": "became mergeable", "overlaps": ["ws-2"],
                "mr": {
                    "iid": 42, "ref": "!42", "web_url": "https://gitlab.com/acme/app/-/merge_requests/42", "role": "author",
                    "verify": {"verdict": "pass", "stale": True, "grade": {"average": 4.25}, "evidence": "/tmp/ev.html"},
                },
                "next": {"owner": "me", "step": "merge", "action": "merge it?"},
                "agent": {"state": "idle", "idle_h": 1.5},
            },
            {
                "name": "ws-hidden", "project": "acme/app", "branch": "p", "goal": "",
                "mr": None, "next": {"owner": "parked", "step": "parked", "action": "parked", "hidden": True},
                "agent": {"state": "none", "idle_h": None},
            },
        ],
    }
    html_out = report.render_report(res, overlap_short_fn=lambda o: ", ".join(o) if o else "")
    assert "Content-Security-Policy" in html_out
    assert "ws-1" in html_out and "ws-hidden" not in html_out
    assert "Fix &lt;bug&gt;" in html_out
    assert "verify: stale (4.25/5)" in html_out
    assert "file:///tmp/ev.html" in html_out
    assert "overlap: ws-2" in html_out
    assert "old-ws" in html_out
    assert "1 workspace tracked" in html_out
    two = {**res, "rows": [res["rows"][0], {**res["rows"][0], "name": "ws-2"}]}
    assert "2 workspaces tracked" in report.render_report(two, overlap_short_fn=lambda o: "")

    hf = report.append_note(tmp_path, "acme/ws-1", "deployed")
    assert hf == tmp_path / "history" / "acme__ws-1.md"
    assert "deployed" in hf.read_text(encoding="utf-8")


# ---- gl_core.forge -----------------------------------------------------------


def test_forge_helpers_mr_cache_and_gh_pr(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()

    assert forge.pid("acme/sub/app") == "acme%2Fsub%2Fapp"
    assert forge.ref("github", 5) == "#5"
    assert forge.ref("gitlab", 5) == "!5"
    assert forge.linked_number({"number": 9}) == 9
    assert forge.linked_number(9) == 9
    assert forge.forge_for_host("github.com", config={}, aliases={}) == "github"
    assert forge.forge_for_host("gitlab.com", config={}, aliases={}) == "gitlab"
    assert forge.forge_for_host("git.corp.local", config={"forges": {"git.corp.local": "gitlab"}}, aliases={}) == "gitlab"
    assert forge.forge_for_host("unknown.example", config={}, aliases={}) is None

    assert forge.gh_check_status({"__typename": "StatusContext", "state": "SUCCESS"}) == "success"
    assert forge.gh_check_status({"__typename": "CheckRun", "status": "IN_PROGRESS"}) == "running"
    assert forge.gh_check_status({"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SKIPPED"}) == "skipped"
    assert forge.gh_conflicts({"mergeStateStatus": "DIRTY", "mergeable": "UNKNOWN"}) is True
    assert forge.gh_conflicts({"mergeable": "MERGEABLE"}) is False
    assert forge.approvals_needed({"_approvals_required": 1}) is True
    assert forge.approvals_needed({}) is False

    # MrCache hit, miss, prune, merge
    fp = forge.mr_fingerprint({"updated_at": "2026-01-01", "sha": "abc", "detailed_merge_status": "mergeable"})
    assert fp is not None
    mr_open = {"state": "opened", "head_pipeline": {"status": "success"}, "detailed_merge_status": "mergeable"}
    assert forge.mr_reusable(mr_open, "gitlab") is True
    assert forge.mr_reusable({"state": "opened", "head_pipeline": {"status": "failed"}}, "github") is False

    cache = forge.MrCache(state=state, config={}, full_scan=True, ttl=600, every=6)
    cache.put("gitlab", "acme/app", 1, fp, mr_open)
    assert cache.get("gitlab", "acme/app", 1, fp) == mr_open
    cache.save(prune=True)
    cache2 = forge.MrCache(state=state, config={}, full_scan=False, ttl=600, every=6)
    assert cache2.get("gitlab", "acme/app", 1, fp) == mr_open
    cache2.save(prune=False)

    # Mocked forge gl provider for gh_pr, mr_details, release_milestone, mr_state, branch_exists
    graphql_resp = {
        "data": {
            "viewer": {"login": "alice"},
            "repository": {
                "defaultBranchRef": {"name": "main"}, "viewerDefaultMergeMethod": "SQUASH", "squashMergeAllowed": True,
                "pullRequest": {
                    "number": 11, "url": "https://github.com/acme/app/pull/11", "title": "PR 11", "body": "desc",
                    "state": "OPEN", "isDraft": False, "createdAt": "2026-01-01", "updatedAt": "2026-01-02", "mergedAt": None,
                    "author": {"login": "alice", "avatarUrl": None},
                    "headRefName": "feat", "headRefOid": "sha11", "isCrossRepository": False,
                    "baseRefName": "main", "baseRef": {"target": {"oid": "base1"}, "branchProtectionRule": {"requiredApprovingReviewCount": 1}},
                    "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                    "labels": {"nodes": [{"name": "ok"}]}, "milestone": {"title": "Release-1.0.0"},
                    "assignees": {"nodes": [{"login": "alice", "avatarUrl": None}]},
                    "reviewRequests": {"nodes": [{"requestedReviewer": {"login": "bob"}}]},
                    "latestOpinionatedReviews": {"nodes": [{"state": "APPROVED", "author": {"login": "bob"}}]},
                    "myReviews": {"nodes": []},
                    "reviewThreads": {"nodes": []},
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
                },
            },
        }
    }
    gl_fake = SimpleNamespace(
        STATE=state,
        CONFIG={"forges": {"git.corp.local": "gitlab"}},
        PROJECT_HOST={},
        ade_common=SimpleNamespace(_primary_remote_url=lambda _p: "https://git.corp.local/acme/app.git", parse_remote_url=lambda _u: ("git.corp.local", "acme/app"), SSH_HOST_ALIASES={}),
        repo_main=lambda _p: "/tmp/main",
        _ensure_state_dir=lambda: state.mkdir(parents=True, exist_ok=True),
        _me=lambda: "alice",
        pid=forge.pid,
        lifecycle_opts=lambda _p: {},
        lifecycle_doc=lambda _p: {"stages": [{"key": "ci", "done": "check=unit"}]},
        gh_branch_rules=lambda _p, _b: [{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}],
        run=lambda cmd, **_kw: json.dumps(graphql_resp if "graphql" in cmd else []),
    )
    gl_fake.forge_for_host = lambda h: forge.forge_for_host(h, config=gl_fake.CONFIG, aliases={})
    gl_fake.forge_host = lambda p: forge.forge_host(p, gl=gl_fake)
    gl_fake.forge_repo = lambda p: forge.forge_repo(p, gl=gl_fake)
    gl_fake.gh = lambda *a: forge.gh_api(*a, gl=gl_fake)
    gl_fake.gh_branch_policy = lambda p, b: forge.gh_branch_policy(p, b, gl=gl_fake)
    gl_fake.gh_required_approvals = lambda p, b: forge.gh_required_approvals(p, b, gl=gl_fake)
    gl_fake.gh_pr = lambda p, n: forge.gh_pr(p, n, gl=gl_fake)

    assert forge.forge_project("github:acme/app", gl=gl_fake) == ("github", "acme/app")
    assert forge.forge_project("git:git.corp.local/acme/app", gl=gl_fake) == ("gitlab", "acme/app")
    assert forge.forge_repo("acme/app", gl=gl_fake) == "git.corp.local/acme/app"
    assert forge.gh_required_approvals("acme/app", "main", gl=gl_fake) == 2
    assert forge.gh_required_approvals("acme/app", "main", gl=gl_fake) == 2  # cache hit
    pr = forge.gh_pr("acme/app", 11, gl=gl_fake)
    assert pr["detailed_merge_status"] == "mergeable" and pr["_approvals_required"] == 2
    assert pr["_merge_methods"] == ["squash"]

    # GitLab mr_details + release_milestone + branch_exists
    gl_fake.gl = lambda path, host="": (
        {"state": "opened", "head_pipeline": {"status": "failed", "id": 9}, "detailed_merge_status": "merge_request_blocked"}
        if path.endswith("/merge_requests/3")
        else {"approved_by": [{"user": {"username": "bob"}}], "approvals_required": 1, "approvals_left": 0}
        if path.endswith("/approvals")
        else [{"blocking_merge_request": {"iid": 2, "state": "opened"}}]
        if path.endswith("/blocks")
        else {}
    )
    gl_fake.gl_all = lambda path, host="": (
        [{"title": "Release-1.2.0", "due_date": "2026-06-01"}, {"title": "Release-1.3.0", "due_date": "2026-07-01"}]
        if "milestones" in path
        else [{"name": "unit", "stage": "test", "status": "failed", "web_url": "u", "allow_failure": False}]
        if "jobs" in path
        else []
    )
    assert forge.release_milestone("acme/app", "gitlab", gl=gl_fake)["title"] == "Release-1.3.0"  # type: ignore[index]
    det = forge.mr_details("acme/app", 3, "gitlab", gl=gl_fake)
    assert det["_blocked_by"] == [2] and det["_failed_jobs"][0]["name"] == "unit"
    assert forge.branch_exists("gitlab", "acme/app", "feat", gl=gl_fake) is True
    assert forge.mr_state("gitlab", "acme/app", 3, gl=gl_fake)["state"] == "opened"  # type: ignore[index]

    # Exercise remaining forge helpers: gl_api, gl_all, gh_open_prs, cached_mr_details, gh_branch_rules, _gh_detailed_status
    gl_fake.PROJECT_HOST.clear()
    assert forge.forge_host("acme/app", gl=gl_fake) == "git.corp.local"
    assert forge.host_for_gl_path("projects/acme%2Fapp/merge_requests/1", gl=gl_fake) == "git.corp.local"
    assert forge.gl_api("projects/acme%2Fapp/merge_requests/1", gl=gl_fake) == []
    gl_fake.gl = lambda _url, host="": [{"id": 1}]
    assert forge.gl_all("projects/1/mrs", gl=gl_fake) == [{"id": 1}]
    assert forge.gh_open_prs("acme/app", gl=gl_fake) == []
    assert forge.gh_branch_rules("acme/app", "main", gl=gl_fake) == []
    assert forge.cached_mr_details("acme/app", 1, "gitlab", {"updated_at": "2026-01-01", "sha": "x"}, cache, mr_details_fn=lambda *_: mr_open) == mr_open
    for pr_in, expected_st in [
        ({"state": "MERGED", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": False}, None),
        ({"state": "OPEN", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": True}, "draft_status"),
        ({"state": "OPEN", "mergeStateStatus": "BEHIND", "reviewDecision": None, "isDraft": False}, "need_rebase"),
        ({"state": "OPEN", "mergeStateStatus": "BLOCKED", "reviewDecision": "CHANGES_REQUESTED", "isDraft": False}, "requested_changes"),
        ({"state": "OPEN", "mergeStateStatus": "BLOCKED", "reviewDecision": "REVIEW_REQUIRED", "isDraft": False}, "not_approved"),
        ({"state": "OPEN", "mergeStateStatus": "BLOCKED", "reviewDecision": None, "isDraft": False}, "blocked_status"),
        ({"state": "OPEN", "mergeStateStatus": "UNKNOWN", "reviewDecision": None, "isDraft": False}, "checking"),
        ({"state": "OPEN", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": False, "isInMergeQueue": True}, "in_merge_queue"),
    ]:
        assert forge._gh_detailed_status(pr_in, False, "success")[0] == expected_st
    assert forge._gh_detailed_status({"state": "OPEN", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": False}, None, "success")[0] == "checking"
    assert forge._gh_detailed_status({"state": "OPEN", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": False}, True, "success")[0] == "conflict"
    assert forge._gh_detailed_status({"state": "OPEN", "mergeStateStatus": "CLEAN", "reviewDecision": None, "isDraft": False}, False, "running")[0] == "ci_still_running"
    assert forge._gh_detailed_status({"state": "OPEN", "mergeStateStatus": "BLOCKED", "reviewDecision": None, "isDraft": False}, False, "failed")[0] == "ci_must_pass"
    assert time.time() > 0


def test_audited_merge_honors_fresh_peer_hold_from_verdict():
    """When cached peer_hold was clear but merge_verdict's fresh refresh found a peer driver, wait instead of asking me."""
    gl = _fake_eval_gl(
        _audit_merge_verdict=lambda ws, mr: {"ok": False, "failed": [{"contract": "NoScopeCreep"}], "peer_hold": "buildbox already drives this PR"},
    )
    ws = {"path": "/w/a", "project": "o/r", "forge": "github"}
    mr = {"iid": 7, "sha": "a" * 40, "target_branch": "main"}
    owner, action, cmd = evaluator.audited_merge(ws, mr, ["gh", "pr", "merge", "7"], full_send=True, gl=gl)
    assert (owner, action, cmd) == ("dependency", "waiting on another host: buildbox already drives this PR", None)


def test_merged_rows_outlive_their_workspace(tmp_path):
    vs = {"acme/app#1": {"verdict": "pass", "quality": {"speed": {"state": "part", "note": "one list"}}, "unproven": ["no rig"]}}
    row = lambda iid, day, **mr: {"name": f"w{iid}", "path": f"/w/{iid}", "project": "acme/app", "goal": "Ship it", "secret": "x",
                                  "mr": {"iid": iid, "state": "opened", "merged_at": f"2026-12-{day}T00:00:00Z", "web_url": f"https://x/{iid}", **mr}}
    save = lambda r, ms=None: verify_store.merged_save(r, ms, state=tmp_path, verifications_fn=lambda: vs)
    assert verify_store.merged_rows(state=tmp_path) == []
    assert save(row(1, 10)) and save(row(2, 12)) and save(row(1, 10), 1_796_947_200_000)  # saved twice: one row, dated by cleanup's look at the forge
    assert not save(row(4, 13, role="review")) and not save({})
    rows = verify_store.merged_rows(state=tmp_path)
    assert [r["mr"]["iid"] for r in rows] == [2, 1], "newest first"
    assert rows[1]["mr"]["merged_at"] == "2026-12-11T00:00:00Z" and rows[1]["mr"]["state"] == "merged" and "secret" not in rows[1]
    assert rows[1]["mr"]["verify"]["quality"]["speed"]["state"] == "part" and rows[1]["mr"]["verify"]["unproven"] == ["no rig"]
    assert "verify" not in rows[0]["mr"], "nothing recorded is not a pass"
    vs.clear()  # cleaned up with it: the same MR's second workspace has no receipt to bring
    assert save(row(1, 10), 1_796_947_200_000)
    kept = {r["mr"]["iid"]: r["mr"] for r in verify_store.merged_rows(state=tmp_path)}
    assert kept[1]["verify"]["phase"] == "pass" and kept[1]["verify"]["unproven"] == ["no rig"]
    vs["acme/app#5"] = {"verdict": "pass", "sha": "a" * 40}
    assert save(row(5, 14, sha="b" * 40)) and save(row(1, 10, sha="a" * 40))
    assert verify_store.merged_rows(state=tmp_path)[0]["mr"]["verify"]["phase"] == "verify", "a pass on an earlier commit isn't one on what merged"
    (tmp_path / "merged.json").write_text("{broken")
    assert verify_store.merged_rows(state=tmp_path) == []


def test_parse_quality():
    assert verify_store.parse_quality(["speed=part: timed  one list", "security=none:no rig"]) == {
        "speed": {"state": "part", "note": "timed one list"}, "security": {"state": "none", "note": "no rig"}}
    for bad in ("speed=part", "speed=good:x", "taste=full:x", "speed"):
        with pytest.raises(ValueError):
            verify_store.parse_quality([bad])


def test_self_hosted_whoami_cmds_and_auth_fixes(monkeypatch):
    assert forge.clean_host("https://Git.Example.COM/") == "git.example.com"
    assert forge.clean_host("git.example.com:8443") == "git.example.com:8443"
    assert forge.clean_host("[::1]") == "[::1]"
    assert forge.clean_host("https://[::1]:8443/") == "[::1]:8443"
    assert forge.clean_host("localhost") == "localhost"
    for bad in (
        "-evil", "git.example.com; id", "https:", "http:", "host:notaport", "host:0", "host:99999",
        "host:²", "[::1]:²", "[::1", "a[b]c", "u@" + "git.example.com", "git..example.com",
        "[fe80::1%zone; id]", "[::1%eth0]", "git.example.com:" + "9" * 5000, "[::1]:" + "9" * 5000,
    ):
        assert forge.clean_host(bad) == "", bad

    assert forge.whoami_cmds({}) == [(["glab", "api", "user"], "username"), (["gh", "api", "user"], "login")]
    assert forge.whoami_cmds({
        "forges": {
            "https://Git.Example.com/": "gitlab",
            "git.example.com": "gitlab",
            "ghe.example.com": "github",
            "gitlab.com": "gitlab",
            "github.com": "github",
            "-bad": "gitlab",
            "other.example": "bitbucket",
        }
    }) == [
        (["glab", "api", "--hostname", "git.example.com", "user"], "username"),
        (["gh", "api", "--hostname", "ghe.example.com", "user"], "login"),
        (["glab", "api", "user"], "username"),
        (["gh", "api", "user"], "login"),
    ]

    assert forge.auth_login_cmd("glab", "git.example.com") == "glab auth login --hostname git.example.com"
    assert forge.auth_login_cmd("gh", "ghe.example.com") == "gh auth login --hostname ghe.example.com"
    assert forge.auth_login_cmd("gh", "github.com") == "gh auth login"

    assert forge.auth_fix("glab", "git.example.com") == "run glab auth login --hostname git.example.com, then ↻"
    assert forge.auth_fix("glab", None) == "run glab auth login --hostname gitlab.com, then ↻"
    assert forge.auth_fix("glab", hosts=["git-b.example.com", "git-a.example.com"]) == (
        "run glab auth login --hostname <host> (git-a.example.com, git-b.example.com), then ↻"
    )
    assert forge.auth_fix("gh", "ghe.example.com") == "run gh auth login --hostname ghe.example.com, then ↻"
    assert forge.auth_fix("gh", "github.com") == "run gh auth login, then ↻"
    assert forge.auth_fix("gh", None) == "run gh auth login, then ↻"
    assert forge.auth_fix("gh", hosts=["ghe.example.com", "github.com"]) == (
        "run gh auth login --hostname <host> (ghe.example.com, github.com), then ↻"
    )
    assert forge.auth_fix("orca", "git.example.com") == ""

    assert forge.sso_fix("ghe.example.com") == (
        "open ghe.example.com/orgs/<your organization>/sso, run gh auth login --hostname ghe.example.com, then ↻"
    )
    assert forge.sso_fix("github.com") == "open github.com/orgs/<your organization>/sso, run gh auth login, then ↻"

    cfg = {"forges": {"git.example.com": "gitlab", "corp": "gitlab", "ghcorp": "github"}}
    assert forge.cmd_host(["glab", "api", "--hostname=git.example.com", "user"], "glab") == "git.example.com"
    assert forge.cmd_host(["glab", "auth", "status", "--hostname", "git.example.com"], "glab") == "git.example.com"
    assert forge.cmd_host(["gh", "pr", "list", "-R", "ghe.example.com/org/repo"], "gh") == "ghe.example.com"
    assert forge.cmd_host(["gh", "pr", "list", "-R", "https://ghe.example.com/org/repo"], "gh") == "ghe.example.com"
    assert forge.cmd_host(["gh", "pr", "list", "-R", "https://ghe.example.com/org/"], "gh") is None
    assert forge.cmd_host(["glab", "mr", "list", "-R", "https://git.example.com/group/repo"], "glab") == "git.example.com"
    assert forge.cmd_host(["glab", "mr", "list", "-R", "ftp://evil.example/group/repo"], "glab") is None
    assert forge.cmd_host(["glab", "mr", "list", "-R", "git.example.com/group/sub/repo"], "glab", config=cfg) == "git.example.com"
    assert forge.cmd_host(["glab", "mr", "list", "-R", "corp/group/repo"], "glab", config=cfg) == "corp"
    assert forge.cmd_host(["glab", "mr", "list", "-R", "ghcorp/group/repo"], "glab", config=cfg) is None
    assert forge.cmd_host(["glab", "mr", "list", "-R", "acme.dev/team/repo"], "glab", config=cfg) is None
    assert forge.cmd_host(["glab", "mr", "list", "-R", "group/sub/repo"], "glab", config=cfg) is None
    assert forge.cmd_host(["gh", "pr", "create", "-R", "org/repo", "--body", "--hostname=evil.example"], "gh") is None
    assert forge.cmd_host(["gh", "pr", "create", "--title", "-R", "evil.example/org/repo"], "gh") is None
    assert forge.cmd_host(["gh", "api", "user", "--", "--hostname", "evil.example"], "gh") is None
    assert forge.cmd_host(["gh", "api", "graphql", "-f", "--hostname=evil.example"], "gh") is None
    assert forge.cmd_host(["git", "status"], "git") is None
    monkeypatch.setenv("GH_HOST", "ghe.env.example")
    assert forge.cmd_host(["gh", "api", "user"], "gh", use_env=False) is None
    assert forge.cmd_host(["gh", "api", "user"], "gh", use_env=True) == "ghe.env.example"


def _gh_pr_fixture(
    tmp_path: Path,
    project: str,
    rules: list[Any],
    *,
    classic_linear: bool = False,
    default_method: str = "MERGE",
    repo_flags: dict[str, bool] | None = None,
) -> tuple[Any, list[int]]:
    calls = [0]

    def fake_branch_rules(_p: str, _b: str) -> list[Any]:
        calls[0] += 1
        return rules

    flags = {"mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": True} | (repo_flags or {})
    graphql_resp = {
        "data": {
            "viewer": {"login": "alice"},
            "repository": {
                "defaultBranchRef": {"name": "main"},
                "viewerDefaultMergeMethod": default_method,
                **flags,
                "pullRequest": {
                    "number": 42, "url": f"https://github.com/{project}/pull/42", "title": "PR 42", "body": "",
                    "state": "OPEN", "isDraft": False, "createdAt": "2026-01-01", "updatedAt": "2026-01-02", "mergedAt": None,
                    "author": {"login": "alice", "avatarUrl": None},
                    "headRefName": "feat", "headRefOid": "sha42", "isCrossRepository": False,
                    "baseRefName": "main",
                    "baseRef": {
                        "target": {"oid": "base42"},
                        "branchProtectionRule": {"requiredApprovingReviewCount": 0, "requiresLinearHistory": classic_linear},
                    },
                    "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                    "labels": {"nodes": []}, "milestone": None, "assignees": {"nodes": []},
                    "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []},
                    "myReviews": {"totalCount": 0, "nodes": []}, "reviewThreads": {"nodes": []},
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
                },
            },
        }
    }
    state = tmp_path / "state"
    gl_fake = SimpleNamespace(
        STATE=state, CONFIG={}, PROJECT_HOST={}, repo_main=lambda _p: None, forge_host=lambda _p: "",
        _ensure_state_dir=lambda: state.mkdir(parents=True, exist_ok=True), _me=lambda: "alice",
        gh_branch_rules=fake_branch_rules, run=lambda *_a, **_kw: json.dumps(graphql_resp),
    )
    gl_fake.gh_branch_policy = lambda p, b: forge.gh_branch_policy(p, b, gl=gl_fake)
    gl_fake.gh_required_approvals = lambda p, b: forge.gh_required_approvals(p, b, gl=gl_fake)
    return gl_fake, calls


def test_gh_rules_policy_and_merge_methods() -> None:
    every = dict.fromkeys(("mergeCommitAllowed", "squashMergeAllowed", "rebaseMergeAllowed"), True)
    assert lifecycle.gh_rules_policy([{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}]) == {
        "approvals": 0, "linear": False, "methods": ["squash"], "valid": True,
    }
    inter = lifecycle.gh_rules_policy([
        {"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "squash"]}},
        {"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash", "rebase"]}},
    ])
    assert inter == {"approvals": 0, "linear": False, "methods": ["squash"], "valid": True}
    assert lifecycle.gh_rules_policy([{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}]) == {
        "approvals": 2, "linear": False, "methods": None, "valid": True,
    }
    assert lifecycle.gh_rules_policy([{"type": "required_linear_history"}]) == {
        "approvals": 0, "linear": True, "methods": None, "valid": True,
    }
    assert lifecycle.gh_rules_policy([{"type": "pull_request", "parameters": {"allowed_merge_methods": ["fast_forward"]}}]) == {
        "approvals": 0, "linear": False, "methods": [], "valid": True,
    }
    for bad in (
        [{"type": "pull_request", "parameters": None}],
        [{"type": "pull_request"}],
        [{"type": "pull_request", "parameters": {"allowed_merge_methods": None}}],
        [{"type": "pull_request", "parameters": {"allowed_merge_methods": "squash"}}],
        [{"type": "pull_request", "parameters": {"required_approving_review_count": "2"}}],
        [{"type": "pull_request", "parameters": {"required_approving_review_count": -1}}],
        [{"type": "pull_request", "parameters": {"required_approving_review_count": True}}],
        [{"type": 123}],
        [{"type": "   "}],
    ):
        assert lifecycle.gh_rules_policy(bad)["valid"] is False

    assert forge.gh_merge_methods(every, allowed_methods=[" SQUASH "]) == ["squash"]
    assert forge.gh_merge_methods(every, allowed_methods=["rebase"]) == ["rebase"]
    assert forge.gh_merge_methods({**every, "viewerDefaultMergeMethod": "REBASE"}, linear_history=True) == ["rebase", "squash"]
    assert forge.gh_merge_methods(every, linear_history=True) == ["squash", "rebase"]
    assert forge.gh_merge_methods(
        {"mergeCommitAllowed": True, "squashMergeAllowed": False, "rebaseMergeAllowed": True},
        allowed_methods=["merge", "squash"],
    ) == ["merge"]
    # Linear history or explicit all-False repo flags still block even without allowed repo methods
    assert forge._gh_policy_methods({}, {"requiresLinearHistory": True}, None) == ([], True)
    assert forge._gh_policy_methods(
        {"mergeCommitAllowed": False, "squashMergeAllowed": False, "rebaseMergeAllowed": False}, {}, None,
    ) == ([], True)
    assert forge._gh_policy_methods({}, {}, None) == ([], False)
    assert "requiresLinearHistory" in forge.GH_LIVE_FIELDS


def test_gh_pr_merge_methods_and_blocked_policies(tmp_path: Path) -> None:
    import stacks

    eval_gl = _fake_eval_gl(
        lifecycle_opts=lambda _p: {},
        repo_merge_method=lambda _p, o=None: lifecycle.repo_merge_method(o or {}, default_method="merge"),
    )

    def eval_pr(
        project: str,
        rules: list[Any],
        *,
        classic_linear: bool = False,
        default_method: str = "MERGE",
        repo_flags: dict[str, bool] | None = None,
    ) -> tuple[dict[str, Any], tuple[str, str, Any], int]:
        gl_fake, calls = _gh_pr_fixture(
            tmp_path, project, rules, classic_linear=classic_linear, default_method=default_method, repo_flags=repo_flags,
        )
        pr = forge.gh_pr(project, 42, gl=gl_fake)
        verdict = evaluator.check_merge(pr, {"project": project, "forge": "github", "goal": "Ship it"}, gl=eval_gl)
        return pr, verdict, calls[0]

    pr_sq, (owner_sq, _, cmd_sq), calls_sq = eval_pr(
        "acme/squash-rule", [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}],
    )
    assert (owner_sq, calls_sq, pr_sq["_merge_methods"], pr_sq["_merge_methods_blocked"]) == ("me", 1, ["squash"], False)
    assert cmd_sq == ["gh", "pr", "merge", "42", "-R", "acme/squash-rule", "--squash"]

    pr_rb, (_, _, cmd_rb), _ = eval_pr(
        "acme/intersect-rule",
        [
            {"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "rebase"]}},
            {"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash", "rebase"]}},
        ],
    )
    assert pr_rb["_merge_methods"] == ["rebase"] and cmd_rb == ["gh", "pr", "merge", "42", "-R", "acme/intersect-rule", "--rebase"]

    pr_lin, (_, _, cmd_lin), _ = eval_pr("acme/linear-rule", [{"type": "required_linear_history"}])
    assert pr_lin["_merge_methods"] == ["squash", "rebase"] and cmd_lin[-1] == "--squash"

    pr_cls, (_, _, cmd_cls), _ = eval_pr("acme/classic-linear", [], classic_linear=True, default_method="REBASE")
    assert pr_cls["_merge_methods"] == ["rebase", "squash"] and cmd_cls[-1] == "--rebase"

    # Empty intersection, unknown-only methods, or merge-only repo + linear history must block rather than fall back to --merge
    for proj, rules, flags in (
        ("acme/empty-intersect", [
            {"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}},
            {"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}},
        ], None),
        ("acme/unknown-only", [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["fast_forward"]}}], None),
        ("acme/linear-merge-only", [{"type": "required_linear_history"}],
         {"mergeCommitAllowed": True, "squashMergeAllowed": False, "rebaseMergeAllowed": False}),
    ):
        pr_blk, (owner_blk, act_blk, cmd_blk), _ = eval_pr(proj, rules, repo_flags=flags)
        assert pr_blk["_merge_methods"] == [] and pr_blk["_merge_methods_blocked"] is True
        assert lifecycle.mr_merge_method("merge", pr_blk) == ""
        assert stacks.needs_rebase(pr_blk, lifecycle.mr_merge_method("merge", pr_blk)) is True
        assert (owner_blk, cmd_blk) == ("me", None) and "no usable merge method" in act_blk

    # Stacked PR waiting on its parent stays a dependency even when branch merge methods are blocked;
    # a non-stacked PR targeting a non-default branch still reports the blocked merge-method error.
    stacked_blk = {**pr_blk, "target_branch": "parent-feat", "_base_mr": 13}
    owner_st, act_st, cmd_st = evaluator.check_merge(stacked_blk, {"project": "acme/s", "forge": "github", "goal": "Ship"}, gl=eval_gl)
    assert (owner_st, cmd_st) == ("dependency", None) and "waiting on #13" in act_st
    non_default_blk = {**pr_blk, "target_branch": "release/1.0"}
    owner_nd, act_nd, cmd_nd = evaluator.check_merge(non_default_blk, {"project": "acme/s", "forge": "github", "goal": "Ship"}, gl=eval_gl)
    assert (owner_nd, cmd_nd) == ("me", None) and "no usable merge method" in act_nd

    # Empty configured merge_method reports config error instead of blaming branch rulesets
    empty_gl = _fake_eval_gl(lifecycle_opts=lambda _p: {}, repo_merge_method=lambda _p, o=None: "")
    owner_em, act_em, cmd_em = evaluator.check_merge(pr_sq, {"project": "acme/squash-rule", "forge": "github", "goal": "Ship"}, gl=empty_gl)
    assert (owner_em, cmd_em) == ("me", None) and "config" in act_em

    # Malformed ruleset list fails closed, caches as a 5-min miss (never 1h valid), stays blocked on cache hit, and keeps gh_required_approvals None
    gl_bad, bad_calls = _gh_pr_fixture(
        tmp_path, "acme/malformed", [{"type": "pull_request", "parameters": {"allowed_merge_methods": "rebase"}}],
    )
    pr_bad = forge.gh_pr("acme/malformed", 42, gl=gl_bad)
    assert pr_bad["_merge_methods"] == [] and pr_bad["_merge_methods_blocked"] is True and bad_calls[0] == 1
    assert forge.gh_required_approvals("acme/malformed", "main", gl=gl_bad) is None and bad_calls[0] == 1
    owner_bad, _, cmd_bad = evaluator.check_merge(pr_bad, {"project": "acme/malformed", "forge": "github", "goal": "Ship it"}, gl=eval_gl)
    assert (owner_bad, cmd_bad) == ("me", None)
    # Second gh_pr() before APPROVAL_RULES_MISS_TTL expires stays blocked from cache without re-fetching rules
    pr_bad_hit = forge.gh_pr("acme/malformed", 42, gl=gl_bad)
    assert bad_calls[0] == 1 and pr_bad_hit["_merge_methods"] == [] and pr_bad_hit["_merge_methods_blocked"] is True
    owner_hit, _, cmd_hit = evaluator.check_merge(pr_bad_hit, {"project": "acme/malformed", "forge": "github", "goal": "Ship it"}, gl=eval_gl)
    assert (owner_hit, cmd_hit) == ("me", None)
    cache_path = tmp_path / "state" / "approval_rules.json"
    cached = json.loads(cache_path.read_text())
    assert cached["acme/malformed@main"]["n"] is None and cached["acme/malformed@main"]["valid"] is False
    cached["acme/malformed@main"]["at"] -= forge.APPROVAL_RULES_MISS_TTL + 1
    cache_path.write_text(json.dumps(cached))
    gl_ok, ok_calls = _gh_pr_fixture(
        tmp_path, "acme/malformed", [{"type": "pull_request", "parameters": {"required_approving_review_count": 1, "allowed_merge_methods": ["squash"]}}],
    )
    pr_fixed = forge.gh_pr("acme/malformed", 42, gl=gl_ok)
    assert ok_calls[0] == 1 and pr_fixed["_merge_methods"] == ["squash"] and pr_fixed["_merge_methods_blocked"] is False


def test_gh_branch_policy_cache_migration_and_partial_entries(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    # Legacy (no linear/methods), partial (missing methods), and non-dict corrupt entries must refresh and replace on disk
    (state / "approval_rules.json").write_text(json.dumps({
        "acme/legacy@main": {"n": 1, "at": now},
        "acme/partial@main": {"n": 0, "linear": False, "at": now},
        "acme/corrupt@main": ["corrupt"],
    }))
    for proj in ("acme/legacy", "acme/partial", "acme/corrupt"):
        gl_fake, calls = _gh_pr_fixture(
            tmp_path, proj, [{"type": "pull_request", "parameters": {"required_approving_review_count": 1, "allowed_merge_methods": ["squash"]}}],
        )
        pr = forge.gh_pr(proj, 42, gl=gl_fake)
        assert calls[0] == 1 and pr["_merge_methods"] == ["squash"] and pr["_approvals_required"] == 1
    saved = json.loads((state / "approval_rules.json").read_text())
    assert isinstance(saved["acme/corrupt@main"], dict) and saved["acme/corrupt@main"]["methods"] == ["squash"]

    # gh_required_approvals delegates through gl.gh_branch_policy when present
    gl_deleg = SimpleNamespace(gh_branch_policy=lambda _p, _b: {"n": 3, "linear": False, "methods": None})
    assert forge.gh_required_approvals("acme/deleg", "main", gl=gl_deleg) == 3


def _rules_gl_fake(state: Path, run_fn):
    gl_fake = SimpleNamespace(
        STATE=state,
        CONFIG={},
        PROJECT_HOST={},
        _ensure_state_dir=lambda: state.mkdir(parents=True, exist_ok=True),
        forge_host=lambda _p: "",
        repo_main=lambda _p: "",
        run=run_fn,
    )
    gl_fake.gh = lambda *a: forge.gh_api(*a, gl=gl_fake)
    gl_fake.gh_branch_rules = lambda p, b: forge.gh_branch_rules(p, b, gl=gl_fake)
    return gl_fake


def _track_waiters(flight: Any, count: int) -> threading.Event:
    joined = threading.Event()
    seen = 0
    seen_lock = threading.Lock()
    orig_wait = flight.done.wait

    def _wrapped(*a: Any, **kw: Any) -> bool:
        nonlocal seen
        with seen_lock:
            seen += 1
            if seen >= count:
                joined.set()
        return orig_wait(*a, **kw)

    flight.done.wait = _wrapped
    return joined


def test_gh_required_approvals_single_flight_dedupes_same_key(tmp_path):
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    payload = json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}]])

    def fake_run(cmd, **_kw):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return payload

    gl_fake = _rules_gl_fake(tmp_path, fake_run)
    key = (str(tmp_path / "approval_rules.json"), "acme/app@main")

    with ThreadPoolExecutor(max_workers=8) as ex:
        leader = ex.submit(forge.gh_required_approvals, "acme/app", "main", gl=gl_fake)
        assert entered.wait(timeout=2.0)
        all_joined = _track_waiters(forge._APPROVAL_RULES_INFLIGHT[key], 7)
        waiters = [ex.submit(forge.gh_required_approvals, "acme/app", "main", gl=gl_fake) for _ in range(7)]
        assert all_joined.wait(timeout=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in (leader, *waiters)]

    assert results == [2] * 8
    assert calls == 1
    assert forge.gh_required_approvals("acme/app", "main", gl=gl_fake) == 2
    assert calls == 1


def test_gh_required_approvals_double_checked_cache_skips_refetch(tmp_path, monkeypatch):
    calls = 0
    outer_missed = threading.Event()
    release_delayed = threading.Event()
    payload = json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}]])

    def fake_run(cmd, **_kw):
        nonlocal calls
        calls += 1
        return payload

    gl_fake = _rules_gl_fake(tmp_path, fake_run)
    delayed_tid: list[int] = []
    paused_once = False
    orig_cached = forge._cached_approval_rules

    def _pausing_cached(f: Path, key: str) -> tuple[bool, dict[str, Any] | None]:
        nonlocal paused_once
        res = orig_cached(f, key)
        if delayed_tid and threading.get_ident() == delayed_tid[0] and not paused_once:
            paused_once = True
            outer_missed.set()
            assert release_delayed.wait(timeout=5.0)
        return res

    monkeypatch.setattr(forge, "_cached_approval_rules", _pausing_cached)

    def delayed_caller() -> int | None:
        delayed_tid.append(threading.get_ident())
        return forge.gh_required_approvals("acme/app", "main", gl=gl_fake)

    with ThreadPoolExecutor(max_workers=1) as ex:
        f_delayed = ex.submit(delayed_caller)
        assert outer_missed.wait(timeout=2.0)
        # Second caller populates the cache and completes its flight while caller 1 is paused after outer miss.
        assert forge.gh_required_approvals("acme/app", "main", gl=gl_fake) == 2
        assert calls == 1
        release_delayed.set()
        # Delayed caller enters _single_flight as a new leader and hits the inner double-checked cache read.
        assert f_delayed.result(timeout=5.0) == 2

    assert calls == 1


def test_gh_branch_rules_single_flight_dedupes_same_key(tmp_path):
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    payload = json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 3}}]])

    def fake_run(cmd, **_kw):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return payload

    gl_fake = _rules_gl_fake(tmp_path, fake_run)
    key = (id(gl_fake), "acme/app", "main")

    with ThreadPoolExecutor(max_workers=8) as ex:
        leader = ex.submit(forge.gh_branch_rules, "acme/app", "main", gl=gl_fake)
        assert entered.wait(timeout=2.0)
        all_joined = _track_waiters(forge._BRANCH_RULES_INFLIGHT[key], 7)
        waiters = [ex.submit(forge.gh_branch_rules, "acme/app", "main", gl=gl_fake) for _ in range(7)]
        assert all_joined.wait(timeout=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in (leader, *waiters)]

    assert calls == 1
    assert all(r == [{"type": "pull_request", "parameters": {"required_approving_review_count": 3}}] for r in results)
    assert results[0] is not results[1]
    results[0][0]["parameters"]["required_approving_review_count"] = 99
    assert results[1][0]["parameters"]["required_approving_review_count"] == 3


def test_gh_rules_distinct_keys_proceed_concurrently(tmp_path):
    # A 2-party barrier inside fake_run proves two distinct keys execute simultaneously
    # rather than serializing on a global lock.
    in_flight_barrier = threading.Barrier(2, timeout=2.0)
    payload = json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]])

    def fake_run(cmd, **_kw):
        in_flight_barrier.wait()
        return payload

    gl_fake = _rules_gl_fake(tmp_path, fake_run)

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(forge.gh_branch_rules, "acme/one", "main", gl=gl_fake)
        f2 = ex.submit(forge.gh_branch_rules, "acme/two", "main", gl=gl_fake)
        assert len(f1.result(timeout=5.0) or []) == 1
        assert len(f2.result(timeout=5.0) or []) == 1

    in_flight_barrier.reset()
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(forge.gh_required_approvals, "acme/same", "main", gl=gl_fake)
        f2 = ex.submit(forge.gh_required_approvals, "acme/same", "release", gl=gl_fake)
        assert f1.result(timeout=5.0) == 1
        assert f2.result(timeout=5.0) == 1

    # Distinct gl contexts for the same (project, branch) must not coalesce or cross-contaminate.
    in_flight_barrier.reset()
    gl_a = _rules_gl_fake(tmp_path / "a", lambda *_a, **_kw: (in_flight_barrier.wait(), payload)[1])
    payload_b = json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 5}}]])
    gl_b = _rules_gl_fake(tmp_path / "b", lambda *_a, **_kw: (in_flight_barrier.wait(), payload_b)[1])
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(forge.gh_required_approvals, "acme/same", "main", gl=gl_a)
        f2 = ex.submit(forge.gh_required_approvals, "acme/same", "main", gl=gl_b)
        assert f1.result(timeout=5.0) == 1
        assert f2.result(timeout=5.0) == 5


def test_gh_rules_single_flight_cleans_up_on_error(tmp_path):
    # 1. gh_required_approvals: leader raises RuntimeError -> waiter wakes (no hang), subsequent call succeeds.
    entered = threading.Event()
    release = threading.Event()
    attempt = 0

    def flaky_branch_rules(_p, _b):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            entered.set()
            release.wait(timeout=2.0)
            raise RuntimeError("transient boom")
        return [{"type": "pull_request", "parameters": {"required_approving_review_count": 2}}]

    gl_req = _rules_gl_fake(tmp_path / "req", lambda *_a, **_kw: "[]")
    gl_req.gh_branch_rules = flaky_branch_rules
    req_key = (str(tmp_path / "req" / "approval_rules.json"), "acme/err@main")

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(forge.gh_required_approvals, "acme/err", "main", gl=gl_req)
        assert entered.wait(timeout=2.0)
        waiter_joined = _track_waiters(forge._APPROVAL_RULES_INFLIGHT[req_key], 1)
        f2 = ex.submit(forge.gh_required_approvals, "acme/err", "main", gl=gl_req)
        assert waiter_joined.wait(timeout=2.0)
        release.set()
        with pytest.raises(RuntimeError, match="transient boom"):
            f1.result(timeout=5.0)
        with pytest.raises(RuntimeError, match="transient boom"):
            f2.result(timeout=5.0)

    assert forge.gh_required_approvals("acme/err", "main", gl=gl_req) == 2
    assert attempt == 2

    # 2. gh_branch_rules: leader raises BaseException -> waiter wakes (no hang), subsequent call succeeds.
    class _Abort(BaseException):
        pass

    entered2 = threading.Event()
    release2 = threading.Event()
    gh_calls = 0

    def flaky_run(cmd, **_kw):
        nonlocal gh_calls
        gh_calls += 1
        if gh_calls == 1:
            entered2.set()
            release2.wait(timeout=2.0)
            raise _Abort("cancelled")
        return json.dumps([[{"type": "pull_request", "parameters": {"required_approving_review_count": 4}}]])

    gl_br = _rules_gl_fake(tmp_path / "br", flaky_run)
    br_key = (id(gl_br), "acme/err", "main")
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(forge.gh_branch_rules, "acme/err", "main", gl=gl_br)
        assert entered2.wait(timeout=2.0)
        waiter_joined2 = _track_waiters(forge._BRANCH_RULES_INFLIGHT[br_key], 1)
        f2 = ex.submit(forge.gh_branch_rules, "acme/err", "main", gl=gl_br)
        assert waiter_joined2.wait(timeout=2.0)
        release2.set()
        with pytest.raises(_Abort):
            f1.result(timeout=5.0)
        with pytest.raises(_Abort):
            f2.result(timeout=5.0)

    assert forge.gh_branch_rules("acme/err", "main", gl=gl_br) == [
        {"type": "pull_request", "parameters": {"required_approving_review_count": 4}}
    ]
    assert gh_calls == 2


def test_gh_branch_policy_single_flight_dedupes_and_isolates_copies(tmp_path: Path) -> None:
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    payload = json.dumps([[{
        "type": "pull_request",
        "parameters": {"required_approving_review_count": 2, "allowed_merge_methods": ["squash", "rebase"]},
    }]])

    def fake_run(cmd, **_kw):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return payload

    gl_fake = _rules_gl_fake(tmp_path, fake_run)
    key = (str(tmp_path / "approval_rules.json"), "acme/policy@main")

    with ThreadPoolExecutor(max_workers=6) as ex:
        leader = ex.submit(forge.gh_branch_policy, "acme/policy", "main", gl=gl_fake)
        assert entered.wait(timeout=2.0)
        all_joined = _track_waiters(forge._APPROVAL_RULES_INFLIGHT[key], 5)
        waiters = [ex.submit(forge.gh_branch_policy, "acme/policy", "main", gl=gl_fake) for _ in range(5)]
        assert all_joined.wait(timeout=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in (leader, *waiters)]

    assert calls == 1
    assert all(
        isinstance(r, dict) and r["n"] == 2 and r["linear"] is False and r["methods"] == ["squash", "rebase"]
        for r in results
    )
    assert results[0] is not results[1] and results[0]["methods"] is not results[1]["methods"]
    results[0]["methods"].append("merge")
    assert results[1]["methods"] == ["squash", "rebase"]


def test_gh_branch_policy_fresh_scope_and_outage_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    eval_gl = _fake_eval_gl(
        lifecycle_opts=lambda _p: {},
        repo_merge_method=lambda _p, o=None: lifecycle.repo_merge_method(o or {}, default_method="merge"),
    )
    ws = {"project": "acme/live", "forge": "github", "goal": "Ship it"}
    live_rules: list[Any] | None = []
    calls = [0]

    gl_fake, _ = _gh_pr_fixture(tmp_path, "acme/live", [])

    def dynamic_rules(_p: str, _b: str) -> list[Any] | None:
        calls[0] += 1
        return live_rules

    gl_fake.gh_branch_rules = dynamic_rules
    cache_path = tmp_path / "state" / "approval_rules.json"

    # Initial fresh read allows all methods -> --merge
    with forge.fresh_branch_policy():
        pr1 = forge.gh_pr("acme/live", 42, gl=gl_fake)
        # Second read inside the same fresh scope reuses the just-fetched policy
        pr1_again = forge.gh_pr("acme/live", 42, gl=gl_fake)
    assert calls[0] == 1 and pr1["_merge_methods"] == ["merge", "squash", "rebase"] and pr1_again["_merge_methods"] == pr1["_merge_methods"]
    assert evaluator.check_merge(pr1, ws, gl=eval_gl)[2][-1] == "--merge"

    # Tighten only allowed_merge_methods to [rebase]: non-fresh stays cached, fresh scope revalidates immediately
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    assert forge.gh_pr("acme/live", 42, gl=gl_fake)["_merge_methods"] == ["merge", "squash", "rebase"] and calls[0] == 1
    with forge.fresh_branch_policy():
        pr2 = forge.gh_pr("acme/live", 42, gl=gl_fake)
    assert calls[0] == 2 and pr2["_merge_methods"] == ["rebase"] and pr2["_branch_rules_stale"] is False
    assert evaluator.check_merge(pr2, ws, gl=eval_gl)[2][-1] == "--rebase"

    # A nested fresh_branch_policy() starts a fresh scope and revalidates live
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}]
    with forge.fresh_branch_policy():
        assert forge.gh_branch_policy("acme/live", "main", gl=gl_fake)["methods"] == ["squash"]  # type: ignore[index]
        live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
        assert forge.gh_branch_policy("acme/live", "main", gl=gl_fake)["methods"] == ["squash"]  # type: ignore[index]
        with forge.fresh_branch_policy():
            assert forge.gh_branch_policy("acme/live", "main", gl=gl_fake)["methods"] == ["rebase"]  # type: ignore[index]
    assert calls[0] == 4

    # Expire cached rebase-only policy, then fail rules endpoint while GraphQL stays healthy:
    # known restriction must be preserved (never downgraded to --merge) and flagged stale
    cached = json.loads(cache_path.read_text())
    cached["acme/live@main"]["at"] -= forge.APPROVAL_RULES_TTL + 1
    cache_path.write_text(json.dumps(cached))
    live_rules = None
    with forge.fresh_branch_policy():
        pr_outage = forge.gh_pr("acme/live", 42, gl=gl_fake)
    assert calls[0] == 5 and pr_outage["_merge_methods"] == ["rebase"] and pr_outage["_branch_rules_stale"] is True
    owner_o, act_o, cmd_o = evaluator.check_merge(pr_outage, ws, gl=eval_gl)
    assert (owner_o, cmd_o[-1]) == ("me", "--rebase") and "using cached rules" in act_o
    disk_outage = json.loads(cache_path.read_text())["acme/live@main"]
    assert disk_outage["n"] == 0 and disk_outage["methods"] == ["rebase"] and disk_outage["stale"] is True

    # Stale warning also appears on reviewers (cached approval count) and ci (pending semantic audit) verdicts
    stale_rev_mr = {**pr_outage, "_approvals_required": 1, "_approved_by": []}
    rev_gl = _fake_eval_gl(
        lifecycle_opts=lambda _p: set(),
        repo_merge_method=lambda _p, o=None: "merge",
        repo_human_approval=lambda _o: True,
        approvals_needed=forge.approvals_needed,
    )
    rev_owner, rev_act, rev_cmd = evaluator.check_merge(stale_rev_mr, ws, gl=rev_gl)
    assert (rev_owner, rev_cmd) == ("reviewers", None) and "using cached rules" in rev_act
    ci_gl = _fake_eval_gl(
        lifecycle_opts=lambda _p: {"automerge"},
        repo_merge_method=lambda _p, o=None: "merge",
        repo_auto_merge=lambda _o: True,
        _audit_merge_verdict=lambda _w, _m: {"ok": False, "pending": True, "failed": [], "target_oid": "base42"},
    )
    ci_owner, ci_act, ci_cmd = evaluator.check_merge(pr_outage, ws, gl=ci_gl)
    assert ci_owner == "ci" and ci_cmd[-1] == "--rebase" and "using cached rules" in ci_act

    # Repeated outage still preserves rebase-only; non-fresh hits 5-min stale TTL without spamming, retries after 5 min
    with forge.fresh_branch_policy():
        pr_outage2 = forge.gh_pr("acme/live", 42, gl=gl_fake)
    assert calls[0] == 6 and pr_outage2["_merge_methods"] == ["rebase"] and pr_outage2["_branch_rules_stale"] is True
    assert forge.gh_pr("acme/live", 42, gl=gl_fake)["_merge_methods"] == ["rebase"] and calls[0] == 6
    cached = json.loads(cache_path.read_text())
    cached["acme/live@main"]["at"] -= forge.APPROVAL_RULES_MISS_TTL + 1
    cache_path.write_text(json.dumps(cached))
    assert forge.gh_pr("acme/live", 42, gl=gl_fake)["_merge_methods"] == ["rebase"] and calls[0] == 7

    # Restore endpoint immediately during the 5-min stale TTL: fresh scope recovers right away with no stale warning
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}]
    with forge.fresh_branch_policy():
        pr_rec = forge.gh_pr("acme/live", 42, gl=gl_fake)
    assert calls[0] == 8 and pr_rec["_merge_methods"] == ["squash"] and pr_rec["_branch_rules_stale"] is False
    owner_r, act_r, cmd_r = evaluator.check_merge(pr_rec, ws, gl=eval_gl)
    assert (owner_r, cmd_r[-1]) == ("me", "--squash") and "cached rules" not in act_r

    # Transient OSError reading approval_rules.json never wipes cached restrictions for any branch
    before_text = cache_path.read_text()
    orig_read_text = Path.read_text

    def failing_read(self: Path, *a: Any, **kw: Any) -> str:
        if self == cache_path:
            raise PermissionError("transient read error")
        return orig_read_text(self, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", failing_read)
        assert forge._save_failed_policy(cache_path, "acme/other@main", int(time.time()), state_dir_fn=gl_fake._ensure_state_dir) is None
        forge.save_approval_rules(cache_path, "acme/other@main", {"n": 0, "linear": False, "methods": None, "at": 1}, state_dir_fn=gl_fake._ensure_state_dir)
    assert cache_path.read_text() == before_text

    # Corrupt non-UTF-8 bytes in approval_rules.json are treated as empty and cleanly replaced (never raise)
    corrupt_path = tmp_path / "corrupt_state" / "approval_rules.json"
    corrupt_path.parent.mkdir()
    corrupt_path.write_bytes(b"\xff\xfe\x00invalid")
    assert forge.load_approval_rules(corrupt_path) == {}
    gl_corrupt = _rules_gl_fake(corrupt_path.parent, lambda *_a, **_kw: json.dumps([[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]]))
    assert forge.gh_branch_policy("acme/corrupt-utf8", "main", gl=gl_corrupt)["methods"] == ["rebase"]  # type: ignore[index]

    # Overlapping fresh scope does not coalesce onto an earlier in-flight gh_branch_rules() call
    first_entered = threading.Event()
    release_first = threading.Event()
    ov_calls = 0
    ov_lock = threading.Lock()

    def overlapping_run(_cmd: list[str], **_kw: Any) -> str:
        nonlocal ov_calls
        with ov_lock:
            ov_calls += 1
            n = ov_calls
        if n == 1:
            first_entered.set()
            release_first.wait(timeout=5.0)
            return json.dumps([[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "squash", "rebase"]}}]])
        return json.dumps([[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]])

    gl_ov = _rules_gl_fake(tmp_path / "ov_state", overlapping_run)
    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_old = ex.submit(forge.gh_branch_policy, "acme/overlap", "main", gl=gl_ov)
        assert first_entered.wait(timeout=2.0)

        def run_fresh() -> dict[str, Any] | None:
            with forge.fresh_branch_policy():
                return forge.gh_branch_policy("acme/overlap", "main", gl=gl_ov)

        fut_fresh = ex.submit(run_fresh)
        fresh_pol = fut_fresh.result(timeout=5.0)
        release_first.set()
        old_pol = fut_old.result(timeout=5.0)
    assert ov_calls == 2 and fresh_pol is not None and fresh_pol["methods"] == ["rebase"]
    # Superseded older fetch adopts the newer authoritative policy already on disk
    assert old_pol is not None and old_pol["methods"] == ["rebase"]
    # Older in-flight request finishing late must NOT overwrite the newer fresh policy on disk,
    # and a subsequent outage must preserve the newer rebase-only restriction.
    ov_cache = tmp_path / "ov_state" / "approval_rules.json"
    assert json.loads(ov_cache.read_text())["acme/overlap@main"]["methods"] == ["rebase"]
    gl_ov_down = _rules_gl_fake(tmp_path / "ov_state", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("HTTP 502")))
    with forge.fresh_branch_policy():
        ov_stale = forge.gh_branch_policy("acme/overlap", "main", gl=gl_ov_down)
    assert ov_stale is not None and ov_stale["methods"] == ["rebase"] and ov_stale["stale"] is True

    # A newer failed read must NOT advance the written sequence and block an older authoritative success from persisting
    fail_first_cache = tmp_path / "fail_first_state" / "approval_rules.json"
    seq_ok = forge._next_policy_seq(fail_first_cache, "acme/fail-seq@main")
    seq_fail = forge._next_policy_seq(fail_first_cache, "acme/fail-seq@main")
    ensure_ff = lambda: fail_first_cache.parent.mkdir(parents=True, exist_ok=True)
    assert forge._save_failed_policy(fail_first_cache, "acme/fail-seq@main", int(time.time()), state_dir_fn=ensure_ff, seq=seq_fail) is None
    forge.save_approval_rules(
        fail_first_cache, "acme/fail-seq@main",
        {"n": 0, "linear": False, "methods": ["rebase"], "at": int(time.time())},
        state_dir_fn=ensure_ff, seq=seq_ok,
    )
    assert json.loads(fail_first_cache.read_text())["acme/fail-seq@main"]["methods"] == ["rebase"]

    # Cold-start outage caches n=None for non-fresh calls, but fresh scope recovers immediately once endpoint returns
    gl_cold, _ = _gh_pr_fixture(tmp_path, "acme/cold", [])
    cold_rules: list[Any] | None = None
    cold_calls = [0]
    gl_cold.gh_branch_rules = lambda _p, _b: (cold_calls.__setitem__(0, cold_calls[0] + 1), cold_rules)[1]
    with forge.fresh_branch_policy():
        assert forge.gh_branch_policy("acme/cold", "main", gl=gl_cold) is None
    assert cold_calls[0] == 1 and forge.gh_branch_policy("acme/cold", "main", gl=gl_cold) is None and cold_calls[0] == 1
    cold_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    with forge.fresh_branch_policy():
        pr_cold_rec = forge.gh_pr("acme/cold", 42, gl=gl_cold)
    assert cold_calls[0] == 2 and pr_cold_rec["_merge_methods"] == ["rebase"]

    # Expired malformed ruleset followed by read failure keeps failing closed (never unblocks to --merge)
    gl_mal, _ = _gh_pr_fixture(tmp_path, "acme/mal-outage", [])
    mal_rules: list[Any] | None = [{"type": "pull_request", "parameters": {"allowed_merge_methods": "bad"}}]
    gl_mal.gh_branch_rules = lambda _p, _b: mal_rules
    assert forge.gh_pr("acme/mal-outage", 42, gl=gl_mal)["_merge_methods_blocked"] is True
    cached = json.loads(cache_path.read_text())
    cached["acme/mal-outage@main"]["at"] -= forge.APPROVAL_RULES_MISS_TTL + 1
    cache_path.write_text(json.dumps(cached))
    mal_rules = None
    with forge.fresh_branch_policy():
        pr_mal_stale = forge.gh_pr("acme/mal-outage", 42, gl=gl_mal)
    assert pr_mal_stale["_merge_methods_blocked"] is True and pr_mal_stale["_branch_rules_stale"] is True
    owner_m, act_m, cmd_m = evaluator.check_merge(pr_mal_stale, {"project": "acme/mal-outage", "forge": "github", "goal": "Ship"}, gl=eval_gl)
    assert (owner_m, cmd_m) == ("me", None) and "no usable merge method" in act_m and "using cached rules" in act_m


def test_scan_fresh_and_orchestrate_guard_revalidate_gh_branch_policy(gl_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import greenlight
    import orchestrate

    state = gl_home
    monkeypatch.setattr(greenlight, "ME", "alice")
    monkeypatch.setattr(greenlight, "CONFIG", {**greenlight.CONFIG, "merge_method": "merge", "require_human_approval": False})

    live_rules: list[Any] | None = []
    rules_calls = [0]
    graphql_resp = {
        "data": {
            "viewer": {"login": "alice"},
            "repository": {
                "defaultBranchRef": {"name": "main"},
                "viewerDefaultMergeMethod": "MERGE",
                "mergeCommitAllowed": True,
                "squashMergeAllowed": True,
                "rebaseMergeAllowed": True,
                "openPrs": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [{
                        "number": 42, "headRefName": "feat", "baseRefName": "main",
                        "updatedAt": "2026-01-02", "headRefOid": "sha42", "isDraft": False,
                        "reviewDecision": "APPROVED", "isCrossRepository": False,
                        "author": {"login": "alice"}, "headRepository": None,
                        "headRepositoryOwner": {"login": "alice"},
                        "closingIssuesReferences": {"nodes": []},
                    }],
                },
                "pullRequest": {
                    "number": 42, "url": "https://github.com/acme/scan/pull/42", "title": "PR 42", "body": "",
                    "state": "OPEN", "isDraft": False, "createdAt": "2026-01-01", "updatedAt": "2026-01-02", "mergedAt": None,
                    "author": {"login": "alice", "avatarUrl": None},
                    "headRefName": "feat", "headRefOid": "sha42", "isCrossRepository": False,
                    "baseRefName": "main",
                    "baseRef": {
                        "target": {"oid": "base42"},
                        "branchProtectionRule": {"requiredApprovingReviewCount": 0, "requiresLinearHistory": False},
                    },
                    "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                    "labels": {"nodes": []}, "milestone": None, "assignees": {"nodes": []},
                    "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []},
                    "myReviews": {"totalCount": 0, "nodes": []},
                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
                },
            },
        }
    }

    def fake_run(cmd: list[str], **_kw: Any) -> str:
        if "graphql" in cmd:
            pr_num = next((int(str(a)[2:]) for a in cmd if str(a).startswith("n=")), 42)
            resp = json.loads(json.dumps(graphql_resp))
            resp["data"]["repository"]["pullRequest"]["number"] = pr_num
            resp["data"]["repository"]["pullRequest"]["url"] = f"https://github.com/acme/scan/pull/{pr_num}"
            resp["data"]["repository"]["pullRequest"]["headRefName"] = "feat" if pr_num == 42 else f"feat{pr_num}"
            return json.dumps(resp)
        if any("/rules/branches/" in str(a) for a in cmd):
            rules_calls[0] += 1
            if live_rules is None:
                raise RuntimeError("HTTP 502")
            return json.dumps([live_rules])
        return "[]"

    wt_path = str(tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    wt = {
        "worktreeId": "wt-1", "name": "feat", "path": wt_path, "branch": "feat",
        "repoId": "github:acme/scan", "comment": "Merge #42", "pr": {"number": 42},
    }
    monkeypatch.setattr(greenlight, "run", fake_run)
    monkeypatch.setattr(greenlight, "_scan_inputs", lambda _only: ([wt], {"github:acme/scan": ("github", "acme/scan")}, {}))
    monkeypatch.setattr(greenlight, "_scan_rows", lambda *_a, **_kw: ([{
        "id": "wt-1", "name": "feat", "path": wt_path, "branch": "feat", "project": "acme/scan", "forge": "github",
        "goal": "Merge #42", "comment": "Merge #42", "linked_mr": 42, "agent": {"state": "none", "idle_h": None},
    }], [], {}))
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda _p: {"name": "default.md", "opts": [], "stages": [{"key": "merge", "done": "merged"}]})
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda _p: set())
    monkeypatch.setattr(greenlight, "lifecycle", lambda _p: ("default.md", ["merge"]))
    monkeypatch.setattr(greenlight, "holds_tip", lambda *_a, **_kw: True)
    monkeypatch.setattr(greenlight, "born_after", lambda *_a, **_kw: False)
    monkeypatch.setattr(greenlight, "lookup_branch", lambda r: (r["branch"], True))

    # 1. Fresh workspace scan sees all methods -> --merge
    r1 = greenlight.scan(save=True, workspace="feat")["rows"][0]
    assert r1["next"]["step"] == "merge" and r1["next"]["cmd"][-1] == "--merge" and rules_calls[0] == 1, r1["next"]

    # 2. Tighten ruleset to [rebase] without aging cache -> fresh workspace scan immediately emits --rebase
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    r2 = greenlight.scan(save=True, workspace="feat")["rows"][0]
    assert r2["next"]["step"] == "merge" and r2["next"]["cmd"][-1] == "--rebase" and rules_calls[0] == 2

    # 3. Expire rebase-only cache, fail rules endpoint once -> keeps --rebase + stale warning (never --merge)
    cache_path = state / "approval_rules.json"
    cached = json.loads(cache_path.read_text())
    cached["acme/scan@main"]["at"] -= forge.APPROVAL_RULES_TTL + 1
    cache_path.write_text(json.dumps(cached))
    live_rules = None
    r3 = greenlight.scan(save=True, workspace="feat")["rows"][0]
    assert r3["next"]["cmd"][-1] == "--rebase" and "using cached rules" in r3["next"]["action"] and rules_calls[0] == 3

    # 4. Restore endpoint to [squash] and scan --fresh immediately -> recovers --squash within 5-min miss TTL
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}]
    r4 = greenlight.scan(save=True, reuse=False)["rows"][0]
    assert r4["next"]["cmd"][-1] == "--squash" and "cached rules" not in r4["next"]["action"] and rules_calls[0] == 4

    # 5. Pre-action check: ruleset changes from [squash] to [rebase] right after scan (cache still fresh!) ->
    #    orchestrate.current_mr_state revalidates live and disagrees with scanned_mr_state on merge_cmd
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    cur = orchestrate.current_mr_state(r4)
    scn = orchestrate.scanned_mr_state(r4)
    assert rules_calls[0] == 5
    assert scn["merge_cmd"][-1] == "--squash" and cur["merge_cmd"][-1] == "--rebase" and cur != scn

    # 6. Multi-workspace fresh scan propagates fresh_branch_policy across ThreadPoolExecutor workers
    #    and dedupes two distinct PRs (#42 and #43) targeting the same (project, branch) to one live rules fetch
    wt1b_path = str(tmp_path / "wt1b")
    wt2_path = str(tmp_path / "wt2")
    (tmp_path / "wt1b").mkdir()
    (tmp_path / "wt2").mkdir()
    wt1b = {
        "worktreeId": "wt-1b", "name": "feat43", "path": wt1b_path, "branch": "feat43",
        "repoId": "github:acme/scan", "comment": "Merge #43", "pr": {"number": 43},
    }
    wt2 = {
        "worktreeId": "wt-2", "name": "feat2", "path": wt2_path, "branch": "feat2",
        "repoId": "github:acme/scan2", "comment": "Merge #42", "pr": {"number": 42},
    }
    monkeypatch.setattr(
        greenlight, "_scan_inputs",
        lambda _only: ([wt, wt1b, wt2], {"github:acme/scan": ("github", "acme/scan"), "github:acme/scan2": ("github", "acme/scan2")}, {}),
    )
    monkeypatch.setattr(greenlight, "_scan_rows", lambda *_a, **_kw: ([
        {
            "id": "wt-1", "name": "feat", "path": wt_path, "branch": "feat", "project": "acme/scan", "forge": "github",
            "goal": "Merge #42", "comment": "Merge #42", "linked_mr": 42, "agent": {"state": "none", "idle_h": None},
        },
        {
            "id": "wt-1b", "name": "feat43", "path": wt1b_path, "branch": "feat43", "project": "acme/scan", "forge": "github",
            "goal": "Merge #43", "comment": "Merge #43", "linked_mr": 43, "agent": {"state": "none", "idle_h": None},
        },
        {
            "id": "wt-2", "name": "feat2", "path": wt2_path, "branch": "feat2", "project": "acme/scan2", "forge": "github",
            "goal": "Merge #42", "comment": "Merge #42", "linked_mr": 42, "agent": {"state": "none", "idle_h": None},
        },
    ], [], {}))
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}]
    multi = greenlight.scan(save=True, reuse=False)["rows"]
    assert len(multi) == 3 and all(row["next"]["cmd"][-1] == "--squash" for row in multi)
    assert {row["mr"]["iid"] for row in multi if row["project"] == "acme/scan"} == {42, 43}
    assert rules_calls[0] == 7  # 2 distinct (project, branch) keys across 3 workspaces / 2 distinct PRs in acme/scan

    # 7. MrCache(force_refresh=True) + cached_mr_details revalidates policy via its own FreshPolicyScope
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    mcache = forge.MrCache(state=state, config={}, full_scan=True, force_refresh=True)
    listed = {"updatedAt": "2026-01-02", "headRefOid": "sha42", "isDraft": False, "baseRefName": "main", "reviewDecision": "APPROVED"}
    mr_fresh = forge.cached_mr_details("acme/scan", 42, "github", listed, mcache, mr_details_fn=greenlight.mr_details)
    assert mr_fresh["_merge_methods"] == ["rebase"] and rules_calls[0] == 8

    # 8. Outage -> incremental gh_renew() after recovery clears _branch_rules_stale so current_mr_state matches scan
    cached = json.loads(cache_path.read_text())
    cached["acme/scan@main"]["at"] -= forge.APPROVAL_RULES_TTL + 1
    cache_path.write_text(json.dumps(cached))
    live_rules = None
    stale_cache = forge.MrCache(state=state, config={}, full_scan=True, force_refresh=True)
    stale_mr = forge.cached_mr_details("acme/scan", 42, "github", listed, stale_cache, mr_details_fn=greenlight.mr_details)
    assert stale_mr["_branch_rules_stale"] is True and stale_mr["_merge_methods"] == ["rebase"]
    stale_cache.save()
    cached = json.loads(cache_path.read_text())
    cached["acme/scan@main"]["at"] -= forge.APPROVAL_RULES_MISS_TTL + 1
    cache_path.write_text(json.dumps(cached))
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    live_pr = {
        **graphql_resp["data"]["repository"]["pullRequest"],
        "reviews": {"totalCount": 0},
        "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }
    renew_resp = {"data": {"viewer": {"login": "alice"}, "repository": {
        **{k: v for k, v in graphql_resp["data"]["repository"].items() if k not in ("openPrs", "pullRequest")},
        "pr42": live_pr,
    }}}
    orig_fake_run = fake_run

    def renew_run(cmd: list[str], **kw: Any) -> str:
        if "graphql" in cmd and any("pr42:" in str(a) for a in cmd):
            return json.dumps(renew_resp)
        return orig_fake_run(cmd, **kw)

    monkeypatch.setattr(greenlight, "run", renew_run)
    renew_cache = forge.MrCache(state=state, config={}, full_scan=True, force_refresh=False)
    forge.gh_renew(renew_cache, {("acme/scan", 42): listed}, gl=greenlight)
    renewed = forge.cached_mr_details("acme/scan", 42, "github", listed, renew_cache, mr_details_fn=greenlight.mr_details)
    assert renewed["_branch_rules_stale"] is False and renewed["_merge_methods"] == ["rebase"]
    renewed_nxt = greenlight.evaluate(r4, renewed, None)
    assert "cached rules" not in renewed_nxt["action"]
    renewed_row = {**r4, "next": renewed_nxt, "_base_next": dict(renewed_nxt)}
    assert orchestrate.current_mr_state(renewed_row) == orchestrate.scanned_mr_state(renewed_row)

    # 9. Full send _merge_after_ready() revalidates branch policy when rules tighten after marking ready
    import audit
    import fullsend

    live_rules = []
    with forge.fresh_branch_policy():
        assert forge.gh_branch_policy("acme/scan", "main", gl=greenlight)["methods"] is None  # type: ignore[index]
    live_rules = [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda _p: {"automerge"})
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda _p: {
        "name": "greenlight.md", "opts": ["automerge"],
        "stages": [{"key": "ready", "done": "not_draft"}, {"key": "merge", "done": "merged"}],
    })
    monkeypatch.setattr(fullsend, "generation", lambda _r: "gen-1")
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_kw: None)
    monkeypatch.setattr(audit, "merge_verdict", lambda *_a, **_kw: {"ok": True, "failed": [], "target_oid": "base42"})
    captured_cmds: list[list[str]] = []
    monkeypatch.setattr(orchestrate, "plan", lambda rows, *_a, **_kw: [{"do": "cmd", "cmd": rows[0]["next"]["cmd"], "generation": "gen-1"}])
    monkeypatch.setattr(orchestrate, "act_one", lambda _r, _n, a, *_a, **_kw: captured_cmds.append(a["cmd"]) or ["ran merge"])
    ready_row = {**r4, "mr": {**r4["mr"], "draft": True, "_branch_rules_stale": True}}
    assert orchestrate._merge_after_ready(ready_row, "gen-1", []) == ["ran merge"]
    assert len(captured_cmds) == 1 and captured_cmds[0][2] == "checked-merge" and captured_cmds[0][-1] == "--rebase"


def _make_fake_gh_race_rig(tmp_path: Path) -> SimpleNamespace:
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    origin, main, wt = tmp_path / "origin.git", tmp_path / "race", tmp_path / "wt-feat"
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_env = {
        **clean_env, "GIT_AUTHOR_NAME": "Alice", "GIT_AUTHOR_EMAIL": "alice@example.com",
        "GIT_COMMITTER_NAME": "Alice", "GIT_COMMITTER_EMAIL": "alice@example.com",
    }

    def git(cwd: Path, *args: str) -> str:
        p = subprocess.run(["git", "-C", str(cwd), *args], env=git_env, capture_output=True, text=True, check=True)
        return p.stdout.strip()

    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], env=git_env, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], env=git_env, check=True)
    git(main, "remote", "add", "origin", str(origin))
    (main / "README.md").write_text("hi\n")
    git(main, "add", "README.md")
    git(main, "commit", "-q", "-m", "init")
    git(main, "push", "-q", "-u", "origin", "main")
    git(main, "worktree", "add", "-q", "-b", "feat", str(wt), "main")
    (wt / "feat.txt").write_text("change\n")
    git(wt, "add", "feat.txt")
    git(wt, "commit", "-q", "-m", "feat")
    git(wt, "push", "-q", "-u", "origin", "feat")
    head_sha = git(wt, "rev-parse", "HEAD")
    base_sha = git(main, "rev-parse", "HEAD")
    git(main, "remote", "set-url", "origin", "https://github.com/acme/race.git")

    spec_path = tmp_path / "gh_spec.json"
    spec_path.write_text(json.dumps({"rules": [], "fail_rules": False, "head_sha": head_sha, "base_sha": base_sha}))
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "spec = json.loads(Path(os.environ['FAKE_GH_SPEC']).read_text())\n"
        "if any('/rules/branches/' in a for a in args):\n"
        "    enter = os.environ.get('FAKE_GH_HOLD_ENTER')\n"
        "    release = os.environ.get('FAKE_GH_HOLD_RELEASE')\n"
        "    if enter and release:\n"
        "        captured = spec['rules']\n"
        "        Path(enter).write_text('entered\\n')\n"
        "        deadline = time.monotonic() + 45.0\n"
        "        while not Path(release).exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "        if not Path(release).exists():\n"
        "            sys.stderr.write('hold barrier timed out waiting for release\\n')\n"
        "            sys.exit(1)\n"
        "        ack = os.environ.get('FAKE_GH_HOLD_ACK')\n"
        "        if ack:\n"
        "            Path(ack).write_text('acked\\n')\n"
        "        print(json.dumps([captured]))\n"
        "        sys.exit(0)\n"
        "    if spec.get('fail_rules'):\n"
        "        sys.stderr.write('HTTP 502 Bad Gateway\\n')\n"
        "        sys.exit(1)\n"
        "    print(json.dumps([spec['rules']]))\n"
        "    sys.exit(0)\n"
        "pr = {\n"
        "    'number': 42, 'url': 'https://github.com/acme/race/pull/42', 'title': 'PR 42', 'body': '',\n"
        "    'state': 'OPEN', 'isDraft': False, 'createdAt': '2026-01-01T00:00:00Z',\n"
        "    'updatedAt': '2026-01-02T00:00:00Z', 'mergedAt': None, 'closedAt': None,\n"
        "    'author': {'login': 'alice', 'avatarUrl': None},\n"
        "    'headRefName': 'feat', 'headRefOid': spec['head_sha'], 'isCrossRepository': False,\n"
        "    'headRepository': {'name': 'race', 'nameWithOwner': 'acme/race'},\n"
        "    'headRepositoryOwner': {'login': 'alice'},\n"
        "    'baseRefName': 'main',\n"
        "    'baseRef': {'target': {'oid': spec['base_sha']},\n"
        "                'branchProtectionRule': {'requiredApprovingReviewCount': 0, 'requiresLinearHistory': False}},\n"
        "    'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN', 'isInMergeQueue': False, 'reviewDecision': 'APPROVED',\n"
        "    'labels': {'nodes': []}, 'milestone': None, 'assignees': {'nodes': []},\n"
        "    'reviewRequests': {'nodes': []}, 'latestOpinionatedReviews': {'nodes': []},\n"
        "    'myReviews': {'totalCount': 0, 'nodes': []},\n"
        "    'reviewThreads': {'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': []},\n"
        "    'commits': {'nodes': [{'commit': {'statusCheckRollup': {'state': 'SUCCESS', 'contexts': {'pageInfo': {'hasNextPage': False}, 'nodes': []}}}}]},\n"
        "}\n"
        "if 'graphql' in args:\n"
        "    open_node = {\n"
        "        'number': 42, 'headRefName': 'feat', 'baseRefName': 'main', 'updatedAt': '2026-01-02T00:00:00Z',\n"
        "        'headRefOid': spec['head_sha'], 'isDraft': False, 'reviewDecision': 'APPROVED', 'isCrossRepository': False,\n"
        "        'author': {'login': 'alice'}, 'headRepository': {'name': 'race', 'nameWithOwner': 'acme/race'},\n"
        "        'headRepositoryOwner': {'login': 'alice'}, 'closingIssuesReferences': {'nodes': []},\n"
        "    }\n"
        "    print(json.dumps({'data': {'viewer': {'login': 'alice'}, 'repository': {\n"
        "        'defaultBranchRef': {'name': 'main'}, 'viewerDefaultMergeMethod': 'MERGE',\n"
        "        'mergeCommitAllowed': True, 'squashMergeAllowed': True, 'rebaseMergeAllowed': True,\n"
        "        'openPrs': {'pageInfo': {'hasNextPage': False}, 'nodes': [open_node]},\n"
        "        'pullRequest': pr, 'pr42': {**pr, 'reviews': {'totalCount': 0}},\n"
        "    }}}))\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['pr', 'list']:\n"
        "    print(json.dumps([{\n"
        "        'number': 42, 'headRefName': 'feat', 'baseRefName': 'main', 'updatedAt': '2026-01-02T00:00:00Z',\n"
        "        'headRefOid': spec['head_sha'], 'isDraft': False, 'reviewDecision': 'APPROVED', 'isCrossRepository': False,\n"
        "        'author': {'login': 'alice'}, 'headRepository': {'name': 'race', 'nameWithOwner': 'acme/race'},\n"
        "        'headRepositoryOwner': {'login': 'alice'}, 'closingIssuesReferences': [],\n"
        "    }]))\n"
        "    sys.exit(0)\n"
        "print('[]')\n"
    )
    fake_gh.chmod(0o755)
    (home / "config.json").write_text(json.dumps({"merge_method": "merge", "require_human_approval": False}))
    (home / "repos.json").write_text(json.dumps([str(main)]))
    (home / "goals.json").write_text(json.dumps({str(wt.resolve()): "Merge #42"}))
    (home / "me.json").write_text(json.dumps({"me": "alice"}))
    (home / "imported.json").write_text("{}")
    (home / "lifecycles").mkdir()
    (home / "lifecycles" / "race.md").write_text("1. `merge`\n")
    return SimpleNamespace(home=home, bin_dir=bin_dir, wt=wt, spec=spec_path)


def test_approval_rules_cross_process_ordering_and_mr_cache_regression(tmp_path: Path) -> None:
    """Late older CLI scan must not overwrite a newer rebase-only policy or mr_cache across separate processes."""
    rig = _make_fake_gh_race_rig(tmp_path)
    tmux_dir = tempfile.mkdtemp(prefix="gl-race-tmux-")
    base_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GREENLIGHT_HOME": str(rig.home),
        "GREENLIGHT_ADE": "native",
        "GREENLIGHT_ME": "alice",
        "TMUX_TMPDIR": tmux_dir,
        "FAKE_GH_SPEC": str(rig.spec),
        "PATH": f"{rig.bin_dir}:{os.environ.get('PATH', '')}",
    }
    scan_cmd = [sys.executable, str(SCRIPTS / "greenlight.py"), "scan"]
    ws_cmd = [*scan_cmd, "--fresh", "--workspace", str(rig.wt), "--json"]

    def set_spec(**updates: Any) -> None:
        rig.spec.write_text(json.dumps(json.loads(rig.spec.read_text()) | updates))

    proc_a: subprocess.Popen[str] | None = None
    try:
        seed = subprocess.run([*scan_cmd, "--json"], env=base_env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert seed.returncode == 0, (seed.stdout, seed.stderr)
        assert json.loads(seed.stdout)["rows"][0]["next"]["cmd"][-1] == "--merge"

        # Process A starts first on unrestricted main and pauses inside fake gh after allocating its policy seq.
        enter, release, ack = tmp_path / "hold.entered", tmp_path / "hold.release", tmp_path / "hold.ack"
        env_a = {
            **base_env,
            "FAKE_GH_HOLD_ENTER": str(enter),
            "FAKE_GH_HOLD_RELEASE": str(release),
            "FAKE_GH_HOLD_ACK": str(ack),
        }
        proc_a = subprocess.Popen(ws_cmd, env=env_a, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 15.0
        while not enter.exists() and time.monotonic() < deadline:
            assert proc_a.poll() is None, proc_a.communicate()
            time.sleep(0.02)
        assert enter.exists(), "Process A never reached the rules endpoint"

        # Process B runs in a separate interpreter with tightened rebase-only rules and finishes first.
        set_spec(rules=[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}])
        res_b = subprocess.run(ws_cmd, env=base_env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert res_b.returncode == 0, (res_b.stdout, res_b.stderr)
        assert json.loads(res_b.stdout)["rows"][0]["next"]["cmd"][-1] == "--rebase"
        rules_after_b = json.loads((rig.home / "approval_rules.json").read_text())["acme/race@main"]
        assert rules_after_b["methods"] == ["rebase"] and rules_after_b["seq"] >= 2

        # Release Process A (older unrestricted response): assert A stayed blocked until B finished,
        # observed release (ack), adopted B's authoritative --rebase, and kept disk caches intact.
        assert proc_a.poll() is None, "Process A exited before barrier release"
        release.write_text("go\n")
        out_a, err_a = proc_a.communicate(timeout=45)
        assert proc_a.returncode == 0, (out_a, err_a)
        assert ack.exists(), "fake gh child did not observe release barrier"
        nxt_a = json.loads(out_a)["rows"][0]["next"]
        assert nxt_a["cmd"][-1] == "--rebase" and "cached rules" not in nxt_a["action"], nxt_a
        proc_a = None

        rules_after_a = json.loads((rig.home / "approval_rules.json").read_text())["acme/race@main"]
        assert rules_after_a["methods"] == ["rebase"] and rules_after_a["seq"] == rules_after_b["seq"]
        mr_cached = json.loads((rig.home / "mr_cache.json").read_text())["mrs"]["github:acme/race#42"]["mr"]
        assert mr_cached["_merge_methods"] == ["rebase"]
        assert json.loads((rig.home / "last.json").read_text())["rows"][0]["next"]["cmd"][-1] == "--rebase"

        # Fail only rules on the next fresh scan: must keep --rebase with a cached-rules note (never --merge).
        set_spec(fail_rules=True)
        res_c = subprocess.run(ws_cmd, env=base_env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert res_c.returncode == 0, (res_c.stdout, res_c.stderr)
        nxt_c = json.loads(res_c.stdout)["rows"][0]["next"]
        assert nxt_c["cmd"][-1] == "--rebase" and "using cached rules" in nxt_c["action"], nxt_c

        # Lock/seq file deletion recovery: next fresh scan seeds above disk seq and adopts new squash policy.
        (rig.home / "approval_rules.lock").unlink(missing_ok=True)
        (rig.home / "approval_rules.seq").unlink(missing_ok=True)
        set_spec(fail_rules=False, rules=[{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}])
        res_d = subprocess.run(ws_cmd, env=base_env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert res_d.returncode == 0, (res_d.stdout, res_d.stderr)
        nxt_d = json.loads(res_d.stdout)["rows"][0]["next"]
        assert nxt_d["cmd"][-1] == "--squash" and "cached rules" not in nxt_d["action"], nxt_d
        rules_after_d = json.loads((rig.home / "approval_rules.json").read_text())["acme/race@main"]
        assert rules_after_d["methods"] == ["squash"] and rules_after_d["seq"] > rules_after_b["seq"]

        # Non-fresh scan reusing mr_cache.json sees --squash cleanly.
        res_e = subprocess.run([*scan_cmd, "--json"], env=base_env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert res_e.returncode == 0, (res_e.stdout, res_e.stderr)
        assert json.loads(res_e.stdout)["rows"][0]["next"]["cmd"][-1] == "--squash"
    finally:
        if proc_a is not None and proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5)
        shutil.rmtree(tmux_dir, ignore_errors=True)


def test_approval_rules_seq_and_mr_cache_stale_write_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Persisted policy sequence preserves stale restrictions against late older writes and MrCache skips stale saves."""
    cache_path = tmp_path / "state" / "approval_rules.json"
    ensure = lambda: cache_path.parent.mkdir(parents=True, exist_ok=True)
    key = "acme/edge@main"
    now = int(time.time())

    # seq_old starts first; seq_mid writes rebase; seq_fail fails (preserves rebase + seq_mid);
    # seq_old finishing late MUST NOT overwrite stale rebase; seq_mid2 (between seq_mid and seq_fail) CAN recover.
    seq_old = forge._next_policy_seq(cache_path, key, state_dir_fn=ensure)
    seq_mid = forge._next_policy_seq(cache_path, key, state_dir_fn=ensure)
    seq_mid2 = forge._next_policy_seq(cache_path, key, state_dir_fn=ensure)
    seq_fail = forge._next_policy_seq(cache_path, key, state_dir_fn=ensure)

    forge.save_approval_rules(cache_path, key, {"n": 0, "linear": False, "methods": ["rebase"], "at": now}, state_dir_fn=ensure, seq=seq_mid)
    preserved = forge._save_failed_policy(cache_path, key, now + 1, state_dir_fn=ensure, seq=seq_fail)
    assert preserved is not None and preserved["methods"] == ["rebase"] and preserved["stale"] is True
    assert json.loads(cache_path.read_text())[key]["seq"] == seq_mid

    # Late seq_old cannot overwrite stale rebase-only entry
    forge.save_approval_rules(cache_path, key, {"n": 0, "linear": False, "methods": None, "at": now + 2}, state_dir_fn=ensure, seq=seq_old)
    assert json.loads(cache_path.read_text())[key]["methods"] == ["rebase"]

    # Late failed read (seq_old) cannot falsely mark a newer fresh entry stale on disk
    forge.save_approval_rules(cache_path, key, {"n": 0, "linear": False, "methods": ["squash"], "at": now + 3}, state_dir_fn=ensure, seq=seq_mid2)
    disk_fresh = json.loads(cache_path.read_text())[key]
    assert disk_fresh["methods"] == ["squash"] and "stale" not in disk_fresh and disk_fresh["seq"] == seq_mid2
    late_fail = forge._save_failed_policy(cache_path, key, now + 4, state_dir_fn=ensure, seq=seq_old)
    assert late_fail is not None and late_fail["methods"] == ["squash"] and late_fail["stale"] is True
    assert "stale" not in json.loads(cache_path.read_text())[key]

    # Equal seq (e.g., duplicate reservation) is rejected by `<=` and adopts the authoritative disk entry
    eff_dup = forge.save_approval_rules(
        cache_path, key, {"n": 0, "linear": False, "methods": None, "at": now + 5}, state_dir_fn=ensure, seq=seq_mid2,
    )
    assert eff_dup["methods"] == ["squash"] and eff_dup["seq"] == seq_mid2
    assert json.loads(cache_path.read_text())[key]["methods"] == ["squash"]

    # Lock acquisition failure (symlinked .lock -> ELOOP) skips shared writes in BOTH approval_rules.json and mr_cache.json
    other_key = "acme/sibling@main"
    forge.save_approval_rules(cache_path, other_key, {"n": 1, "linear": True, "methods": ["rebase"], "at": now}, state_dir_fn=ensure)
    snap_before = cache_path.read_text()
    lock_path = cache_path.with_suffix(".lock")
    lock_path.unlink(missing_ok=True)
    lock_path.symlink_to(tmp_path / "nonexistent-target")
    try:
        assert forge._next_policy_seq(cache_path, key, state_dir_fn=ensure) == 0
        eff_nolock = forge.save_approval_rules(
            cache_path, key, {"n": 0, "linear": False, "methods": None, "at": now + 6}, state_dir_fn=ensure, seq=0,
        )
        assert eff_nolock["methods"] is None and eff_nolock.get("_unsequenced") is True
        forge.save_approval_rules(
            cache_path, key, {"n": 0, "linear": False, "methods": None, "at": now + 6}, state_dir_fn=ensure, seq=999,
        )
        fail_nolock = forge._save_failed_policy(cache_path, key, now + 7, state_dir_fn=ensure, seq=0)
        assert fail_nolock is not None and fail_nolock["methods"] == ["squash"] and fail_nolock["stale"] is True
        assert cache_path.read_text() == snap_before
    finally:
        lock_path.unlink(missing_ok=True)

    # Atomic .seq persistence failure preserves the existing reservation watermark across processes, and
    # transient OSError reading .seq returns 0 instead of resetting to 0
    seq_path = cache_path.with_suffix(".seq")
    prev_seq_text = seq_path.read_text().strip()
    orig_replace = os.replace
    with monkeypatch.context() as mp:
        def fail_seq_replace(src: Any, dst: Any) -> None:
            if Path(dst) == seq_path:
                raise OSError("ENOSPC")
            orig_replace(src, dst)

        mp.setattr(os, "replace", fail_seq_replace)
        assert forge._next_policy_seq(cache_path, key, state_dir_fn=ensure) == 0
    assert seq_path.read_text().strip() == prev_seq_text
    # Simulate a fresh process (empty in-memory _APPROVAL_RULES_SEQ): next seq must still be strictly above prev watermark
    forge._APPROVAL_RULES_SEQ.pop(str(cache_path), None)
    next_after_fail = forge._next_policy_seq(cache_path, key, state_dir_fn=ensure)
    assert next_after_fail == int(prev_seq_text) + 1
    orig_read = Path.read_text
    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("EACCES")) if self == seq_path else orig_read(self, *a, **kw))
        assert forge._next_policy_seq(cache_path, key, state_dir_fn=ensure) == 0
    # Oversized 5000-digit .seq file and 4300-digit JSON seq recover cleanly as corrupt (never raise ValueError)
    seq_path.write_text("9" * 5000 + "\n")
    assert forge._read_seq_file(seq_path) == 0
    forge._APPROVAL_RULES_SEQ.pop(str(cache_path), None)
    assert forge._next_policy_seq(cache_path, key, state_dir_fn=ensure) == seq_mid2 + 1
    huge_cache = tmp_path / "huge_state" / "approval_rules.json"
    huge_cache.parent.mkdir()
    huge_cache.write_text('{"acme/huge@main": {"n": 0, "linear": false, "methods": ["rebase"], "at": 1, "seq": ' + ("9" * 4300) + "}}")
    assert forge._entry_seq(forge.load_approval_rules(huge_cache)["acme/huge@main"]) == 0
    assert forge._next_policy_seq(huge_cache, "acme/huge@main", state_dir_fn=lambda: huge_cache.parent.mkdir(exist_ok=True)) == 1
    assert json.loads(cache_path.read_text())[key]["methods"] == ["squash"]
    assert json.loads(cache_path.read_text())[other_key]["methods"] == ["rebase"]

    # MrCache: aligned ordering, inverted scan-start vs policy-seq ordering, watermark preservation,
    # unsequenced lock-failed fetch, stale deletion, tombstones/pruning, and wall-clock rollback
    mr_state = tmp_path / "mr_state"
    fp = forge.mr_fingerprint({"updatedAt": "2026-01-02", "headRefOid": "sha1", "isDraft": False, "baseRefName": "main", "reviewDecision": "APPROVED"})
    mr_old = {
        "state": "opened", "target_branch": "main", "head_pipeline": {"status": "success"},
        "detailed_merge_status": "mergeable", "_merge_methods": ["merge", "rebase"], "_policy_seq": 1,
    }
    mr_new = {
        "state": "opened", "target_branch": "main", "head_pipeline": {"status": "success"},
        "detailed_merge_status": "mergeable", "_merge_methods": ["rebase"], "_policy_seq": 2,
    }
    mr_unseq = {
        "state": "opened", "target_branch": "main", "head_pipeline": {"status": "success"},
        "detailed_merge_status": "mergeable", "_merge_methods": ["merge", "squash", "rebase"],
        "_policy_seq": None, "_policy_unsequenced": True,
    }
    mr_no_seq = {
        "state": "opened", "target_branch": "main", "head_pipeline": {"status": "success"},
        "detailed_merge_status": "mergeable", "_merge_methods": ["merge", "squash", "rebase"], "_policy_seq": None,
    }
    # 1. Older scan (started_ns=100, seq=1) cannot overwrite or prune newer scan (started_ns=200, seq=2)
    c_old = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=100, clock_id="boot-x")
    c_new = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=200, clock_id="boot-x")
    c_new.put("github", "acme/app", 1, fp, mr_new)
    c_new.save(prune=False)
    c_old.put("github", "acme/app", 1, fp, mr_old)
    c_old.save(prune=False)
    assert json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]
    c_old_full = forge.MrCache(state=mr_state, config={}, full_scan=True, started_ns=150, clock_id="boot-x")
    c_old_full.save(prune=True)
    assert json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]

    # 2. Unsequenced fetch (lock/seq failure) with a newer started_ns cannot overwrite sequenced rebase-only entry
    c_unseq = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=220, clock_id="boot-x")
    c_unseq.put("github", "acme/app", 1, fp, mr_unseq)
    c_unseq.save(prune=False)
    assert json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]
    c_noseq = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=230, clock_id="boot-x")
    c_noseq.put("github", "acme/app", 1, fp, mr_no_seq)
    c_noseq.save(prune=False)
    assert json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]

    # 3. Inverted scan-start vs policy-seq: Scan A (started_ns=100, seq=2) replacing Scan B (started_ns=250, seq=1)
    #    preserves max started_ns=250 so a delayed deletion or prune at started_ns=150 cannot drop the winner
    inv_state = tmp_path / "mr_inv_state"
    c_b0 = forge.MrCache(state=inv_state, config={}, full_scan=False, started_ns=250, clock_id="boot-x")
    c_b0.put("github", "acme/app", 1, fp, mr_old)
    c_b0.save(prune=False)
    c_a = forge.MrCache(state=inv_state, config={}, full_scan=False, started_ns=100, clock_id="boot-x")
    c_a.put("github", "acme/app", 1, fp, mr_new)  # seq=2 beats seq=1 and preserves started_ns=250
    c_a.save(prune=False)
    inv_entry = json.loads((inv_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]
    assert inv_entry["mr"]["_merge_methods"] == ["rebase"] and inv_entry["started_ns"] == 250
    c_mid_del = forge.MrCache(state=inv_state, config={}, full_scan=False, started_ns=150, clock_id="boot-x")
    c_mid_del.put("github", "acme/app", 1, fp, {"state": "closed"})
    c_mid_del.save(prune=False)
    assert json.loads((inv_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]
    c_mid_prune = forge.MrCache(state=inv_state, config={}, full_scan=True, started_ns=150, clock_id="boot-x")
    c_mid_prune.save(prune=True)
    assert json.loads((inv_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]
    # Also in symmetric arrival order: (started_ns=100, seq=2) arrives FIRST, then (250, seq=1) loses ->
    # must still preserve max started_ns=250 so a delayed deletion/prune at 150 cannot drop the winner
    inv_sym_state = tmp_path / "mr_inv_sym_state"
    c_s1 = forge.MrCache(state=inv_sym_state, config={}, full_scan=False, started_ns=100, clock_id="boot-x")
    c_s1.put("github", "acme/app", 1, fp, mr_new)
    c_s1.save(prune=False)
    c_s2 = forge.MrCache(state=inv_sym_state, config={}, full_scan=False, started_ns=250, clock_id="boot-x")
    c_s2.put("github", "acme/app", 1, fp, mr_old)
    c_s2.save(prune=False)
    sym_entry = json.loads((inv_sym_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]
    assert sym_entry["mr"]["_merge_methods"] == ["rebase"] and sym_entry["started_ns"] == 250
    c_s_del = forge.MrCache(state=inv_sym_state, config={}, full_scan=False, started_ns=150, clock_id="boot-x")
    c_s_del.put("github", "acme/app", 1, fp, {"state": "closed"})
    c_s_del.save(prune=False)
    assert json.loads((inv_sym_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["rebase"]
    # Also in prune=True mode when (260, seq=1) loses to (100, seq=2)
    c_b_full = forge.MrCache(state=inv_state, config={}, full_scan=True, started_ns=260, clock_id="boot-x")
    c_b_full.put("github", "acme/app", 1, fp, mr_old)
    c_b_full.save(prune=True)
    inv_p_entry = json.loads((inv_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]
    assert inv_p_entry["mr"]["_merge_methods"] == ["rebase"] and inv_p_entry["started_ns"] == 260

    # 4. Stale deletion guard: older scan deleting key cannot remove a newer scan's entry
    c_old_del = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=120, clock_id="boot-x")
    c_old_del.put("github", "acme/app", 1, fp, {"state": "closed"})
    c_old_del.save(prune=False)
    assert "github:acme/app#1" in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]

    # 5. Newer deletion leaves monotonic tombstone (immune to wall-clock rollback): older scan (prune=False/True)
    #    cannot resurrect deleted key even if wall clock steps backward, while an even newer scan can write it again
    c_del = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=300, clock_id="boot-x")
    c_del.put("github", "acme/app", 1, fp, {"state": "closed"})
    c_del.save(prune=False)
    assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]
    with monkeypatch.context() as mp:
        mp.setattr(forge.time, "time", lambda: now - 3600)
        c_res_m = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=250, clock_id="boot-x")
        c_res_m.put("github", "acme/app", 1, fp, mr_new)
        c_res_m.save(prune=False)
        assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]
        c_res_p = forge.MrCache(state=mr_state, config={}, full_scan=True, started_ns=250, clock_id="boot-x")
        c_res_p.put("github", "acme/app", 1, fp, mr_new)
        c_res_p.save(prune=True)
        assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]
    c_fresh_after_del = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=350, clock_id="boot-x")
    c_fresh_after_del.put("github", "acme/app", 1, fp, mr_new)
    c_fresh_after_del.save(prune=False)
    assert "github:acme/app#1" in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]

    # 6. Newer full-scan prune records watermark: older scan (prune=False and prune=True) cannot resurrect pruned key
    c_prune = forge.MrCache(state=mr_state, config={}, full_scan=True, started_ns=400, clock_id="boot-x")
    c_prune.save(prune=True)
    assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]
    c_late_m = forge.MrCache(state=mr_state, config={}, full_scan=False, started_ns=360, clock_id="boot-x")
    c_late_m.put("github", "acme/app", 1, fp, mr_new)
    c_late_m.save(prune=False)
    assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]
    c_late_p = forge.MrCache(state=mr_state, config={}, full_scan=True, started_ns=360, clock_id="boot-x")
    c_late_p.put("github", "acme/app", 1, fp, mr_new)
    c_late_p.save(prune=True)
    assert "github:acme/app#1" not in json.loads((mr_state / forge.MR_CACHE).read_text())["mrs"]

    # 7. Unsequenced live renewal via _gh_renew_one serves renewed rebase-only MR in memory via get()
    #    without overwriting disk's sequenced cache entry in either prune=False or prune=True
    ren_state = tmp_path / "mr_ren_state"
    c_seed = forge.MrCache(state=ren_state, config={}, full_scan=False, started_ns=100, clock_id="boot-x")
    mr_seed = {
        "state": "opened", "target_branch": "main", "updated_at": "2026-01-02", "sha": "sha1",
        "head_pipeline": {"status": "success"}, "detailed_merge_status": "mergeable",
        "_discussions": [], "_seen": [0, []], "_merge_methods": ["merge", "squash", "rebase"], "_policy_seq": 2,
    }
    c_seed.put("github", "acme/app", 1, fp, mr_seed)
    c_seed.save(prune=False)
    live_p = {
        "state": "OPEN", "updatedAt": "2026-01-02", "headRefOid": "sha1", "isDraft": False,
        "url": "https://github.com/acme/app/pull/1", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "isInMergeQueue": False, "reviewDecision": "APPROVED", "baseRefName": "main",
        "baseRef": {"target": {"oid": "b1"}, "branchProtectionRule": {"requiredApprovingReviewCount": 0, "requiresLinearHistory": False}},
        "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []},
        "reviews": {"totalCount": 0}, "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
        "_repo": {"defaultBranchRef": {"name": "main"}, "viewerDefaultMergeMethod": "MERGE",
                  "mergeCommitAllowed": True, "squashMergeAllowed": True, "rebaseMergeAllowed": True},
        "_me": "alice",
    }
    gl_unseq = SimpleNamespace(
        _me=lambda: "alice",
        gh_branch_policy=lambda _p, _b: {"n": 0, "linear": False, "methods": ["rebase"], "at": now, "_unsequenced": True},
    )
    c_ren = forge.MrCache(state=ren_state, config={}, full_scan=False, started_ns=200, clock_id="boot-x")
    forge._gh_renew_one(c_ren, "acme/app", 1, fp, mr_seed, live_p, gl=gl_unseq)
    got_ren = c_ren.get("github", "acme/app", 1, fp)
    assert got_ren is not None and got_ren["_merge_methods"] == ["rebase"]
    c_ren.save(prune=False)
    assert json.loads((ren_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["merge", "squash", "rebase"]
    c_ren.save(prune=True)
    assert json.loads((ren_state / forge.MR_CACHE).read_text())["mrs"]["github:acme/app#1"]["mr"]["_merge_methods"] == ["merge", "squash", "rebase"]

    # 8. Transient OSError reading mr_cache.json aborts persistence in BOTH prune=False and prune=True
    #    across both forge.MrCache and greenlight.MrCache
    import greenlight

    mr_file = ren_state / forge.MR_CACHE
    before_mr = mr_file.read_text()
    c_err = forge.MrCache(state=ren_state, config={}, full_scan=True, started_ns=500, clock_id="boot-x")
    c_err.put("github", "acme/app", 1, fp, mr_new)
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "STATE", ren_state)
        gl_err = greenlight.MrCache(full_scan=True, started_ns=500, clock_id="boot-x")
        gl_err.put("github", "acme/app", 1, fp, mr_new)
        mp.setattr(Path, "read_text", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("EACCES")) if self == mr_file else orig_read(self, *a, **kw))
        c_err.save(prune=False)
        c_err.save(prune=True)
        gl_err.save(prune=False)
        gl_err.save(prune=True)
    assert mr_file.read_text() == before_mr

    # 9. Tombstone TTL expiry drops stale same-boot tombstones once ref_ns advances past _TOMBSTONE_TTL_NS
    exp_disk = {"tombstones": {"github:acme/app#1": {"clock_id": "boot-x", "started_ns": 100}}}
    assert "github:acme/app#1" in forge._load_tombstones(exp_disk, "boot-x", 100 + forge._TOMBSTONE_TTL_NS)
    assert forge._load_tombstones(exp_disk, "boot-x", 100 + forge._TOMBSTONE_TTL_NS + 1) == {}
