"""Unit and integration tests for scripts/py_affected.py, run_py_tests.py --affected/--list-affected,
mypy_ratchet.py --changed, and the Makefile fast edit-loop targets (test-fast / typecheck-fast).
"""
from __future__ import annotations

import contextlib
import fcntl
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_diff_quality  # noqa: E402
import mypy_ratchet  # noqa: E402
import py_affected  # noqa: E402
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
    """Isolated synthetic git repo with scripts/, subpackages, app/kokoro.py, and tests/."""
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

    # Tests & helpers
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
    _write(repo, "tests/test_uitest_l1.py", "import a\ndef test_ui():\n    assert a.X == 1\n")
    _write(repo, "tests/test_uitest_unit.py", "import a\ndef test_unit():\n    assert a.X == 1\n")
    _write(repo, "tests/test_unrelated.py", "def test_fail():\n    assert False\n")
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
    _git(sample_repo, "add", "scripts/b.py")  # staged

    _write(sample_repo, "scripts/c.py", "from b import a\nZ = 1\n")  # unstaged
    _write(sample_repo, "scripts/new_file.py", "N = 1\n")  # untracked
    _git(sample_repo, "mv", "scripts/orphan_named.py", "scripts/orphan_moved.py")

    files, base, err = py_affected.changed_files(sample_repo)
    assert err == "" and base == "origin/main" and files is not None
    assert {"scripts/a.py", "scripts/b.py", "scripts/c.py", "scripts/new_file.py",
            "scripts/orphan_named.py", "scripts/orphan_moved.py"} <= set(files)

    # Custom base ref works and missing base ref fails cleanly
    files_head, base_head, err_head = py_affected.changed_files(sample_repo, base="HEAD")
    assert err_head == "" and base_head == "HEAD" and files_head is not None
    assert "scripts/a.py" not in files_head and "scripts/b.py" in files_head

    files_bad, base_bad, err_bad = py_affected.changed_files(sample_repo, base="no-such-ref")
    assert files_bad is None and base_bad is None and "no-such-ref" in err_bad


def test_changed_files_fallback_on_non_git_dir_and_missing_default_refs(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    files, base, err = py_affected.changed_files(plain)
    assert files is None and base is None and err

    repo = tmp_path / "other"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "trunk")
    _write(repo, "scripts/x.py", "X = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    files2, _, err2 = py_affected.changed_files(repo)
    assert files2 is None and "origin/main" in err2

    # Explicit base works even without main
    files3, base3, err3 = py_affected.changed_files(repo, base="HEAD")
    assert err3 == "" and base3 == "HEAD" and files3 == []


# ---- AST graph: direct, transitive, subpackages, relative, lazy, dynamic, cyclic, deleted


def test_transitive_imports_subpackages_and_chain_formatting(sample_repo: Path) -> None:
    # Transitive 4-hop chain: scripts/a.py -> b -> c -> d -> test_d (plus test_uitest_unit, excluding test_uitest_l1)
    sel = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=False)
    assert not sel.fallback
    assert set(sel.tests) == {"tests/test_d.py", "tests/test_uitest_unit.py"}
    assert "4 hops" in sel.tests["tests/test_d.py"] and "scripts/a.py" in sel.tests["tests/test_d.py"]
    assert sel.tests["tests/test_uitest_unit.py"] == "imports scripts/a.py"

    # include_ui=True brings in test_uitest_l1.py
    sel_ui = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], include_ui=True, use_cache=False)
    assert "tests/test_uitest_l1.py" in sel_ui.tests

    # Subpackage _gl/paths.py -> gl_core/forge.py -> tests/test_gl.py
    sel_gl = py_affected.select_affected_tests(sample_repo, changed=["scripts/_gl/paths.py"], use_cache=False)
    assert list(sel_gl.tests) == ["tests/test_gl.py"]
    assert "scripts/gl_core/forge.py" in sel_gl.tests["tests/test_gl.py"]

    # Package __init__.py change affects importers of submodules (`from _gl.paths import home`)
    sel_init = py_affected.select_affected_tests(sample_repo, changed=["scripts/_gl/__init__.py"], use_cache=False)
    assert list(sel_init.tests) == ["tests/test_gl.py"]

    # Relative parent import (`from .. import leaf`)
    sel_rel = py_affected.select_affected_tests(sample_repo, changed=["scripts/dash_rpc/leaf.py"], use_cache=False)
    assert list(sel_rel.tests) == ["tests/test_deep.py"]

    # Package re-export (`scripts/harnesses/__init__.py` does `from . import codex`)
    sel_h = py_affected.select_affected_tests(sample_repo, changed=["scripts/harnesses/codex.py"], use_cache=False)
    assert list(sel_h.tests) == ["tests/test_harnesses.py"]


def test_lazy_dynamic_cyclic_helper_and_test_to_test_imports(sample_repo: Path) -> None:
    assert list(py_affected.select_affected_tests(sample_repo, changed=["scripts/lazy_target.py"], use_cache=False).tests) == [
        "tests/test_lazy.py"
    ]
    assert list(py_affected.select_affected_tests(sample_repo, changed=["scripts/dyn_target.py"], use_cache=False).tests) == [
        "tests/test_dyn.py"
    ]
    # Cyclic imports terminate cleanly
    assert list(py_affected.select_affected_tests(sample_repo, changed=["scripts/cyc2.py"], use_cache=False).tests) == [
        "tests/test_cyc.py"
    ]
    # Test helper module
    assert list(py_affected.select_affected_tests(sample_repo, changed=["tests/helper_mod.py"], use_cache=False).tests) == [
        "tests/test_helper_consumer.py"
    ]
    # Directly changed test + downstream test importing it
    sel = py_affected.select_affected_tests(sample_repo, changed=["tests/test_base.py"], use_cache=False)
    assert sel.tests == {
        "tests/test_base.py": "changed directly",
        "tests/test_child.py": "imports tests/test_base.py",
    }


def test_deleted_module_and_syntax_error_and_named_counterpart(sample_repo: Path) -> None:
    # Deleting scripts/harnesses/codex.py still selects tests/test_harnesses.py
    (sample_repo / "scripts/harnesses/codex.py").unlink()
    sel = py_affected.select_affected_tests(sample_repo, changed=["scripts/harnesses/codex.py"], use_cache=False)
    assert "tests/test_harnesses.py" in sel.tests

    # Syntax error in a changed script doesn't crash graph construction and still selects importers
    _write(sample_repo, "scripts/lazy_target.py", "def broken(:\n")
    sel_syn = py_affected.select_affected_tests(sample_repo, changed=["scripts/lazy_target.py"], use_cache=False)
    assert list(sel_syn.tests) == ["tests/test_lazy.py"]

    # Named counterpart safety net catches scripts/orphan_named.py -> tests/test_orphan_named.py
    sel_named = py_affected.select_affected_tests(
        sample_repo, changed=["scripts/orphan_named.py"], tested_by={"orphan_named": ("test_orphan_named.py",)}, use_cache=False
    )
    assert sel_named.tests == {"tests/test_orphan_named.py": "named counterpart for scripts/orphan_named.py"}

    # Non-Python change and empty change select nothing (no fallback)
    sel_doc = py_affected.select_affected_tests(sample_repo, changed=["README.md"], use_cache=False)
    assert not sel_doc.fallback and sel_doc.tests == {}
    sel_empty = py_affected.select_affected_tests(sample_repo, changed=[], use_cache=False)
    assert not sel_empty.fallback and sel_empty.tests == {}


# ---- conservative CLI subprocess references


def test_cli_subprocess_references_and_docstring_exclusion(sample_repo: Path) -> None:
    # Transitive import into CLI script: cli_lib.py -> cli_tool.py <- cli-ref by 4 CLI tests,
    # NOT test_docstring_only.py and NOT test_string_holder.py (no script->script CLI edges).
    sel = py_affected.select_affected_tests(sample_repo, changed=["scripts/cli_lib.py"], use_cache=False)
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

    # app/kokoro.py CLI reference
    sel_k = py_affected.select_affected_tests(sample_repo, changed=["app/kokoro.py"], use_cache=False)
    assert sel_k.tests == {"tests/test_kokoro.py": "cli-ref app/kokoro.py"}


# ---- fallback triggers & cache safety


@pytest.mark.parametrize("trigger", ["pyproject.toml", "scripts/run_py_tests.py", "scripts/py_affected.py", "tests/conftest.py"])
def test_shared_config_and_runner_files_trigger_fallback(sample_repo: Path, trigger: str) -> None:
    sel = py_affected.select_affected_tests(sample_repo, changed=[trigger, "scripts/a.py"], use_cache=False)
    assert sel.fallback and trigger in sel.fallback_reason and sel.tests == {}


def test_tests_dir_outside_root_falls_back_cleanly(sample_repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "external_tests"
    outside.mkdir()
    sel = py_affected.select_affected_tests(sample_repo, tests_dir=outside, changed=["scripts/a.py"], use_cache=False)
    assert sel.fallback and "outside repo root" in sel.fallback_reason


def test_ast_cache_hit_invalidation_and_corrupt_recovery(sample_repo: Path) -> None:
    cpath = py_affected._cache_path(sample_repo)
    with contextlib.suppress(OSError):
        cpath.unlink()
    try:
        sel1 = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert cpath.is_file() and (cpath.stat().st_mode & 0o777) == 0o600
        # Warm cache hit
        sel2 = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert sel2.tests == sel1.tests

        # Editing a test file invalidates its cache entry
        _write(sample_repo, "tests/test_orphan_named.py", "import a\ndef test_ok():\n    assert a.X == 1\n")
        sel3 = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert "tests/test_orphan_named.py" in sel3.tests

        # Corrupt cache is ignored gracefully
        cpath.write_text("{not-valid-json", encoding="utf-8")
        sel4 = py_affected.select_affected_tests(sample_repo, changed=["scripts/a.py"], use_cache=True)
        assert "tests/test_orphan_named.py" in sel4.tests
    finally:
        with contextlib.suppress(OSError):
            cpath.unlink()


# ---- end-to-end run_py_tests.py --affected / --list-affected / --base


def test_run_py_tests_list_affected_and_affected_execution(sample_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(run_py_tests, "ROOT", sample_repo)
    tests_dir = str(sample_repo / "tests")

    # Clean tree: 0 affected suites -> passes without running test_unrelated.py (which fails!)
    assert run_py_tests.main(["--affected", "--tests-dir", tests_dir]) == 0
    assert "0 affected Python test suite(s)" in capsys.readouterr().out

    # Edit scripts/harnesses/codex.py -> only tests/test_harnesses.py runs (and passes!)
    _write(sample_repo, "scripts/harnesses/codex.py", "NAME = 'codex-v2'\n")
    assert run_py_tests.main(["--list-affected", "--tests-dir", tests_dir]) == 0
    listed = capsys.readouterr().out
    assert "affected: 1 suite(s) selected" in listed
    assert "tests/test_harnesses.py  <- imports scripts/harnesses/__init__.py <- imports scripts/harnesses/codex.py" in listed

    assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 0
    out = capsys.readouterr().out
    assert "affected: running 1 suite(s)" in out and "1 pytest suite(s) passed" in out

    # Breaking test_harnesses.py makes --affected fail
    _write(sample_repo, "tests/test_harnesses.py", "import harnesses\ndef test_ok():\n    assert harnesses.codex.NAME == 'wrong'\n")
    assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 1
    assert "FAILED 1 test suite(s)" in capsys.readouterr().err

    # --changed and --affected are mutually exclusive
    with pytest.raises(SystemExit, match="2"):
        run_py_tests.main(["--changed", "--affected", "--tests-dir", tests_dir])


def test_run_py_tests_affected_fallback_and_unqueued_lock(sample_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(run_py_tests, "ROOT", sample_repo)
    tests_dir = str(sample_repo / "tests")

    # Targeted --affected skips host_test_lock even when a full run holds it
    _write(sample_repo, "scripts/harnesses/codex.py", "NAME = 'codex-v3'\n")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(run_py_tests.LOCK_ENV, raising=False)
    lock_file = tmp_path / "run.lock"
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_FILE", str(lock_file))
    monkeypatch.setenv("GREENLIGHT_TEST_LOCK_SLOTS", "1")
    with lock_file.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(run_py_tests, "_try_acquire_any_slot", lambda *_a, **_k: pytest.fail("queued"))
        assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 0

    # Shared config edit triggers fallback on both --list-affected and --affected
    monkeypatch.setenv(run_py_tests.LOCK_ENV, "held")
    _write(sample_repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\n# edit\n")
    assert run_py_tests.main(["--list-affected", "--tests-dir", tests_dir]) == 0
    list_out = capsys.readouterr().out
    assert "fallback to full suite" in list_out and "pyproject.toml" in list_out and "tests/test_unrelated.py" in list_out

    # Full fallback catches the failing test_unrelated.py
    assert run_py_tests.main(["--affected", "--jobs", "1", "--tests-dir", tests_dir]) == 1
    captured = capsys.readouterr()
    assert "falling back to full suite" in captured.err and "test_unrelated.py" in captured.err


# ---- mypy_ratchet.py --changed & direct_importers & Makefile targets


def test_direct_importers_returns_scripts_direct_importers_only(sample_repo: Path) -> None:
    # b imports a; c imports b (not a directly); tests/test_uitest_unit.py is excluded
    importers = py_affected.direct_importers(sample_repo, ["scripts/a.py"], use_cache=False)
    assert importers == {"scripts/b.py"}
    assert py_affected.direct_importers(sample_repo, ["README.md"], use_cache=False) == set()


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

    # No changed files -> fast 0-error exit without running full mypy (unrelated_broken.py is untouched)
    rc, out, err = run_ratchet("--changed")
    assert rc == 0 and "no changed Python targets" in out and err == ""

    # Change scripts/lib.py return type -> direct importer scripts/caller.py fails mypy!
    _write(repo, "scripts/lib.py", "def val() -> str:\n    return 'x'\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 1 and "scripts/caller.py" in err and "scripts/unrelated_broken.py" not in err

    # Fix scripts/caller.py -> passes in incremental mode (still skips unrelated_broken.py)
    _write(repo, "scripts/caller.py", "import lib\ndef use() -> str:\n    return lib.val()\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 0 and "mypy --changed passed (0 errors in 2 file(s))" in out

    # Touch pyproject.toml -> falls back to full mypy check and catches unrelated_broken.py
    _write(repo, "pyproject.toml", "[tool.mypy]\npython_version = '3.12'\ncheck_untyped_defs = true\n# bump\n")
    rc, out, err = run_ratchet("--changed")
    assert rc == 1 and "falling back to full mypy check" in err and "scripts/unrelated_broken.py" in err

    # Non-git directory -> falls back gracefully
    plain = tmp_path / "plain_mypy"
    _write(plain, "scripts/ok.py", "def f() -> int:\n    return 1\n")
    _write(plain, "app/kokoro.py", "def k() -> int:\n    return 1\n")
    out_s, err_s = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
        rc_plain = mypy_ratchet.main(["--changed"], root=plain)
    assert rc_plain == 0 and "falling back to full mypy check" in err_s.getvalue()


def test_makefile_fast_targets_and_help(tmp_path: Path) -> None:
    repo = tmp_path / "mk"
    repo.mkdir()
    shutil.copy(ROOT / "Makefile", repo / "Makefile")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py = bin_dir / "py"
    py.write_text("#!/bin/sh\necho \"PY $*\"\n", encoding="utf-8")
    py.chmod(0o755)
    ruff = bin_dir / "ruff"
    ruff.write_text("#!/bin/sh\necho \"RUFF $*\"\n", encoding="utf-8")
    ruff.chmod(0o755)

    env = {k: v for k, v in os.environ.items() if not k.startswith("MAKE")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

    help_out = subprocess.run(["make", "help"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout
    assert "test-fast" in help_out and "typecheck-fast" in help_out

    tc_out = subprocess.run(["make", "typecheck-fast", f"PY={py}"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout
    assert "PY scripts/mypy_ratchet.py --changed" in tc_out

    tf_out = subprocess.run(["make", "test-fast", f"PY={py}"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout
    assert "RUFF check scripts/ tests/ app/kokoro.py" in tf_out
    assert "PY scripts/run_py_tests.py --affected" in tf_out
    assert "PY scripts/mypy_ratchet.py --changed" in tf_out
