#!/usr/bin/env python3
"""Unified Python test runner for Greenlight (`make test-py`, `make coverage`, and CI).

Prevents the silent-pass trap where an agent writes a pytest-style `def test_*()` file
that exits 0 without running any assertions when executed as `python3 tests/test_foo.py`.

For every `tests/test_*.py` (excluding the app-launching `test_uitest*.py` suites unless `--include-ui`):
  - If the file defines top-level `def test_*` functions or `class Test*` / `unittest.TestCase`,
    execute it with `pytest -q` (and also run it as a standalone script if it defines an
    `if __name__ == "__main__":` entrypoint).
  - Otherwise, execute it directly as a standalone script (`python3 <file>`).
  - Syntax errors or empty test files fail loudly without aborting the remaining suites.
  - Every file is its own process, `--jobs` of them at a time (each with its own tmux socket), biggest first;
    the whole run holds the host's test lock (`host_test_lock`), so a second `make test-py` here waits its turn.
  - Under `--coverage`, enables subprocess coverage (`COVERAGE_PROCESS_START` + temporary
    `sitecustomize.py`) so CLI subprocess invocations are measured automatically.
"""
import argparse
import ast
import contextlib
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

os.environ.setdefault("GREENLIGHT_USAGE", "off")  # usage.py: tests never call the agents' usage APIs with your sign-ins

ROOT = Path(__file__).resolve().parent.parent


UI_SUITES = ("test_uitest.py", "test_uitest_l1.py")  # they build and launch the app (macOS); make test-ui and CI's macOS job run them

def _is_main_guard(node):
    return isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)


def classify_test_file(path):
    """Return 'pytest', 'script', 'both', or 'empty' for a Python test file."""
    tree = ast.parse(Path(path).read_text(), filename=str(path))
    has_pytest_items = False
    has_top_exec = False
    has_main = False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
            has_pytest_items = True
        elif isinstance(node, ast.ClassDef):
            if node.name.startswith("Test") or any("TestCase" in ast.unparse(b) for b in node.bases):
                has_pytest_items = True
        elif _is_main_guard(node):
            has_main = True
            has_top_exec = True
        elif isinstance(node, ast.Assert | ast.Expr | ast.For | ast.With | ast.If | ast.Try):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue  # module docstring
            has_top_exec = True
    if has_pytest_items and has_main:
        return "both"
    if has_pytest_items:
        return "pytest"
    return "script" if has_top_exec else "empty"


def _tool_prefix(needs_pytest=False, needs_cov=False):
    has_pytest = not needs_pytest or importlib.util.find_spec("pytest") is not None
    has_cov = not needs_cov or importlib.util.find_spec("coverage") is not None
    if has_pytest and has_cov:
        return [sys.executable]
    if shutil.which("uv"):
        pkgs = []
        if needs_pytest:
            pkgs.extend(["--with", "pytest"])
        if needs_cov:
            pkgs.extend(["--with", "coverage"])
        return ["uv", "run", "--no-project", *pkgs, "python"]
    return [sys.executable]


def _cov_rc_args():
    cfg = ROOT / "pyproject.toml"
    return ["--rcfile", str(cfg)] if cfg.is_file() else []


def pytest_cmd(files, use_cov=False):
    prefix = _tool_prefix(needs_pytest=True, needs_cov=use_cov)
    if use_cov:
        return [*prefix, "-m", "coverage", "run", *_cov_rc_args(), "--parallel-mode", "-m", "pytest", "-q", "-p", "no:cacheprovider", *[str(f) for f in files]]
    return [*prefix, "-m", "pytest", "-q", "-p", "no:cacheprovider", *[str(f) for f in files]]  # no shared .pytest_cache: files run side by side


def script_cmd(path, use_cov=False):
    prefix = _tool_prefix(needs_cov=use_cov)
    if use_cov:
        return [*prefix, "-m", "coverage", "run", *_cov_rc_args(), "--parallel-mode", str(path)]
    return [*prefix, str(path)]


def _prepare_cov_env(cov_dir: Path) -> dict[str, str]:
    """Build an env dict with subprocess coverage auto-start via a temporary sitecustomize.py."""
    site_dir = cov_dir / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(
        "try:\n"
        "    import coverage\n"
        "    coverage.process_startup()\n"
        "except Exception:\n"
        "    pass\n"
    )
    cfg = ROOT / "pyproject.toml"
    env = dict(os.environ)
    env.pop("GREENLIGHT_ADE", None)
    env.pop("GREENLIGHT_TMUX_SOCKET", None)
    env["COVERAGE_FILE"] = str(cov_dir / ".coverage")
    if cfg.is_file():
        env["COVERAGE_PROCESS_START"] = str(cfg)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{site_dir}{os.pathsep}{existing_pp}" if existing_pp else str(site_dir)
    return env


def _rel(path):
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


LOCK_ENV = "GREENLIGHT_TEST_LOCK"  # set: this process tree already holds the host's test lock


@contextlib.contextmanager
def host_test_lock(label):
    """One full local test run at a time on this host; the others queue here. CI runners skip it (each job is its own run).

    Try-out slots take it too: two parallel WebKit runs at once on mini (8 GB, 8 browsers) flaked and swapped.
    """
    if os.environ.get(LOCK_ENV) or os.environ.get("CI"):
        yield
        return
    path = Path(os.environ.get("GREENLIGHT_HOME") or Path.home() / ".greenlight") / "test-run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:  # flock: the kernel lets go when the holder dies, so a lock is never stale
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.seek(0)
            print(f"waiting for another test run on this host ({fh.read().strip() or 'unknown'})", file=sys.stderr, flush=True)
            fcntl.flock(fh, fcntl.LOCK_EX)
        fh.truncate(0)
        fh.write(f"pid {os.getpid()}: {label}\n")
        fh.flush()
        os.environ[LOCK_ENV] = "held"  # our children (a test that calls a runner) must not wait on us
        try:
            yield
        finally:
            os.environ.pop(LOCK_ENV, None)


def default_jobs():
    """`GREENLIGHT_TEST_JOBS`, else half the cores (2..4): CI hosts run four runners each, mini has 8 GB."""
    with contextlib.suppress(ValueError):
        return max(1, int(os.environ.get("GREENLIGHT_TEST_JOBS", "")))
    return max(2, min(4, (os.cpu_count() or 2) // 2))


def run_jobs(jobs, workers, gh):
    """Run (label, cmd, env) jobs, `workers` at a time, each one's output printed whole when it ends. Returns failed labels."""
    def one(job):
        label, cmd, env = job
        t0 = time.monotonic()
        p = subprocess.run(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        return label, p.returncode, p.stdout, time.monotonic() - t0

    failed = []
    with ThreadPoolExecutor(max(1, workers)) as ex:
        for fut in as_completed([ex.submit(one, j) for j in jobs]):
            label, rc, out, secs = fut.result()
            print(f"::group::{label} ({secs:.0f}s)" if gh else f"--- {label} ({secs:.0f}s)", flush=True)
            print(out, end="" if out.endswith("\n") or not out else "\n", flush=True)
            if rc != 0:
                print(f"::error::{label} failed" if gh else f"FAIL {label}", file=sys.stdout if gh else sys.stderr, flush=True)
                failed.append(label)
            if gh:
                print("::endgroup::", flush=True)
    return failed


def _child_env(env, n):
    # as conftest.py does for pytest: without a username, `import greenlight` asks the host's glab/gh (network, 20 s each);
    # and every suite uses the native backend and its own tmux socket (suites run side by side) unless `env` says otherwise.
    child_env = dict(os.environ) if env is None else dict(env)
    child_env.setdefault("GREENLIGHT_ME", "octo")
    if env is None or "GREENLIGHT_ADE" not in env:
        child_env["GREENLIGHT_ADE"] = "native"
    if env is None or "GREENLIGHT_TMUX_SOCKET" not in env:
        child_env["GREENLIGHT_TMUX_SOCKET"] = f"gl-pytests-{os.getpid()}-{n}"
    return child_env


def _collect_suites(tests_dir, include_ui):
    scripts: list[Path] = []
    pytests: list[Path] = []
    bad: list[tuple[Path, str]] = []
    for path in sorted(Path(tests_dir).glob("test_*.py")):
        if path.name in UI_SUITES and not include_ui:
            continue
        try:
            kind = classify_test_file(path)
        except SyntaxError as e:
            bad.append((path, f"syntax error: {e}"))
            continue
        if kind == "empty":
            bad.append((path, "no executable tests found"))
        elif kind == "pytest":
            pytests.append(path)
        elif kind == "both":
            scripts.append(path)
            pytests.append(path)
        else:
            scripts.append(path)
    return scripts, pytests, bad


def parse_coverage_xml(xml_path: Path) -> dict:
    """Parse Cobertura XML into line/branch totals and per-file percentages."""
    root = ET.parse(xml_path).getroot()  # noqa: S314 - local Cobertura XML generated by coverage.py
    files: dict[str, dict[str, float | int]] = {}
    for cls in root.findall(".//class"):
        fn = cls.attrib["filename"]
        lines = cls.findall("./lines/line")
        total = len(lines)
        cov = sum(1 for ln in lines if int(ln.attrib.get("hits", 0)) > 0)
        files[fn] = {
            "covered": cov,
            "total": total,
            "pct": round((cov / total * 100.0) if total else 100.0, 2),
        }
    return {
        "line_pct": round(float(root.attrib.get("line-rate", 0.0)) * 100.0, 2),
        "branch_pct": round(float(root.attrib.get("branch-rate", 0.0)) * 100.0, 2),
        "lines_covered": int(root.attrib.get("lines-covered", 0)),
        "lines_valid": int(root.attrib.get("lines-valid", 0)),
        "branches_covered": int(root.attrib.get("branches-covered", 0)),
        "branches_valid": int(root.attrib.get("branches-valid", 0)),
        "files": files,
    }


def _emit_coverage(xml_path, env, json_path=None, fail_under=None, min_file=None) -> list[str]:
    prefix = _tool_prefix(needs_cov=True)
    rc = _cov_rc_args()
    out_xml = Path(xml_path).resolve()
    report_env = {k: v for k, v in (env or os.environ).items() if k != "COVERAGE_PROCESS_START"}
    subprocess.run([*prefix, "-m", "coverage", "combine", *rc], cwd=ROOT, env=report_env, check=False)
    subprocess.run([*prefix, "-m", "coverage", "xml", *rc, "--ignore-errors", "-o", str(out_xml)], cwd=ROOT, env=report_env, check=True)
    subprocess.run([*prefix, "-m", "coverage", "report", *rc, "--ignore-errors", "--skip-covered"], cwd=ROOT, env=report_env, check=False)
    summary = parse_coverage_xml(out_xml)
    if json_path:
        Path(json_path).write_text(json.dumps(summary, indent=2) + "\n")
    errs: list[str] = []
    if fail_under is not None and summary["line_pct"] < fail_under:
        errs.append(f"Python line coverage {summary['line_pct']:.2f}% < required {fail_under:.2f}%")
    if min_file is not None:
        low = sorted((v["pct"], k) for k, v in summary["files"].items() if v["pct"] < min_file)
        for pct, fn in low:
            errs.append(f"Python file {fn} coverage {pct:.2f}% < per-file floor {min_file:.2f}%")
    return errs


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run all Greenlight Python test suites (scripts + pytest).")
    ap.add_argument("--include-ui", action="store_true", help="Also run the app-launching tests/test_uitest*.py suites")
    ap.add_argument("--tests-dir", default=str(ROOT / "tests"), help="Directory containing test_*.py files")
    ap.add_argument("--coverage", default=None, help="Write combined Cobertura XML coverage report to this path")
    ap.add_argument("--json", default=None, help="Write coverage summary JSON to this path (requires --coverage)")
    ap.add_argument("--fail-under", type=float, default=None, help="Fail if total line coverage is below this %%")
    ap.add_argument("--min-file", type=float, default=None, help="Fail if any tracked file is below this %%")
    ap.add_argument("--jobs", type=int, default=default_jobs(), help="Suites run at once (default: $GREENLIGHT_TEST_JOBS or cores/2, 2..4)")
    args = ap.parse_args(argv)

    gh = os.environ.get("GITHUB_ACTIONS") == "true"
    use_cov = bool(args.coverage)
    scripts, pytests, bad = _collect_suites(args.tests_dir, args.include_ui)
    failed = []
    for path, why in bad:
        rel = _rel(path)
        print(f"FAIL {rel}: {why}", file=sys.stderr)
        failed.append(rel)

    cov_errs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="gl-cov-") as cov_dir, host_test_lock("make test-py"):
        env = _prepare_cov_env(Path(cov_dir)) if use_cov else None
        jobs = [(_rel(p), script_cmd(p, use_cov=use_cov), p) for p in scripts]
        jobs += [(f"pytest {_rel(p)}", pytest_cmd([p], use_cov=use_cov), p) for p in pytests]
        jobs.sort(key=lambda j: -j[2].stat().st_size)  # ponytail: biggest file first, a stand-in for slowest
        t0 = time.monotonic()
        failed += [lbl.removeprefix("pytest ") for lbl in run_jobs(
            [(lbl, cmd, _child_env(env, i)) for i, (lbl, cmd, _) in enumerate(jobs)], args.jobs, gh)]
        print(f"ran {len(jobs)} suite(s), {args.jobs} at a time, in {time.monotonic() - t0:.0f}s", flush=True)
        if use_cov and not failed:
            cov_errs = _emit_coverage(args.coverage, env, json_path=args.json, fail_under=args.fail_under, min_file=args.min_file)

    if failed:
        print(f"FAILED {len(failed)} test suite(s): {', '.join(failed)}", file=sys.stderr)
        return 1
    if cov_errs:
        for e in cov_errs:
            print(f"COVERAGE FAIL: {e}", file=sys.stderr)
        return 1
    print(f"ok  {len(scripts)} script suite(s) + {len(pytests)} pytest suite(s) passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
