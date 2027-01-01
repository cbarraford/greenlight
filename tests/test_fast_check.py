"""Unit and integration tests for scripts/fast_check.py and Makefile fast inner-loop targets."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fast_check  # noqa: E402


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
def fast_repo(tmp_path: Path) -> Path:
    """Isolated git repo with minimal Python, HTML/JS, Swift, and shell files for fast_check tests."""
    repo = tmp_path / "fast_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")

    _write(repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y\n")
    _write(repo, "scripts/check_diff_quality.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/mypy_ratchet.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/js_lint.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/web_build.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/tokens.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/icons.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/contracts.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/check_safety.py", "import sys\nsys.exit(0)\n")
    _write(repo, "scripts/run_py_tests.py", "import sys\nprint('ran-py-affected', ' '.join(sys.argv[1:]))\nsys.exit(0)\n")
    _write(repo, "scripts/run_js_tests.py", "import sys\nprint('ran-js-affected', ' '.join(sys.argv[1:]))\nsys.exit(0)\n")
    _write(repo, "scripts/tool.sh", "#!/usr/bin/env bash\nset -euo pipefail\necho ok\n")
    _write(repo, "app/stage.html", '<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'self\'"><script>const ok = 1;</script>\n')
    _write(repo, "app/Sources/App.swift", 'let ok = "hi"\n')
    _write(repo, "tests/test_mod.py", "import mod\ndef test_add():\n    assert mod.add(1, 2) == 3\n")
    _write(repo, "tests/test_stage.cjs", "// stage.html\n")
    _write(repo, "tests/test_dashboard.cjs", "// dashboard.html\n")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feat")
    return repo


def test_plan_lint_steps_scopes_to_changed_file_categories(fast_repo: Path) -> None:
    # Python-only edit skips js-lint, web-build, tokens, icons, contracts, shellcheck
    py_steps = fast_check.plan_lint_steps(fast_repo, ["scripts/mod.py"])
    py_names = [s.name for s in py_steps]
    assert "check-diff" in py_names and "mypy-fast" in py_names and "safety" in py_names
    assert not (set(py_names) & {"js-lint", "web-build", "tokens", "icons", "contracts", "shellcheck"})
    # check-diff receives --skip-mypy when mypy-fast is already scheduled
    cd_step = next(s for s in py_steps if s.name == "check-diff")
    assert "--skip-mypy" in cd_step.cmd

    # --files still runs mypy-fast (passing --files to mypy_ratchet.py) unless --no-mypy
    explicit_steps = fast_check.plan_lint_steps(fast_repo, ["scripts/mod.py"], explicit_files=True)
    mypy_step = next(s for s in explicit_steps if s.name == "mypy-fast")
    assert "--files" in mypy_step.cmd and "scripts/mod.py" in mypy_step.cmd
    assert "check-diff" not in [s.name for s in explicit_steps]

    # --no-mypy skips mypy-fast and passes --skip-mypy to check-diff
    no_mypy_steps = fast_check.plan_lint_steps(fast_repo, ["scripts/mod.py"], skip_mypy=True)
    assert "mypy-fast" not in [s.name for s in no_mypy_steps]

    # HTML edit triggers js-lint, tokens, icons, safety(html) and skips mypy-fast/contracts
    html_steps = fast_check.plan_lint_steps(fast_repo, ["app/stage.html"])
    html_names = [s.name for s in html_steps]
    assert {"js-lint", "tokens", "icons", "safety"} <= set(html_names)
    assert "mypy-fast" not in html_names and "contracts" not in html_names
    safety_html = next(s for s in html_steps if s.name == "safety")
    assert safety_html.safety_kinds == ("html",)

    # Shared web file triggers js-lint + web-build
    _write(fast_repo, "app/web/shared/dom.js", "function h() {}\n")
    web_names = [s.name for s in fast_check.plan_lint_steps(fast_repo, ["app/web/shared/dom.js"])]
    assert {"js-lint", "web-build"} <= set(web_names)

    # Contracts file triggers contracts
    c_names = [s.name for s in fast_check.plan_lint_steps(fast_repo, ["contracts/harnesses.json"])]
    assert c_names == ["contracts"]

    # Swift file triggers safety(swift) only
    sw_steps = fast_check.plan_lint_steps(fast_repo, ["app/Sources/App.swift"])
    assert len(sw_steps) == 1 and sw_steps[0].safety_kinds == ("swift",)

    # Pure-core package edits schedule pure_core safety checks
    orch_steps = fast_check.plan_lint_steps(fast_repo, ["scripts/orch/policy.py"])
    orch_safety = next(s for s in orch_steps if s.name == "safety")
    assert "pure_core" in orch_safety.safety_kinds

    # scripts/check_safety.py triggers full check_safety subprocess
    cs_steps = fast_check.plan_lint_steps(fast_repo, ["scripts/check_safety.py"])
    cs_safety = next(s for s in cs_steps if s.name == "safety")
    assert cs_safety.cmd and cs_safety.safety_kinds == ()


def test_fast_check_dry_run_json_clean_and_execution(fast_repo: Path, capsys) -> None:
    # Clean tree exits 0 immediately
    assert fast_check.main(["--root", str(fast_repo)]) == 0
    assert "no changed files" in capsys.readouterr().out

    # Modify scripts/mod.py and inspect --json / --dry-run
    _write(fast_repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y + 0\n")
    assert fast_check.main(["--root", str(fast_repo), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["changed"] == ["scripts/mod.py"]
    assert "tests/test_mod.py" in payload["py_tests"]["tests"]
    assert payload["js_tests"]["tests"] == {}

    assert fast_check.main(["--root", str(fast_repo), "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "fast-check plan" in dry_out and "tests/test_mod.py" in dry_out

    # Full check-fast runs lint + affected python tests, skips JS (0 suites)
    assert fast_check.main(["--root", str(fast_repo)]) == 0
    run_out = capsys.readouterr().out
    assert "ok  safety" in run_out and "ok  test-py-affected" in run_out and "ok  test-js-affected (0 suites)" in run_out

    # --lint-only skips test phase
    assert fast_check.main(["--root", str(fast_repo), "--lint-only"]) == 0
    lint_out = capsys.readouterr().out
    assert "test-py-affected" not in lint_out and "fast-check passed" in lint_out

    # Invalid base fails cleanly with exit 2
    assert fast_check.main(["--root", str(fast_repo), "--base", "no-such-ref"]) == 2
    assert "FAST CHECK FAIL" in capsys.readouterr().err


def test_fast_check_fails_fast_on_safety_violation_and_runs_js_when_html_changes(fast_repo: Path, capsys) -> None:
    # Introduce unapproved shell=True -> safety step fails and test phase does not run
    _write(fast_repo, "scripts/mod.py", "import subprocess\nsubprocess.run('ls', shell=True)\n")
    assert fast_check.main(["--root", str(fast_repo)]) == 1
    captured = capsys.readouterr()
    assert "FAIL safety" in captured.err and "shell=True" in captured.err
    assert "test-py-affected" not in captured.out

    # Pure-core boundary violation in scripts/orch/ fails fast under fast_check
    _write(fast_repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y\n")
    _write(fast_repo, "scripts/orch/pure.py", "import subprocess\n")
    assert fast_check.main(["--root", str(fast_repo), "--lint-only", "--files", "scripts/orch/pure.py", "--no-mypy"]) == 1
    pure_err = capsys.readouterr().err
    assert "FAIL safety" in pure_err and "pure-core module" in pure_err
    (fast_repo / "scripts/orch/pure.py").unlink()

    # Leading-dash filenames are prefixed with `./` so downstream argparse never treats `--list` as a flag
    _write(fast_repo, "--list", "decoy\n")
    _write(fast_repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y + 0\n")
    cmd = fast_check._test_cmd(fast_repo, "run_py_tests.py", fast_check._parse_args([]), ["scripts/mod.py", "--list"], is_py=True)
    assert "./--list" in cmd and "--list" not in cmd
    (fast_repo / "--list").unlink()

    # Restore mod.py, edit app/stage.html -> JS affected tests run!
    _write(fast_repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y\n")
    _write(fast_repo, "app/stage.html", '<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'self\'"><script>const ok = 2;</script>\n')
    assert fast_check.main(["--root", str(fast_repo), "--files", "app/stage.html"]) == 0
    out = capsys.readouterr().out
    assert "ok  js-lint" in out and "ok  test-js-affected (" in out and "test-js-affected (0 suites)" not in out

    # --no-js skips JS test phase even when HTML changes
    assert fast_check.main(["--root", str(fast_repo), "--files", "app/stage.html", "--no-js"]) == 0
    out_no_js = capsys.readouterr().out
    assert "test-js-affected" not in out_no_js

    # Failing affected test propagates non-zero exit
    _write(fast_repo, "scripts/run_py_tests.py", "import sys\nsys.exit(1)\n")
    assert fast_check.main(["--root", str(fast_repo), "--files", "scripts/mod.py", "-x", "--direct", "--jobs", "1"]) == 1

    # Failing affected JS test propagates non-zero exit
    _write(fast_repo, "scripts/run_js_tests.py", "import sys\nsys.exit(1)\n")
    assert fast_check.main(["--root", str(fast_repo), "--files", "app/stage.html"]) == 1


def _fc_events(gl_home: Path) -> list[dict[str, object]]:
    p = gl_home / "diag" / "events.jsonl"
    return [
        ev
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and (ev := json.loads(line)).get("kind") == "fast_check"
    ]


def test_fast_check_diag_span_records_failure_on_lint_and_test_errors(fast_repo: Path, gl_home: Path) -> None:
    # Lint/safety failure records ok=False and rc=1
    _write(fast_repo, "scripts/mod.py", "import subprocess\nsubprocess.run('ls', shell=True)\n")
    assert fast_check.main(["--root", str(fast_repo)]) == 1
    evs = _fc_events(gl_home)
    assert len(evs) == 1 and evs[-1]["ok"] is False and evs[-1]["rc"] == 1

    # Test phase failure records ok=False and the exact non-zero rc
    _write(fast_repo, "scripts/mod.py", "def add(x: int, y: int) -> int:\n    return x + y\n")
    _write(fast_repo, "scripts/run_py_tests.py", "import sys\nsys.exit(7)\n")
    assert fast_check.main(["--root", str(fast_repo), "--files", "scripts/mod.py"]) == 7
    evs = _fc_events(gl_home)
    assert len(evs) == 2 and evs[-1]["ok"] is False and evs[-1]["rc"] == 7

    # Passing run records ok=True
    _write(fast_repo, "scripts/run_py_tests.py", "import sys\nsys.exit(0)\n")
    assert fast_check.main(["--root", str(fast_repo), "--files", "scripts/mod.py"]) == 0
    evs = _fc_events(gl_home)
    assert len(evs) == 3 and evs[-1]["ok"] is True


def test_fast_check_real_delegated_scripts_smoke(capsys) -> None:
    """Exercise fast_check's planned lint commands against the real repo scripts (not stubs)."""
    assert fast_check.main(["--root", str(ROOT), "--lint-only", "--files", "scripts/fast_check.py", "--no-mypy"]) == 0
    py_out = capsys.readouterr().out
    assert "ok  ruff" in py_out and "ok  safety" in py_out

    assert fast_check.main(["--root", str(ROOT), "--lint-only", "--files", "app/stage.html"]) == 0
    html_out = capsys.readouterr().out
    assert "ok  js-lint" in html_out and "ok  tokens" in html_out and "ok  icons" in html_out and "ok  safety" in html_out


def test_fast_check_path_aliases_catch_failing_tests_and_fallbacks(tmp_path: Path, gl_home: Path, capfd) -> None:
    """Equivalent --files path spellings must never silently skip failing tests or record ok=true."""
    repo = tmp_path / "alias_repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    for name in ("affected_tests.py", "diag.py", "fast_check.py", "run_py_tests.py", "web_build.py"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    shutil.copytree(ROOT / "scripts/_gl", repo / "scripts/_gl")
    _write(repo, "tests/test_probeadded.py", "def test_probe():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    for idx, alias in enumerate(
        (
            "tests/test_probeadded.py",
            "tests/./test_probeadded.py",
            "tests/../tests/test_probeadded.py",
            "tests//test_probeadded.py",
        ),
        start=1,
    ):
        rc = fast_check.main(["--root", str(repo), "--no-mypy", "--no-js", "--jobs", "1", "--files", alias])
        assert rc == 1, f"expected failure for {alias}"
        cap = capfd.readouterr()
        assert "tests/test_probeadded.py" in (cap.out + cap.err) and "AssertionError" in (cap.out + cap.err)
        evs = _fc_events(gl_home)
        assert len(evs) == idx and evs[-1]["ok"] is False and evs[-1]["rc"] == 1

    # Fallback trigger via alias spelling is surfaced in --json plan
    assert fast_check.main(["--root", str(repo), "--files", "tests/../pyproject.toml", "--json"]) == 0
    plan = json.loads(capfd.readouterr().out)
    assert plan["changed"] == ["pyproject.toml"]
    assert plan["py_tests"]["fallback"] is True and "pyproject.toml" in plan["py_tests"]["fallback_reason"]


def test_makefile_fast_inner_loop_targets_and_base_forwarding(tmp_path: Path) -> None:
    repo = tmp_path / "mk"
    repo.mkdir()
    shutil.copy(ROOT / "Makefile", repo / "Makefile")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py = bin_dir / "py"
    py.write_text('#!/bin/sh\necho "PY $*"\n', encoding="utf-8")
    py.chmod(0o755)
    ruff = bin_dir / "ruff"
    ruff.write_text('#!/bin/sh\necho "RUFF $*"\n', encoding="utf-8")
    ruff.chmod(0o755)

    env = {k: v for k, v in os.environ.items() if not k.startswith("MAKE")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

    help_out = subprocess.run(["make", "help"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout
    for target in ("lint-fast", "check-fast", "test-py-affected", "test-js-affected", "test-affected", "test-fast", "typecheck-fast"):
        assert target in help_out, target

    def run_make(*args: str) -> str:
        return subprocess.run(["make", *args, f"PY={py}"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout

    assert "PY scripts/fast_check.py --lint-only" in run_make("lint-fast")
    assert "PY scripts/fast_check.py --lint-only --base HEAD~1" in run_make("lint-fast", "BASE=HEAD~1")
    # Valid git refs with shell metacharacters, $, or single quotes stay safely quoted and never expand or execute commands
    meta_out = run_make("test-py-affected", "BASE=topic;echo INJECTED")
    assert "PY scripts/run_py_tests.py --affected --base topic;echo INJECTED" in meta_out
    assert "\nINJECTED" not in meta_out
    assert "PY scripts/fast_check.py --lint-only --base feat(1)" in run_make("lint-fast", "BASE=feat(1)")
    assert "PY scripts/fast_check.py --lint-only --base topic$x" in run_make("lint-fast", "BASE=topic$x")
    assert "PY scripts/fast_check.py --lint-only --base topic'quote" in run_make("lint-fast", "BASE=topic'quote")
    assert "PY scripts/run_py_tests.py --affected" in run_make("test-py-affected")
    assert "PY scripts/run_js_tests.py --affected" in run_make("test-js-affected")
    ta = run_make("test-affected", "BASE=HEAD~2")
    assert "PY scripts/run_py_tests.py --affected --base HEAD~2" in ta
    assert "PY scripts/run_js_tests.py --affected --base HEAD~2" in ta
    assert "PY scripts/fast_check.py --base HEAD~1" in run_make("check-fast", "BASE=HEAD~1")
    assert "PY scripts/mypy_ratchet.py --changed --base HEAD~1" in run_make("typecheck-fast", "BASE=HEAD~1")
    tf = run_make("test-fast")
    assert "RUFF check scripts/ tests/ app/kokoro.py" in tf
    assert "PY scripts/run_py_tests.py --affected" in tf
    assert "PY scripts/mypy_ratchet.py --changed" in tf
