"""Unit and integration tests for scripts/affected_tests.py, run_py_tests.py --affected/--base/--files/--list,
run_js_tests.py --affected/--base/--files/--list, and mypy_ratchet.py --changed.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import affected_tests  # noqa: E402
import check_diff_quality  # noqa: E402
import mypy_ratchet  # noqa: E402
import run_js_tests  # noqa: E402
import run_py_tests  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def sample_repo(tmp_path: Path) -> Path:
    """Isolated synthetic git repo with scripts/, subpackages, app/, brand/, contracts/, and Python + JS tests/."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")

    # Core scripts & subpackages
    _write(repo, "scripts/_gl/__init__.py", "from . import paths\n")
    _write(repo, "scripts/_gl/paths.py", "def home() -> str:\n    return '/tmp'\n")
    _write(repo, "scripts/gl_core/__init__.py", "")
    _write(repo, "scripts/gl_core/forge.py", "from _gl.paths import home\n")
    _write(repo, "scripts/dash_rpc/__init__.py", "")
    _write(repo, "scripts/dash_rpc/sub/__init__.py", "")
    _write(repo, "scripts/dash_rpc/sub/deep.py", "from .. import leaf\n")
    _write(repo, "scripts/dash_rpc/leaf.py", "VAL = 1\n")
    _write(repo, "scripts/harnesses/__init__.py", "from . import codex\n")
    _write(repo, "scripts/harnesses/codex.py", "NAME = 'codex'\n")

    # Transitive chain: a -> b -> c -> d -> test_d
    _write(repo, "scripts/a.py", "X = 1\n")
    _write(repo, "scripts/b.py", "import a\n")
    _write(repo, "scripts/c.py", "from b import a\n")
    _write(repo, "scripts/d.py", "import c\n")

    # Lazy & dynamic imports + cyclic pair
    _write(repo, "scripts/lazy_target.py", "V = 1\n")
    _write(repo, "scripts/lazy_user.py", "def f():\n    import lazy_target\n    return lazy_target.V\n")
    _write(repo, "scripts/dyn_target.py", "V = 2\n")
    _write(repo, "scripts/dyn_user.py", "import importlib\nM = importlib.import_module('dyn_target')\n")
    _write(repo, "scripts/cyc1.py", "import cyc2\n")
    _write(repo, "scripts/cyc2.py", "import cyc1\n")

    # CLI scripts & non-test script mentioning another script in a string (must NOT create script->script CLI edge)
    _write(repo, "scripts/cli_lib.py", "MSG = 'ok'\n")
    _write(repo, "scripts/cli_tool.py", "import cli_lib\nprint(cli_lib.MSG)\n")
    _write(repo, "scripts/string_holder.py", "OTHER = 'scripts/cli_tool.py'\n")
    _write(repo, "scripts/orphan_named.py", "Z = 1\n")
    _write(repo, "app/kokoro.py", "def synth() -> int:\n    return 1\n")

    # Web/HTML/JS/brand/contract files
    _write(repo, "app/dashboard.html", "<!doctype html><html><body>dash</body></html>\n")
    _write(repo, "app/terminal.html", "<!doctype html><html><body>term</body></html>\n")
    _write(repo, "app/stage.html", "<!doctype html><html><body>stage</body></html>\n")
    _write(repo, "app/diff.js", "function renderDiff() { return 1; }\n")
    _write(repo, "app/web/shared/dom.js", "function h() { return null; }\n")
    _write(repo, "app/web/shared/drag.js", "function drag() { return null; }\n")
    _write(repo, "app/vendor/ghostty-web.js", "window.Ghostty = {};\n")
    _write(repo, "brand/DESIGN.md", "---\ntokens: {}\n---\n")

    # Python tests & helpers
    _write(
        repo,
        "tests/conftest.py",
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))\n",
    )
    _write(repo, "tests/helper_mod.py", "HELPER = 1\n")
    _write(repo, "tests/test_gl.py", "from gl_core import forge\ndef test_ok():\n    assert forge is not None\n")
    _write(repo, "tests/test_deep.py", "from dash_rpc.sub import deep\ndef test_ok():\n    assert deep is not None\n")
    _write(repo, "tests/test_harnesses.py", "import harnesses\ndef test_ok():\n    assert harnesses is not None\n")
    _write(repo, "tests/test_d.py", "import d\ndef test_ok():\n    assert d is not None\n")
    _write(repo, "tests/test_lazy.py", "import lazy_user\ndef test_ok():\n    assert lazy_user.f() == 1\n")
    _write(repo, "tests/test_lazy_inside.py", "def test_ok():\n    import lazy_target\n    assert lazy_target.V == 1\n")
    _write(repo, "tests/test_dyn.py", "import dyn_user\ndef test_ok():\n    assert dyn_user.M is not None\n")
    _write(repo, "tests/test_cyc.py", "import cyc1\ndef test_ok():\n    assert cyc1 is not None\n")
    _write(repo, "tests/test_helper_consumer.py", "import helper_mod\ndef test_ok():\n    assert helper_mod.HELPER == 1\n")
    _write(repo, "tests/test_base.py", "BASE = 1\ndef test_ok():\n    assert BASE == 1\n")
    _write(repo, "tests/test_child.py", "from test_base import BASE\ndef test_ok():\n    assert BASE == 1\n")
    _write(repo, "tests/test_cli_subproc.py", "import subprocess, sys\ndef test_ok():\n    cmd = [sys.executable, 'scripts/cli_tool.py']\n    assert cmd\n")
    _write(repo, "tests/test_cli_bare.py", "from pathlib import Path\ndef test_ok():\n    p = Path('scripts') / 'cli_tool.py'\n    assert p\n")
    _write(repo, "tests/test_cli_cmd.py", "def test_ok():\n    cmd = 'python3 cli_tool.py --flag'\n    assert cmd\n")
    _write(repo, "tests/test_cli_fstr.py", "def test_ok():\n    root = '/x'\n    cmd = f'python3 {root}/cli_tool.py --flag'\n    assert cmd\n")
    _write(repo, "tests/test_docstring_only.py", "\"\"\"Docs mentioning scripts/cli_tool.py only.\"\"\"\ndef test_ok():\n    assert True\n")
    _write(repo, "tests/test_string_holder.py", "import string_holder\ndef test_ok():\n    assert string_holder.OTHER\n")
    _write(repo, "tests/test_kokoro.py", "from pathlib import Path\ndef test_ok():\n    p = Path('app') / 'kokoro.py'\n    assert p\n")
    _write(repo, "tests/test_orphan_named.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_check_safety.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_asks.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_contracts.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_web_build.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_js_lint.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_tokens.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_make_typecheck.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_uitest_l1.py", "import a\ndef test_ui():\n    assert a.X == 1\n")
    _write(repo, "tests/test_uitest_unit.py", "import a\ndef test_unit():\n    assert a.X == 1\n")
    _write(repo, "tests/test_unrelated.py", "def test_fail():\n    assert False\n")

    # JS tests & helpers
    _write(repo, "tests/js_harness.cjs", "module.exports = { run: () => {} };\n")
    _write(repo, "tests/js_sub_helper.cjs", "const h = require('./js_harness.cjs'); module.exports = h;\n")
    _write(repo, "tests/test_dashboard.cjs", "const h = require('./js_harness.cjs'); // dashboard.html\n")
    _write(repo, "tests/test_terminal.cjs", "const h = require('./js_sub_helper.cjs'); // terminal.html app/vendor/ghostty-web.js\n")
    _write(repo, "tests/test_stage.cjs", "const h = require('./js_harness.cjs'); // stage.html\n")
    _write(repo, "tests/test_layout.cjs", "const h = require('./js_harness.cjs'); // dashboard.html terminal.html stage.html\n")
    _write(repo, "tests/test_standalone.cjs", "// no harness, no html\n")

    _write(repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\n")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feat")
    return repo


# ---- git diff & base ref resolution


def test_changed_files_tracks_committed_staged_unstaged_untracked_and_renames(sample_repo: Path) -> None:
    _write(sample_repo, "scripts/a.py", "X = 2\n")
    _git(sample_repo, "add", "scripts/a.py")
    _git(sample_repo, "commit", "-qm", "commit a")

    _write(sample_repo, "scripts/b.py", "import a\nY = 1\n")
    _git(sample_repo, "add", "scripts/b.py")

    _write(sample_repo, "scripts/c.py", "from b import a\nZ = 1\n")
    _write(sample_repo, "scripts/new_file.py", "N = 1\n")
    _git(sample_repo, "mv", "scripts/orphan_named.py", "scripts/orphan_moved.py")

    files, base, err = affected_tests.changed_files(sample_repo)
    assert err == "" and base == "origin/main" and files is not None
    assert {
        "scripts/a.py",
        "scripts/b.py",
        "scripts/c.py",
        "scripts/new_file.py",
        "scripts/orphan_named.py",
        "scripts/orphan_moved.py",
    } <= set(files)

    files_head, base_head, err_head = affected_tests.changed_files(sample_repo, base="HEAD")
    assert err_head == "" and base_head == "HEAD" and files_head is not None
    assert "scripts/a.py" not in files_head and "scripts/b.py" in files_head

    files_bad, base_bad, err_bad = affected_tests.changed_files(sample_repo, base="no-such-ref")
    assert files_bad is None and base_bad is None and "no-such-ref" in err_bad


def test_changed_files_fallback_on_non_git_dir_and_missing_default_refs(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    files, base, err = affected_tests.changed_files(plain)
    assert files is None and base is None and err

    repo = tmp_path / "other"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "trunk")
    _write(repo, "scripts/x.py", "X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    files2, _, err2 = affected_tests.changed_files(repo)
    assert files2 is None and "origin/main" in err2

    files3, base3, err3 = affected_tests.changed_files(repo, base="HEAD")
    assert err3 == "" and base3 == "HEAD" and files3 == []


# ---- Python AST graph: direct, transitive, subpackages, relative, lazy, dynamic, cyclic, deleted


def test_transitive_imports_subpackages_direct_mode_and_chain_formatting(sample_repo: Path) -> None:
    sel = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=False)
    assert not sel.fallback
    assert set(sel.tests) == {"tests/test_d.py", "tests/test_uitest_unit.py"}
    assert "4 hops" in sel.tests["tests/test_d.py"] and "scripts/a.py" in sel.tests["tests/test_d.py"]
    assert sel.tests["tests/test_uitest_unit.py"] == "imports scripts/a.py"

    # --direct stops at 1 hop: test_uitest_unit imports a directly, test_d is 4 hops away
    sel_direct = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], direct=True, use_cache=False)
    assert set(sel_direct.tests) == {"tests/test_uitest_unit.py"}

    sel_ui = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], include_ui=True, use_cache=False)
    assert "tests/test_uitest_l1.py" in sel_ui.tests

    sel_gl = affected_tests.select_affected_tests(sample_repo, changed=["scripts/_gl/paths.py"], use_cache=False)
    assert set(sel_gl.tests) == {"tests/test_check_safety.py", "tests/test_gl.py"}
    assert "scripts/gl_core/forge.py" in sel_gl.tests["tests/test_gl.py"]

    sel_init = affected_tests.select_affected_tests(sample_repo, changed=["scripts/_gl/__init__.py"], use_cache=False)
    assert set(sel_init.tests) == {"tests/test_check_safety.py", "tests/test_gl.py"}

    _write(sample_repo, "tests/test_gl_core.py", "def test_pure():\n    assert True\n")
    sel_gl_core = affected_tests.select_affected_tests(sample_repo, changed=["scripts/gl_core/new_mod.py"], use_cache=False)
    assert set(sel_gl_core.tests) == {"tests/test_check_safety.py", "tests/test_gl_core.py"}

    sel_rel = affected_tests.select_affected_tests(sample_repo, changed=["scripts/dash_rpc/leaf.py"], use_cache=False)
    assert list(sel_rel.tests) == ["tests/test_deep.py"]

    sel_h = affected_tests.select_affected_tests(sample_repo, changed=["scripts/harnesses/codex.py"], use_cache=False)
    assert list(sel_h.tests) == ["tests/test_harnesses.py"]


def test_lazy_dynamic_cyclic_helper_and_test_to_test_imports(sample_repo: Path) -> None:
    # Default mode skips function-body lazy imports in scripts (preventing hub SCC fanout)
    # while ALWAYS honoring function-body imports inside tests/.
    sel_default = affected_tests.select_affected_tests(sample_repo, changed=["scripts/lazy_target.py"], use_cache=False)
    assert list(sel_default.tests) == ["tests/test_lazy_inside.py"]

    # build_reverse_graph(include_lazy_scripts=True) sees script-level lazy imports (used by direct_importers).
    rev_lazy, _, _, _ = affected_tests.build_reverse_graph(sample_repo, use_cache=False, include_lazy_scripts=True)
    assert "scripts/lazy_user.py" in rev_lazy["scripts/lazy_target.py"]

    assert list(affected_tests.select_affected_tests(sample_repo, changed=["scripts/dyn_target.py"], use_cache=False).tests) == [
        "tests/test_dyn.py"
    ]
    assert list(affected_tests.select_affected_tests(sample_repo, changed=["scripts/cyc2.py"], use_cache=False).tests) == [
        "tests/test_cyc.py"
    ]
    assert list(affected_tests.select_affected_tests(sample_repo, changed=["tests/helper_mod.py"], use_cache=False).tests) == [
        "tests/test_helper_consumer.py"
    ]
    sel = affected_tests.select_affected_tests(sample_repo, changed=["tests/test_base.py"], use_cache=False)
    assert sel.tests == {
        "tests/test_base.py": "changed directly",
        "tests/test_child.py": "imports tests/test_base.py",
    }


def test_deleted_module_syntax_error_named_counterpart_and_non_script_rules(sample_repo: Path) -> None:
    (sample_repo / "scripts/harnesses/codex.py").unlink()
    sel = affected_tests.select_affected_tests(sample_repo, changed=["scripts/harnesses/codex.py"], use_cache=False)
    assert "tests/test_harnesses.py" in sel.tests

    _write(sample_repo, "scripts/lazy_target.py", "def broken(:\n")
    sel_syn = affected_tests.select_affected_tests(sample_repo, changed=["scripts/lazy_target.py"], use_cache=False)
    assert "tests/test_lazy_inside.py" in sel_syn.tests
    _write(sample_repo, "scripts/lazy_target.py", "V = 1\n")

    sel_named = affected_tests.select_affected_tests(
        sample_repo, changed=["scripts/orphan_named.py"], tested_by={"orphan_named": ("test_orphan_named.py",)}, use_cache=False
    )
    assert sel_named.tests == {"tests/test_orphan_named.py": "named counterpart for scripts/orphan_named.py"}

    # Non-script file rules (including per-page HTML contract suites)
    assert {"tests/test_check_safety.py", "tests/test_js_lint.py"} <= set(
        affected_tests.select_affected_tests(sample_repo, changed=["app/stage.html"], use_cache=False).tests
    )
    assert {"tests/test_asks.py", "tests/test_contracts.py", "tests/test_check_safety.py"} <= set(
        affected_tests.select_affected_tests(sample_repo, changed=["app/dashboard.html"], use_cache=False).tests
    )
    assert set(affected_tests.select_affected_tests(sample_repo, changed=["app/web/shared/dom.js"], use_cache=False).tests) == {
        "tests/test_js_lint.py",
        "tests/test_web_build.py",
    }
    assert set(affected_tests.select_affected_tests(sample_repo, changed=["brand/DESIGN.md"], use_cache=False).tests) == {
        "tests/test_check_safety.py",
        "tests/test_tokens.py",
    }
    assert "tests/test_make_typecheck.py" in affected_tests.select_affected_tests(
        sample_repo, changed=["Makefile"], use_cache=False
    ).tests

    # Unparseable unchanged file triggers fallback and is never cached as empty edges
    _write(sample_repo, "scripts/d.py", "def broken(:\n")
    sel_unparsed = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
    assert sel_unparsed.fallback and "scripts/d.py" in sel_unparsed.fallback_reason
    cpath = affected_tests._cache_path(sample_repo)
    cached_files = affected_tests._load_cache(cpath)
    assert "scripts/d.py" not in cached_files
    with contextlib.suppress(OSError):
        cpath.unlink()

    sel_doc = affected_tests.select_affected_tests(sample_repo, changed=["README.md"], use_cache=False)
    assert not sel_doc.fallback and sel_doc.tests == {}
    sel_empty = affected_tests.select_affected_tests(sample_repo, changed=[], use_cache=False)
    assert not sel_empty.fallback and sel_empty.tests == {}


def test_real_repo_mapping_tables_reference_existing_suites() -> None:
    real_tests = {p.name for p in (ROOT / "tests").glob("test_*.py")}
    for key, suites in affected_tests.TESTED_BY.items():
        for suite in suites:
            assert suite in real_tests, f"TESTED_BY[{key!r}] names missing suite {suite}"
    for pat, suites in affected_tests.PY_FILE_RULES:
        for suite in suites:
            assert suite in real_tests, f"PY_FILE_RULES[{pat!r}] names missing suite {suite}"


def test_cli_subprocess_references_and_docstring_exclusion(sample_repo: Path) -> None:
    sel = affected_tests.select_affected_tests(sample_repo, changed=["scripts/cli_lib.py"], use_cache=False)
    assert set(sel.tests) == {
        "tests/test_cli_bare.py",
        "tests/test_cli_cmd.py",
        "tests/test_cli_fstr.py",
        "tests/test_cli_subproc.py",
    }
    for why in sel.tests.values():
        assert why.startswith("cli-ref scripts/cli_tool.py <- imports scripts/cli_lib.py")
    assert "tests/test_docstring_only.py" not in sel.tests
    assert "tests/test_string_holder.py" not in sel.tests

    sel_k = affected_tests.select_affected_tests(sample_repo, changed=["app/kokoro.py"], use_cache=False)
    assert sel_k.tests == {"tests/test_kokoro.py": "cli-ref app/kokoro.py"}


# ---- JS affected selection


def test_select_affected_js_tests_pages_shared_modules_helpers_and_fallback(sample_repo: Path) -> None:
    # Python-only change -> 0 JS suites
    sel_py = affected_tests.select_affected_js_tests(sample_repo, changed=["scripts/a.py"])
    assert not sel_py.fallback and sel_py.tests == {}

    # Stage HTML edit -> only stage-loading JS suites (NOT dashboard-only or terminal-only!)
    sel_stage = affected_tests.select_affected_js_tests(sample_repo, changed=["app/stage.html"])
    assert set(sel_stage.tests) == {"tests/test_stage.cjs", "tests/test_layout.cjs"}

    # Shared module inlined only in terminal.html (app/web/shared/drag.js via web_build.BLOCKS)
    sel_drag = affected_tests.select_affected_js_tests(sample_repo, changed=["app/web/shared/drag.js"])
    assert set(sel_drag.tests) == {"tests/test_terminal.cjs", "tests/test_layout.cjs"}

    # Shared module inlined in dashboard.html + terminal.html (app/web/shared/dom.js)
    sel_dom = affected_tests.select_affected_js_tests(sample_repo, changed=["app/web/shared/dom.js"])
    assert set(sel_dom.tests) == {"tests/test_dashboard.cjs", "tests/test_terminal.cjs", "tests/test_layout.cjs"}

    # Vendor ghostty-web.js -> terminal & layout
    sel_vendor = affected_tests.select_affected_js_tests(sample_repo, changed=["app/vendor/ghostty-web.js"])
    assert set(sel_vendor.tests) == {"tests/test_terminal.cjs", "tests/test_layout.cjs"}

    # Direct require('./js_harness.cjs') AND recursive require('./js_sub_helper.cjs') -> all 4 harness users, not standalone
    sel_harness = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/js_harness.cjs"])
    assert set(sel_harness.tests) == {
        "tests/test_dashboard.cjs",
        "tests/test_terminal.cjs",
        "tests/test_stage.cjs",
        "tests/test_layout.cjs",
    }

    # Direct test edit
    sel_direct = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/test_standalone.cjs"])
    assert sel_direct.tests == {"tests/test_standalone.cjs": "changed directly"}

    # Design tokens -> layout suite
    sel_design = affected_tests.select_affected_js_tests(sample_repo, changed=["brand/DESIGN.md"])
    assert sel_design.tests == {"tests/test_layout.cjs": "changed brand/DESIGN.md"}

    # Runner change -> fallback
    sel_fb = affected_tests.select_affected_js_tests(sample_repo, changed=["scripts/run_js_tests.py"])
    assert sel_fb.fallback and "run_js_tests.py" in sel_fb.fallback_reason

    # Helper that loads stage.html on behalf of a test file
    _write(sample_repo, "tests/helpers/stage_loader.cjs", "module.exports = 'stage.html';\n")
    _write(sample_repo, "tests/test_via_helper.cjs", "const s = require('./helpers/stage_loader.cjs');\n")
    sel_via = affected_tests.select_affected_js_tests(sample_repo, changed=["app/stage.html"])
    assert "tests/test_via_helper.cjs" in sel_via.tests
    sel_sub_helper = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/helpers/stage_loader.cjs"])
    assert sel_sub_helper.tests == {"tests/test_via_helper.cjs": "requires tests/helpers/stage_loader.cjs"}

    # Deleting a required JS helper STILL selects every consumer suite
    (sample_repo / "tests/js_sub_helper.cjs").unlink()
    sel_del = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/js_sub_helper.cjs"])
    assert sel_del.tests == {"tests/test_terminal.cjs": "requires tests/js_sub_helper.cjs"}


# ---- fallback triggers & cache safety


@pytest.mark.parametrize("trigger", ["pyproject.toml", "scripts/run_py_tests.py", "scripts/affected_tests.py", "tests/conftest.py"])
def test_shared_config_and_runner_files_trigger_fallback(sample_repo: Path, trigger: str) -> None:
    sel = affected_tests.select_affected_tests(sample_repo, changed=[trigger, "scripts/a.py"], use_cache=False)
    assert sel.fallback and trigger in sel.fallback_reason and sel.tests == {}


def test_tests_dir_outside_root_falls_back_cleanly(sample_repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "external_tests"
    outside.mkdir()
    sel = affected_tests.select_affected_tests(sample_repo, tests_dir=outside, changed=["scripts/a.py"], use_cache=False)
    assert sel.fallback and "outside repo root" in sel.fallback_reason


def test_ast_cache_hit_invalidation_and_corrupt_recovery(sample_repo: Path) -> None:
    cpath = affected_tests._cache_path(sample_repo)
    assert f"py{sys.version_info[0]}{sys.version_info[1]}" in cpath.name
    with contextlib.suppress(OSError):
        cpath.unlink()
    try:
        sel1 = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert cpath.is_file() and (cpath.stat().st_mode & 0o777) == 0o600
        sel2 = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert sel2.tests == sel1.tests

        _write(sample_repo, "tests/test_orphan_named.py", "import a\ndef test_ok():\n    assert a.X == 1\n")
        sel3 = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert "tests/test_orphan_named.py" in sel3.tests

        # Malformed list element (unhashable dict) matching file digest is reparsed instead of crashing
        digest = hashlib.blake2b((sample_repo / "scripts/b.py").read_bytes(), digest_size=16).hexdigest()
        cpath.write_text(
            json.dumps({"v": affected_tests.CACHE_VERSION, "files": {"scripts/b.py": [digest, [{}], [{}], []]}}),
            encoding="utf-8",
        )
        sel_bad_elem = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert "tests/test_d.py" in sel_bad_elem.tests

        # Corrupt JSON is ignored gracefully
        cpath.write_text("{not-valid-json", encoding="utf-8")
        sel4 = affected_tests.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert "tests/test_orphan_named.py" in sel4.tests

        # Symlink at cache path is refused
        cpath.unlink()
        decoy = sample_repo / "decoy.json"
        decoy.write_text(json.dumps({"v": affected_tests.CACHE_VERSION, "files": {"x": []}}), encoding="utf-8")
        cpath.symlink_to(decoy)
        assert affected_tests._load_cache(cpath) == {}
        cpath.unlink()

        # Planted FIFO at cache path does not hang (verified in a bounded subprocess so regressions fail instead of hanging)
        os.mkfifo(cpath)
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import pathlib, sys; sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
                f"import affected_tests; assert affected_tests._load_cache(pathlib.Path({str(cpath)!r})) == {{}}",
            ],
            timeout=5,
            check=False,
        )
        assert probe.returncode == 0
    finally:
        with contextlib.suppress(OSError):
            cpath.unlink()


def test_ast_cache_same_size_preserved_mtime_and_unwritable_tempdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    repo = tmp_path / "warm_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(
        repo,
        "tests/conftest.py",
        "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'scripts'))\n",
    )
    _write(repo, "scripts/leaf.py", "VALUE = 1\n")
    _write(repo, "scripts/leef.py", "VALUE = 1\n")
    consumer = _write(repo, "tests/test_consumer.py", "import leef\ndef test_v():\n    assert leef.VALUE == 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    cpath = affected_tests._cache_path(repo)
    with contextlib.suppress(OSError):
        cpath.unlink()
    try:
        # Warm cache while test_consumer imports leef (not leaf)
        warm0 = affected_tests.select_affected_tests(repo, changed=["scripts/leaf.py"], use_cache=True)
        assert warm0.tests == {} and cpath.is_file()

        # Same-size replacement preserving exact mtime/atime, then commit as main
        st_before = consumer.stat()
        consumer.write_text("import leaf\ndef test_v():\n    assert leaf.VALUE == 1\n", encoding="utf-8")
        os.utime(consumer, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        st_after = consumer.stat()
        assert st_after.st_size == st_before.st_size and st_after.st_mtime_ns == st_before.st_mtime_ns
        _git(repo, "add", "tests/test_consumer.py")
        _git(repo, "commit", "-qm", "switch to leaf")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        # Now change only scripts/leaf.py so test_consumer fails on the assertion
        _write(repo, "scripts/leaf.py", "VALUE = 2\n")
        warm = affected_tests.select_affected_tests(repo, use_cache=True)
        cold = affected_tests.select_affected_tests(repo, use_cache=False)
        assert warm.tests == cold.tests
        assert list(warm.tests) == ["tests/test_consumer.py"]

        # Real run_py_tests --affected with the warm cache must run and fail test_consumer.py's assertion
        monkeypatch.setattr(run_py_tests, "ROOT", repo)
        monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
        assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", str(repo / "tests")]) == 1
        cap = capsys.readouterr()
        combined = cap.out + cap.err
        assert "AssertionError" in combined or "assert 2 == 1" in combined
        assert "ModuleNotFoundError" not in combined

        # All tempfile probes failing (e.g. ENOSPC) must proceed without the optional cache instead of raising
        def _no_tempdir() -> str:
            raise FileNotFoundError(2, "No usable temporary directory found")

        monkeypatch.setattr(affected_tests.tempfile, "gettempdir", _no_tempdir)
        no_tmp = affected_tests.select_affected_tests(repo, changed=["scripts/leaf.py"], use_cache=True)
        assert not no_tmp.fallback and list(no_tmp.tests) == ["tests/test_consumer.py"]
    finally:
        with contextlib.suppress(OSError):
            cpath.unlink()


def test_affected_tests_cli_json_and_explain(sample_repo: Path, capsys) -> None:
    rc = affected_tests.main(["--root", str(sample_repo), "--files", "app/stage.html", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert "tests/test_check_safety.py" in data["py"]["tests"]
    assert set(data["js"]["tests"]) == {"tests/test_stage.cjs", "tests/test_layout.cjs"}

    # --kind filters JSON output as well as plain output
    assert affected_tests.main(["--root", str(sample_repo), "--files", "app/stage.html", "--kind", "py", "--json"]) == 0
    py_only = json.loads(capsys.readouterr().out)
    assert "py" in py_only and "js" not in py_only

    rc2 = affected_tests.main(["--root", str(sample_repo), "--files", "app/stage.html", "--kind", "js", "--explain"])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "tests/test_stage.cjs  <- loads app/stage.html" in out2
    assert "test_check_safety.py" not in out2


# ---- end-to-end run_py_tests.py --affected / --base / --files / --list


def test_run_py_tests_affected_files_list_and_execution(sample_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(run_py_tests, "ROOT", sample_repo)
    tests_dir = str(sample_repo / "tests")

    assert run_py_tests.main(["--affected", "--tests-dir", tests_dir]) == 0
    assert "0 affected Python test suite(s)" in capsys.readouterr().out

    # Explicit --files + --list (dry-run without modifying repo)
    assert run_py_tests.main(["--affected", "--files", "scripts/harnesses/codex.py", "--list", "--tests-dir", tests_dir]) == 0
    listed_files = capsys.readouterr().out
    assert "affected: 1 suite(s) selected" in listed_files and "tests/test_harnesses.py" in listed_files

    # Edit scripts/harnesses/codex.py -> only tests/test_harnesses.py runs (and passes!)
    _write(sample_repo, "scripts/harnesses/codex.py", "NAME = 'codex-v2'\n")
    assert run_py_tests.main(["--list-affected", "--tests-dir", tests_dir]) == 0
    listed = capsys.readouterr().out
    assert "affected: 1 suite(s) selected" in listed
    assert "tests/test_harnesses.py  <- imports scripts/harnesses/__init__.py <- imports scripts/harnesses/codex.py" in listed

    assert run_py_tests.main(["--affected", "-x", "--jobs", "1", "--tests-dir", tests_dir]) == 0
    out = capsys.readouterr().out
    assert "affected: running 1 suite(s)" in out and "1 pytest suite(s) passed" in out

    # Standalone --list lists all suites without running them
    assert run_py_tests.main(["--list", "--tests-dir", tests_dir]) == 0
    all_out = capsys.readouterr().out
    assert "tests/test_unrelated.py" in all_out and "total:" in all_out

    # Breaking test_harnesses.py makes --affected fail
    _write(sample_repo, "tests/test_harnesses.py", "import harnesses\ndef test_ok():\n    assert harnesses.codex.NAME == 'wrong'\n")
    assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 1
    assert "FAILED 1 test suite(s)" in capsys.readouterr().err

    # CLI validation errors
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed", "--affected", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed", "--base", "HEAD~1", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed", "--list", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--files", "scripts/a.py", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--base", "main", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["-x", "--tests-dir", tests_dir])


def test_run_py_tests_affected_fallback_and_unqueued_lock(sample_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(run_py_tests, "ROOT", sample_repo)
    tests_dir = str(sample_repo / "tests")

    _write(sample_repo, "scripts/harnesses/codex.py", "NAME = 'codex-v3'\n")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    lock_file = tmp_path / "run.lock"
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(lock_file))
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_SLOTS", "1")
    real_try = run_py_tests._try_acquire_any_slot
    with lock_file.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(run_py_tests, "_try_acquire_any_slot", lambda *_a, **_k: pytest.fail("queued"))
        assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 0

    # --affected --include-ui MUST retain host_test_lock (never bypass serialization for UI suites)
    lock_attempts: list[int] = []

    def spy_try(*a, **k):
        lock_attempts.append(1)
        return real_try(*a, **k)

    monkeypatch.setattr(run_py_tests, "_try_acquire_any_slot", spy_try)
    assert run_py_tests.main(["--affected", "--include-ui", "--files", "scripts/harnesses/codex.py", "--jobs", "1", "--tests-dir", tests_dir]) == 0
    assert lock_attempts == [1]

    # AFFECTED_UNQUEUED_MAX boundary: at the limit (1 <= 1) stays unqueued; above the limit (2 > 1) acquires host_test_lock
    monkeypatch.setattr(run_py_tests, "AFFECTED_UNQUEUED_MAX", 1)
    lock_attempts.clear()
    assert run_py_tests.main(["--affected", "--files", "scripts/harnesses/codex.py", "--jobs", "1", "--tests-dir", tests_dir]) == 0
    assert lock_attempts == []
    assert run_py_tests.main(["--affected", "--files", "scripts/a.py", "--jobs", "1", "--tests-dir", tests_dir]) == 0
    assert lock_attempts == [1]

    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
    _write(sample_repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\n# edit\n")
    assert run_py_tests.main(["--list-affected", "--tests-dir", tests_dir]) == 0
    list_out = capsys.readouterr().out
    assert "fallback to full suite" in list_out and "pyproject.toml" in list_out and "tests/test_unrelated.py" in list_out

    assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 1
    captured = capsys.readouterr()
    assert "falling back to full suite" in captured.err
    assert "FAILED 1 test suite(s)" in captured.err
    assert "test_unrelated.py" in captured.out


# ---- end-to-end run_js_tests.py --affected / --base / --files / --list


def test_run_js_tests_affected_files_list_and_sharding(sample_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(run_js_tests, "ROOT", sample_repo)
    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
    tests_dir = str(sample_repo / "tests")

    log = tmp_path / "node.log"
    node = tmp_path / "node"
    node.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(f\"{pathlib.Path(sys.argv[1]).name}|{os.environ.get('SHARD', '-')}\\n\")\n",
        encoding="utf-8",
    )
    node.chmod(0o755)

    # Python-only change -> 0 JS suites, node is never invoked
    assert run_js_tests.main(["--affected", "--files", "scripts/a.py", "--node", str(node), "--tests-dir", tests_dir]) == 0
    assert "0 affected page test file(s)" in capsys.readouterr().out
    assert not log.exists()

    # --affected --list prints selected suites and reasons without running node
    assert run_js_tests.main(["--affected", "--files", "app/stage.html", "--list", "--node", str(node), "--tests-dir", tests_dir]) == 0
    list_out = capsys.readouterr().out
    assert "affected: 2 page test file(s) selected" in list_out
    assert "tests/test_stage.cjs" in list_out and "tests/test_layout.cjs" in list_out
    assert not log.exists()

    # Running --affected on app/stage.html runs ONLY test_stage.cjs and test_layout.cjs
    assert run_js_tests.main(["--affected", "--files", "app/stage.html", "--jobs", "2", "--node", str(node), "--tests-dir", tests_dir]) == 0
    ran = set(log.read_text(encoding="utf-8").splitlines())
    assert ran == {"test_stage.cjs|-", "test_layout.cjs|-"}

    # Running --affected on app/dashboard.html shards test_dashboard.cjs (3 shards) + test_layout.cjs
    log.unlink()
    _write(sample_repo, "app/dashboard.html", "<!doctype html><html><body>dash-v2</body></html>\n")
    assert run_js_tests.main(["--affected", "--jobs", "2", "--node", str(node), "--tests-dir", tests_dir]) == 0
    ran_dash = set(log.read_text(encoding="utf-8").splitlines())
    assert ran_dash == {
        "test_dashboard.cjs|0/3",
        "test_dashboard.cjs|1/3",
        "test_dashboard.cjs|2/3",
        "test_layout.cjs|-",
    }

    # Standalone --list lists all JS page suites without running node
    log.unlink()
    assert run_js_tests.main(["--list", "--node", str(node), "--tests-dir", tests_dir]) == 0
    standalone_list = capsys.readouterr().out
    assert "tests/test_standalone.cjs" in standalone_list and "total: 5 page test file(s)" in standalone_list
    assert not log.exists()

    # Fallback (--files scripts/run_js_tests.py) lists fallback under --list and runs all suites under --affected
    assert run_js_tests.main(["--affected", "--files", "scripts/run_js_tests.py", "--list", "--node", str(node), "--tests-dir", tests_dir]) == 0
    fb_list = capsys.readouterr().out
    assert "fallback to full page suite" in fb_list and "tests/test_standalone.cjs" in fb_list

    assert run_js_tests.main(["--affected", "--files", "scripts/run_js_tests.py", "--jobs", "2", "--node", str(node), "--tests-dir", tests_dir]) == 0
    fb_cap = capsys.readouterr()
    assert "falling back to full page suite" in fb_cap.err
    assert "test_standalone.cjs|-" in log.read_text(encoding="utf-8")

    # --files / --base without --affected errors
    with pytest.raises(SystemExit, match="2"):
        run_js_tests.main(["--files", "app/stage.html", "--tests-dir", tests_dir])
    with pytest.raises(SystemExit, match="2"):
        run_js_tests.main(["--base", "main", "--tests-dir", tests_dir])


# ---- mypy_ratchet.py --changed & direct_importers


def test_direct_importers_includes_lazy_importers_and_excludes_tests(sample_repo: Path) -> None:
    importers = affected_tests.direct_importers(sample_repo, ["scripts/a.py"], use_cache=False)
    assert importers == {"scripts/b.py"}
    lazy_importers = affected_tests.direct_importers(sample_repo, ["scripts/lazy_target.py"], use_cache=False)
    assert lazy_importers == {"scripts/lazy_user.py"}
    assert affected_tests.direct_importers(sample_repo, ["README.md"], use_cache=False) == set()


@pytest.mark.skipif(check_diff_quality._mypy_cmd(ROOT, ["scripts"]) is None, reason="mypy unavailable")
def test_mypy_ratchet_changed_checks_changed_and_direct_importers_and_falls_back(tmp_path: Path) -> None:
    repo = tmp_path / "mypy_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\ncheck_untyped_defs = true\n")
    _write(repo, "app/kokoro.py", "def k() -> int:\n    return 1\n")
    _write(repo, "scripts/lib.py", "def val() -> int:\n    return 1\n")
    _write(repo, "scripts/caller.py", "import lib\ndef use() -> int:\n    return lib.val()\n")
    _write(repo, "scripts/unrelated_broken.py", 'def bad() -> int:\n    return "oops"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def run_ratchet(*args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mypy_ratchet.main(list(args), root=repo)
        return rc, out.getvalue(), err.getvalue()

    rc, out, err = run_ratchet("--changed")
    assert rc == 0 and "no changed Python targets" in out and err == ""

    _write(repo, "scripts/lib.py", "def val() -> str:\n    return 'x'\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 1 and "scripts/caller.py" in err and "scripts/unrelated_broken.py" not in err

    _write(repo, "scripts/caller.py", "import lib\ndef use() -> str:\n    return lib.val()  # updated\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 0 and "mypy --changed passed (0 errors in 2 file(s))" in out

    # Explicit --files mode checks target + direct importer without git diff
    rc, out, err = run_ratchet("--changed", "--files", "scripts/lib.py")
    assert rc == 0 and "mypy --changed passed (0 errors in 2 file(s))" in out

    # --base or --files without --changed errors
    with pytest.raises(SystemExit, match="2"):
        mypy_ratchet.main(["--base", "main"], root=repo)
    with pytest.raises(SystemExit, match="2"):
        mypy_ratchet.main(["--files", "scripts/lib.py"], root=repo)

    _write(repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\ncheck_untyped_defs = true\n# bump\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 1 and "falling back to full mypy check" in err and "scripts/unrelated_broken.py" in err

    plain = tmp_path / "plain_mypy"
    _write(plain, "scripts/ok.py", "def f() -> int:\n    return 1\n")
    _write(plain, "app/kokoro.py", "def k() -> int:\n    return 1\n")
    out_s, err_s = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
        rc_plain = mypy_ratchet.main(["--changed"], root=plain)
    assert rc_plain == 0 and "falling back to full mypy check" in err_s.getvalue()


def test_normalize_paths_collapses_embedded_dots_parent_and_repeated_slashes(sample_repo: Path, tmp_path: Path) -> None:
    repo_name = sample_repo.name
    # Symlink to a repo file and symlinked parent directory with `..` traversal
    link_file = sample_repo / "scripts" / "runner_alias.py"
    link_file.symlink_to(sample_repo / "scripts" / "run_py_tests.py")
    dir_link = tmp_path / "repo_dir_link"
    dir_link.symlink_to(sample_repo / "scripts")
    raw = [
        "tests/./test_d.py",
        "tests/../tests/test_d.py",
        "tests//test_d.py",
        "././tests/./test_d.py",
        "tests/../scripts/a.py",
        r"tests\..\scripts\b.py",
        "tests/../pyproject.toml",
        f"{sample_repo}/tests/./test_stage.cjs",
        f"//{sample_repo.as_posix().lstrip('/')}/scripts//c.py",
        f"../{repo_name}/scripts/./d.py",
        str(link_file),
        f"{dir_link}/../pyproject.toml",
        "../repo_dir_link/../pyproject.toml",
        "../outside/other.py",
        ".",
        "./",
        "tests/..",
        "",
    ]
    assert affected_tests.normalize_paths(raw, sample_repo) == [
        "tests/test_d.py",
        "scripts/a.py",
        "scripts/b.py",
        "pyproject.toml",
        "tests/test_stage.cjs",
        "scripts/c.py",
        "scripts/d.py",
        "scripts/run_py_tests.py",
        "../outside/other.py",
    ]
    # Symlinked absolute fallback trigger still fires full-suite fallback
    sel_link = affected_tests.select_affected_tests(sample_repo, changed=[str(link_file)], use_cache=False)
    assert sel_link.fallback and "scripts/run_py_tests.py" in sel_link.fallback_reason
    sel_dir_link = affected_tests.select_affected_tests(
        sample_repo, changed=[f"{dir_link}/../pyproject.toml"], use_cache=False
    )
    assert sel_dir_link.fallback and "pyproject.toml" in sel_dir_link.fallback_reason
    sel_rel_link = affected_tests.select_affected_tests(
        sample_repo, changed=["../repo_dir_link/../pyproject.toml"], use_cache=False
    )
    assert sel_rel_link.fallback and "pyproject.toml" in sel_rel_link.fallback_reason

    # Relative `..` traversal onto a symlinked fallback file preserves the final filename
    _write(sample_repo, "config.toml", "[tool.mypy]\npython_version = '3.12'\n")
    (sample_repo / "pyproject.toml").unlink()
    (sample_repo / "pyproject.toml").symlink_to("config.toml")
    assert affected_tests.normalize_paths(["tests/../pyproject.toml"], sample_repo) == ["pyproject.toml"]
    sel_sym_fb = affected_tests.select_affected_tests(sample_repo, changed=["tests/../pyproject.toml"], use_cache=False)
    assert sel_sym_fb.fallback and "pyproject.toml" in sel_sym_fb.fallback_reason

    # Relative `..` traversal preserves symlinked directories AFTER the last `..` and survives symlink loops
    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / "tests").mkdir()
    (sym_repo / "tools").mkdir()
    _write(sym_repo, "tools/run_py_tests.py", "")
    (sym_repo / "scripts").symlink_to("tools")
    (sym_repo / "loop").symlink_to("loop")
    assert affected_tests.normalize_paths(["tests/../scripts/run_py_tests.py"], sym_repo) == ["scripts/run_py_tests.py"]
    sel_dir_after = affected_tests.select_affected_tests(
        sym_repo, changed=["tests/../scripts/run_py_tests.py"], use_cache=False
    )
    assert sel_dir_after.fallback and "scripts/run_py_tests.py" in sel_dir_after.fallback_reason
    assert affected_tests.normalize_paths(["loop/../pyproject.toml"], sym_repo) == ["pyproject.toml"]


def test_cli_path_aliases_in_affected_runners_and_mypy_ratchet(
    sample_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _write(sample_repo, "tests/test_probeadded.py", "def test_probe():\n    assert False\n")
    tests_dir = str(sample_repo / "tests")
    monkeypatch.setattr(run_py_tests, "ROOT", sample_repo)
    monkeypatch.setattr(run_js_tests, "ROOT", sample_repo)
    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")

    # run_py_tests.py --affected must execute and fail on all equivalent spellings of a failing test
    for alias in (
        "tests/test_probeadded.py",
        "tests/./test_probeadded.py",
        "tests/../tests/test_probeadded.py",
        "tests//test_probeadded.py",
    ):
        assert run_py_tests.main(["--affected", "--files", alias, "--jobs", "1", "--tests-dir", tests_dir]) == 1
        err = capsys.readouterr().err
        assert "FAILED 1 test suite(s)" in err

    # Fallback triggers must still fire under alias spellings for Python tests
    for fb_alias in ("tests/../pyproject.toml", "scripts/./run_py_tests.py", "tests/../scripts//affected_tests.py"):
        assert run_py_tests.main(["--affected", "--list", "--files", fb_alias, "--tests-dir", tests_dir]) == 0
        out = capsys.readouterr().out
        assert "fallback to full suite" in out

    # run_js_tests.py --affected --list must match JS test files and fallback triggers under alias spellings
    for js_alias in ("tests/test_stage.cjs", "tests/./test_stage.cjs", "tests/../tests/test_stage.cjs", "tests//test_stage.cjs"):
        assert run_js_tests.main(["--affected", "--list", "--files", js_alias, "--tests-dir", tests_dir]) == 0
        out = capsys.readouterr().out
        assert "affected: 1 page test file(s) selected" in out and "tests/test_stage.cjs" in out

    for js_fb in ("scripts/./run_js_tests.py", "tests/../scripts/run_js_tests.py"):
        assert run_js_tests.main(["--affected", "--list", "--files", js_fb, "--tests-dir", tests_dir]) == 0
        out = capsys.readouterr().out
        assert "fallback to full page suite" in out

    # mypy_ratchet.select_changed_targets must normalize alias paths for both target selection and fallback triggers
    targets_canon, note_canon = mypy_ratchet.select_changed_targets(sample_repo, files=["scripts/a.py"])
    for py_alias in ("scripts/./a.py", "tests/../scripts/a.py", "scripts//a.py"):
        targets_alias, note_alias = mypy_ratchet.select_changed_targets(sample_repo, files=[py_alias])
        assert targets_alias == targets_canon == ("scripts/a.py", "scripts/b.py")
        assert note_alias is None and note_canon is None

    fb_targets, fb_note = mypy_ratchet.select_changed_targets(sample_repo, files=["tests/../pyproject.toml"])
    assert fb_targets == mypy_ratchet.TARGETS and fb_note is not None and "pyproject.toml" in fb_note

    # Real mypy_ratchet.py --changed CLI check against the real repo when mypy is installed
    if check_diff_quality._mypy_cmd(ROOT, ["scripts/icons.py"]) is not None:
        out_m, err_m = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_m), contextlib.redirect_stderr(err_m):
            rc_m = mypy_ratchet.main(["--changed", "--files", "tests/../scripts/icons.py"], root=ROOT)
        assert rc_m == 0 and "mypy --changed passed (0 errors in" in out_m.getvalue() and err_m.getvalue() == ""


def test_js_require_whitespace_directory_package_and_failing_consumers(
    sample_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # Whitespace/newline before `(`, static template literal, require.resolve with nested require,
    # dotted stem, directory index.js (with sibling .cjs that Node ignores), and package.json main
    _write(sample_repo, "tests/verify_harness.cjs", "module.exports = require('./js_harness.cjs');\n")
    _write(sample_repo, "tests/test_js_harness.cjs", 'const h = require ("./verify_harness.cjs");\nh.run();\n')
    _write(sample_repo, "tests/newline_helper.cjs", "module.exports = { v: 1 };\n")
    _write(sample_repo, "tests/tpl_helper.cjs", "module.exports = { v: 2 };\n")
    _write(sample_repo, "tests/resolved_helper.cjs", "module.exports = { v: 3 };\n")
    _write(sample_repo, "tests/nested_paths.js", "module.exports = [];\n")
    _write(sample_repo, "tests/dotted.v1.js", "module.exports = { v: 4 };\n")
    _write(sample_repo, "tests/probe_lib.cjs", "throw new Error('node must not implicitly load .cjs');\n")
    _write(sample_repo, "tests/probe_lib/index.js", "module.exports = { ok: () => true };\n")
    _write(sample_repo, "tests/pkg_lib/package.json", '{"main": "./entry.cjs"}\n')
    _write(sample_repo, "tests/pkg_lib/entry.cjs", "module.exports = { ok: () => true };\n")
    _write(
        sample_repo,
        "tests/test_require_forms.cjs",
        'const a = require\n("./newline_helper.cjs");\n'
        "const b = require(`./tpl_helper.cjs`);\n"
        'const c = require.resolve("./resolved_helper.cjs");\n'
        'const c2 = require.resolve("fs", { paths: require("./nested_paths.js") });\n'
        'const d = require("./dotted.v1");\n'
        'const e = require("./probe_lib/");\n'
        'const f = require("./pkg_lib");\n'
        "if (!a || !b || !c || !c2 || !d || !e || !f.ok()) throw new Error('missing');\n",
    )
    _write(sample_repo, "tests/test_probe_lib.cjs", 'const lib = require("./probe_lib");\nlib.ok();\n')
    # Package.json with escaping main and symlinked index/package.json must never read files outside the checkout
    outside_secret = tmp_path / "outside_secret.js"
    outside_secret.write_text('require("./never_read.js");\n', encoding="utf-8")
    outside_pkg = tmp_path / "outside_pkg.json"
    outside_pkg.write_text(json.dumps({"main": str(outside_secret)}) + "\n", encoding="utf-8")
    _write(sample_repo, "tests/escape_pkg/package.json", json.dumps({"main": str(outside_secret)}) + "\n")
    (sample_repo / "tests/symlink_escape").mkdir(parents=True, exist_ok=True)
    (sample_repo / "tests/symlink_escape/package.json").symlink_to(outside_pkg)
    (sample_repo / "tests/symlink_escape/index.js").symlink_to(outside_secret)
    _write(sample_repo, "tests/test_escape_pkg.cjs", '// require("./escape_pkg"); require("./symlink_escape");\n')
    # Double-extension foo.js.js, package main with trailing slash ("./lib/"), leading-space main,
    # symlinked dir alias beside alias.js, deeply nested package.json, JSON asset ref, and deleted probe.js/index.js
    _write(sample_repo, "tests/double.js.js", "module.exports = { ok: true };\n")
    _write(sample_repo, "tests/slash_pkg/package.json", '{"main": "./lib/"}\n')
    _write(sample_repo, "tests/slash_pkg/lib.js", "module.exports = { ok: true };\n")
    _write(sample_repo, "tests/slash_pkg/lib/index.js", "throw new Error('node loads lib.js before lib/index.js');\n")
    _write(sample_repo, "tests/space_pkg/package.json", '{"main": " entry.js"}\n')
    _write(sample_repo, "tests/space_pkg/ entry.js", "module.exports = { ok: true };\n")
    _write(sample_repo, "tests/deep_pkg/package.json", "[" * 2000 + "]" * 2000)
    _write(sample_repo, "tests/deep_pkg/index.js", "module.exports = { ok: true };\n")
    _write(sample_repo, "tests/target_dir/index.js", "throw new Error('node loads alias.js before target_dir');\n")
    (sample_repo / "tests/alias_dir").symlink_to("target_dir")
    _write(sample_repo, "tests/alias_dir.js", "module.exports = { ok: true };\n")
    _write(sample_repo, "tests/pages_ref.json", '{"page": "stage.html"}\n')
    _write(sample_repo, "tests/probe.js/index.js", "module.exports = { ok: true };\n")
    # Symlinked package.json inside repo, extensionless package main, and overlong (>255 byte) specifier
    _write(sample_repo, "tests/shared_manifest.json", '{"main": "entry"}\n')
    _write(sample_repo, "tests/extless_pkg/entry", "module.exports = { ok: true };\n")
    (sample_repo / "tests/extless_pkg/package.json").symlink_to("../shared_manifest.json")
    _write(
        sample_repo,
        "tests/test_cjs_edge.cjs",
        'require("./double.js");\n'
        'require("./slash_pkg");\n'
        'require("./space_pkg");\n'
        'require("./alias_dir");\n'
        'require("./pages_ref.json");\n'
        'require("./extless_pkg");\n'
        'require("./probe.js");\n',
    )
    _write(sample_repo, "tests/test_deep_pkg.cjs", f'// require("./deep_pkg"); require("./{"a" * 253}");\n')
    _git(sample_repo, "add", "-A")
    _git(sample_repo, "commit", "-qm", "add commonjs require fixtures")

    # Each local helper form selects its exact consumer(s) and never the unrelated standalone suite
    sel_space = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/verify_harness.cjs"])
    assert sel_space.tests == {"tests/test_js_harness.cjs": "requires tests/verify_harness.cjs"}

    sel_trans = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/js_harness.cjs"])
    assert "tests/test_js_harness.cjs" in sel_trans.tests
    assert "tests/test_standalone.cjs" not in sel_trans.tests

    for helper in (
        "tests/newline_helper.cjs",
        "tests/tpl_helper.cjs",
        "tests/resolved_helper.cjs",
        "tests/nested_paths.js",
        "tests/dotted.v1.js",
        "tests/pkg_lib/entry.cjs",
        "tests/pkg_lib/package.json",
    ):
        sel_h = affected_tests.select_affected_js_tests(sample_repo, changed=[helper])
        assert sel_h.tests == {"tests/test_require_forms.cjs": f"requires {helper}"}

    # Sibling probe_lib.cjs must NOT shadow probe_lib/index.js (Node only resolves .js/.json implicitly)
    sel_idx = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/probe_lib/index.js"])
    assert set(sel_idx.tests) == {"tests/test_probe_lib.cjs", "tests/test_require_forms.cjs"}
    assert "tests/test_standalone.cjs" not in sel_idx.tests

    # Escaping package.json main and symlinked index/package.json are ignored without reading outside files
    escape_rels, escape_helpers = affected_tests._resolve_js_requires(sample_repo / "tests/test_escape_pkg.cjs", sample_repo)
    assert outside_secret not in escape_helpers and str(outside_secret) not in escape_rels
    assert not any("never_read" in r for r in escape_rels)

    # Double-extension foo.js.js, trailing-slash main, leading-space main, symlink dir alias vs alias.js,
    # symlinked manifest target, extensionless package main, deeply nested package.json + ENAMETOOLONG, and JSON asset ref
    for edge_helper in (
        "tests/double.js.js",
        "tests/slash_pkg/lib.js",
        "tests/space_pkg/ entry.js",
        "tests/alias_dir.js",
        "tests/extless_pkg/entry",
        "tests/shared_manifest.json",
    ):
        assert affected_tests.select_affected_js_tests(sample_repo, changed=[edge_helper]).tests == {
            "tests/test_cjs_edge.cjs": f"requires {edge_helper}"
        }
    assert affected_tests.select_affected_js_tests(sample_repo, changed=["tests/deep_pkg/index.js"]).tests == {
        "tests/test_deep_pkg.cjs": "requires tests/deep_pkg/index.js"
    }
    assert "tests/test_cjs_edge.cjs" in affected_tests.select_affected_js_tests(sample_repo, changed=["app/stage.html"]).tests

    # Real failing-consumer controls with real node via run_js_tests.py --affected --base HEAD
    node_bin = shutil.which("node")
    if node_bin:
        monkeypatch.setattr(run_js_tests, "ROOT", sample_repo)
        monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
        tests_dir = str(sample_repo / "tests")

        # Clean baseline: every fixture suite passes under real node
        for suite in (
            "tests/test_js_harness.cjs",
            "tests/test_probe_lib.cjs",
            "tests/test_require_forms.cjs",
            "tests/test_cjs_edge.cjs",
        ):
            assert run_js_tests.main(["--affected", "--files", suite, "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 0
            capsys.readouterr()

        assert run_js_tests.main(["--affected", "--base", "HEAD", "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 0
        assert "0 affected page test file(s)" in capsys.readouterr().out

        # Break only tests/verify_harness.cjs -> require ("./verify_harness.cjs") consumer runs and fails
        _write(sample_repo, "tests/verify_harness.cjs", "module.exports = require('./js_harness.cjs');\nthrow new Error('boom-space');\n")
        assert run_js_tests.main(["--affected", "--base", "HEAD", "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 1
        cap1 = capsys.readouterr()
        assert "boom-space" in (cap1.out + cap1.err) and "test_standalone.cjs" not in (cap1.out + cap1.err)

        # Restore verify_harness.cjs and break only tests/probe_lib/index.js -> directory consumers run and fail
        _write(sample_repo, "tests/verify_harness.cjs", "module.exports = require('./js_harness.cjs');\n")
        _write(sample_repo, "tests/probe_lib/index.js", "throw new Error('boom-index');\n")
        assert run_js_tests.main(["--affected", "--base", "HEAD", "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 1
        cap2 = capsys.readouterr()
        assert "boom-index" in (cap2.out + cap2.err) and "test_standalone.cjs" not in (cap2.out + cap2.err)

        # Restore probe_lib/index.js and break only tests/pkg_lib/entry.cjs -> package main consumer runs and fails
        _write(sample_repo, "tests/probe_lib/index.js", "module.exports = { ok: () => true };\n")
        _write(sample_repo, "tests/pkg_lib/entry.cjs", "throw new Error('boom-pkg');\n")
        assert run_js_tests.main(["--affected", "--base", "HEAD", "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 1
        cap3 = capsys.readouterr()
        assert "boom-pkg" in (cap3.out + cap3.err) and "test_standalone.cjs" not in (cap3.out + cap3.err)

    # Deleting tests/probe_lib/index.js and tests/probe.js/index.js still selects their directory-import consumers
    (sample_repo / "tests/probe_lib/index.js").unlink()
    sel_del_idx = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/probe_lib/index.js"])
    assert set(sel_del_idx.tests) == {"tests/test_probe_lib.cjs", "tests/test_require_forms.cjs"}
    (sample_repo / "tests/probe.js/index.js").unlink()
    (sample_repo / "tests/probe.js").rmdir()
    assert affected_tests.select_affected_js_tests(sample_repo, changed=["tests/probe.js/index.js"]).tests == {
        "tests/test_cjs_edge.cjs": "requires tests/probe.js/index.js"
    }


def test_js_require_extensionless_vendor_and_asset_imports_fail_fast_targets(
    sample_repo: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    """Extensionless CommonJS require() of app/vendor/* (and other asset/test paths) must select and fail consumers."""
    _write(sample_repo, "app/vendor/localprobe.js", "module.exports = 1;\n")
    _write(
        sample_repo,
        "tests/test_vendorprobe.cjs",
        'const v = require("../app/vendor/localprobe");\nif (v !== 1) throw new Error("unexpected");\n',
    )
    _write(sample_repo, "tests/test_reuses_standalone.cjs", 'require("./test_standalone.cjs");\n')
    _git(sample_repo, "add", "app/vendor/localprobe.js", "tests/test_vendorprobe.cjs", "tests/test_reuses_standalone.cjs")
    _git(sample_repo, "commit", "-qm", "add vendor probe and test-to-test require")

    # Selection covers extensionless vendor import and test-to-test require() without selecting unrelated suites
    sel_vendor = affected_tests.select_affected_js_tests(sample_repo, changed=["app/vendor/localprobe.js"])
    assert sel_vendor.tests == {"tests/test_vendorprobe.cjs": "requires app/vendor/localprobe.js"}

    sel_test_req = affected_tests.select_affected_js_tests(sample_repo, changed=["tests/test_standalone.cjs"])
    assert sel_test_req.tests == {
        "tests/test_reuses_standalone.cjs": "requires tests/test_standalone.cjs",
        "tests/test_standalone.cjs": "changed directly",
    }

    # Break only app/vendor/localprobe.js and verify real node + run_js_tests --affected --base HEAD + fast_check
    _write(sample_repo, "app/vendor/localprobe.js", 'throw new Error("BROKEN");\n')
    node_bin = shutil.which("node")
    if node_bin:
        monkeypatch.setattr(run_js_tests, "ROOT", sample_repo)
        monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
        tests_dir = str(sample_repo / "tests")

        assert run_js_tests.main(["--affected", "--base", "HEAD", "--jobs", "1", "--node", node_bin, "--tests-dir", tests_dir]) == 1
        cap = capfd.readouterr()
        assert "BROKEN" in (cap.out + cap.err) and "test_standalone.cjs" not in (cap.out + cap.err)

        # Also exercise fast_check.py --base HEAD end-to-end against a real checkout with scripts/
        import fast_check

        fc_repo = sample_repo.parent / "fc_vendor_repo"
        shutil.copytree(sample_repo, fc_repo)
        shutil.copytree(ROOT / "scripts", fc_repo / "scripts", dirs_exist_ok=True)
        _git(fc_repo, "add", "scripts")
        _git(fc_repo, "commit", "-qm", "vendor scripts for fast_check")
        _write(fc_repo, "app/vendor/localprobe.js", 'throw new Error("BROKEN");\n')
        assert fast_check.main(["--root", str(fc_repo), "--base", "HEAD", "--jobs", "1"]) == 1
        fc_cap = capfd.readouterr()
        assert "test_vendorprobe.cjs" in (fc_cap.out + fc_cap.err) and "BROKEN" in (fc_cap.out + fc_cap.err)
        assert "test_standalone.cjs" not in (fc_cap.out + fc_cap.err)

    # Deleting the required vendor file still selects the consumer suite
    (sample_repo / "app/vendor/localprobe.js").unlink()
    sel_del = affected_tests.select_affected_js_tests(sample_repo, changed=["app/vendor/localprobe.js"])
    assert sel_del.tests == {"tests/test_vendorprobe.cjs": "requires app/vendor/localprobe.js"}
