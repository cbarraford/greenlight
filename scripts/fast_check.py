#!/usr/bin/env python3
"""Fast inner-loop check runner for Greenlight (`make lint-fast` and `make check-fast`).

    fast_check.py [--lint-only] [--base REF] [--files F ...] [--no-mypy] [--no-js]
                  [--direct] [-x|--failfast] [--jobs N] [--dry-run|--list] [--json]

Runs only the static checks applicable to changed files (in parallel), then runs affected
Python and JS test suites via `run_py_tests.py --affected` and `run_js_tests.py --affected`.
Full `make lint`, `make test-py`, `make test-js`, and `make typecheck` remain the pre-PR gates.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import affected_tests  # noqa: E402
import check_safety  # noqa: E402
import diag  # noqa: E402
import web_build  # noqa: E402

ROOT = HERE.parent

_WEB_BUILD_TRIGGERS: tuple[str, ...] = tuple(
    dict.fromkeys([
        "app/web/*",
        "scripts/web_build.py",
        *(spec.source for spec in web_build.BLOCKS),
        *(page for spec in web_build.BLOCKS for page in spec.pages),
    ])
)
_TOKEN_TRIGGERS = ("brand/DESIGN.md", "scripts/tokens.py", "app/*.html", "app/Sources/Tokens.swift")
_ICON_TRIGGERS = ("brand/icons/*", "scripts/icons.py", "app/*.html", "app/Sources/Icons.swift")
_CONTRACT_TRIGGERS = (
    "contracts/*",
    "scripts/contracts.py",
    "scripts/diag.py",
    "scripts/_gl/harnesses_gen.py",
    "scripts/_gl/telemetry_gen.py",
    "app/Sources/HarnessesGen.swift",
    "app/Sources/TelemetryGen.swift",
    "app/web/shared/harnesses_gen.js",
)


@dataclass(frozen=True)
class CheckStep:
    name: str
    cmd: tuple[str, ...] = ()
    safety_kinds: tuple[str, ...] = ()


def _matches_any(files: list[str], patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(f, pat) for f in files for pat in patterns)


def _existing(root: Path, files: list[str]) -> list[str]:
    return [f for f in files if (root / f).is_file()]


def _safe_file_args(files: list[str]) -> list[str]:
    """Prefix leading-dash paths with `./` so downstream `argparse` never treats a filename as an option."""
    return [f"./{f}" if f.startswith("-") else f for f in files]


def _is_py_lint_target(rel: str) -> bool:
    return rel.endswith(".py") and (rel.startswith(("scripts/", "tests/")) or rel == "app/kokoro.py")


def _is_js_lint_target(rel: str) -> bool:
    if rel.startswith("app/") and rel.endswith(".html"):
        return True
    if rel == "app/diff.js" or (rel.startswith("app/web/") and rel.endswith(".js")):
        return True
    if rel.startswith("tests/") and rel.endswith((".cjs", ".js", ".mjs")):
        return True
    return rel.startswith("scripts/") and rel.endswith(".cjs")


def _is_shell_target(rel: str) -> bool:
    return rel.endswith(".sh") or rel.startswith(".githooks/")


def _plan_python_steps(
    root: Path,
    files: list[str],
    *,
    base: str | None,
    explicit_files: bool,
    skip_mypy: bool,
    steps: list[CheckStep],
) -> None:
    py_targets = _existing(root, [f for f in files if _is_py_lint_target(f)])
    full_ruff = any(f in ("ruff.toml", "pyproject.toml") for f in files)
    if full_ruff:
        if shutil.which("ruff"):
            steps.append(CheckStep("ruff", ("ruff", "check", "scripts/", "tests/", "app/kokoro.py")))
    elif py_targets and shutil.which("ruff"):
        steps.append(CheckStep("ruff", ("ruff", "check", *py_targets)))

    has_mypy_input = any(
        (f.endswith(".py") and (f.startswith("scripts/") or f == "app/kokoro.py"))
        or f in affected_tests.MYPY_FALLBACK_FILES
        for f in files
    )
    run_mypy_fast = not skip_mypy and has_mypy_input
    if not explicit_files and (py_targets or any(_is_shell_target(f) for f in files)):
        cmd = [sys.executable, str(root / "scripts/check_diff_quality.py"), "--path", str(root)]
        if base:
            cmd.extend(["--base", base])
        if skip_mypy or run_mypy_fast:
            cmd.append("--skip-mypy")
        steps.append(CheckStep("check-diff", tuple(cmd)))
    if run_mypy_fast:
        cmd = [sys.executable, str(root / "scripts/mypy_ratchet.py"), "--changed"]
        if explicit_files:
            cmd.extend(["--files", *_safe_file_args(files)])
        elif base:
            cmd.extend(["--base", base])
        steps.append(CheckStep("mypy-fast", tuple(cmd)))


def _plan_safety_step(root: Path, files: list[str], steps: list[CheckStep]) -> None:
    if any(f in ("scripts/check_safety.py", "ruff.toml", "pyproject.toml") for f in files):
        steps.append(CheckStep("safety", (sys.executable, str(root / "scripts/check_safety.py"))))
        return
    kinds: list[str] = []
    if any(f.endswith(".py") and (f.startswith("scripts/") or f == "app/kokoro.py") for f in files):
        kinds.append("py")
    if any(f.startswith("scripts/_gl/") and f.endswith(".py") for f in files):
        kinds.append("gl_layering")
    pure_prefixes = tuple(f"scripts/{pkg}/" for pkg in check_safety.PURE_CORE_PACKAGES)
    if any(
        f.endswith(".py") and (f.startswith(pure_prefixes) or (f.startswith("scripts/") and f.count("/") == 1))
        for f in files
    ):
        kinds.append("pure_core")
    if any(f.startswith("app/") and f.endswith(".html") for f in files):
        kinds.append("html")
    if any(f.startswith(("app/Sources/", "ios/")) and f.endswith(".swift") for f in files):
        kinds.append("swift")
    if kinds:
        steps.append(CheckStep("safety", safety_kinds=tuple(kinds)))


def _plan_web_and_codegen_steps(root: Path, files: list[str], steps: list[CheckStep]) -> None:
    js_targets = _existing(root, [f for f in files if _is_js_lint_target(f)])
    if "scripts/js_lint.py" in files:
        steps.append(CheckStep("js-lint", (sys.executable, str(root / "scripts/js_lint.py"), "--root", str(root))))
    elif js_targets:
        steps.append(
            CheckStep("js-lint", (sys.executable, str(root / "scripts/js_lint.py"), "--root", str(root), *js_targets))
        )
    if _matches_any(files, _WEB_BUILD_TRIGGERS):
        steps.append(CheckStep("web-build", (sys.executable, str(root / "scripts/web_build.py"), "check", "--root", str(root))))
    if _matches_any(files, _TOKEN_TRIGGERS):
        steps.append(CheckStep("tokens", (sys.executable, str(root / "scripts/tokens.py"), "check")))
    if _matches_any(files, _ICON_TRIGGERS):
        steps.append(CheckStep("icons", (sys.executable, str(root / "scripts/icons.py"), "check")))
    if _matches_any(files, _CONTRACT_TRIGGERS):
        steps.append(CheckStep("contracts", (sys.executable, str(root / "scripts/contracts.py"), "check")))
    sh_targets = _existing(root, [f for f in files if _is_shell_target(f)])
    if sh_targets and shutil.which("shellcheck"):
        steps.append(CheckStep("shellcheck", ("shellcheck", "-S", "warning", *sh_targets)))


def plan_lint_steps(
    root: Path,
    files: list[str],
    *,
    base: str | None = None,
    explicit_files: bool = False,
    skip_mypy: bool = False,
) -> list[CheckStep]:
    """Return the minimal list of static check steps relevant to `files`."""
    files = affected_tests.normalize_paths(files, root)
    if not files:
        return []
    steps: list[CheckStep] = []
    _plan_python_steps(root, files, base=base, explicit_files=explicit_files, skip_mypy=skip_mypy, steps=steps)
    _plan_safety_step(root, files, steps)
    _plan_web_and_codegen_steps(root, files, steps)
    return steps


def _run_safety_kinds(root: Path, kinds: tuple[str, ...]) -> tuple[int, str]:
    errs: list[str] = []
    if "py" in kinds:
        errs.extend(check_safety.check_python_shell_true(root))
    if "gl_layering" in kinds:
        errs.extend(check_safety.check_gl_layering(root))
    if "pure_core" in kinds:
        errs.extend(check_safety.check_pure_core_effects(root))
    if "html" in kinds:
        errs.extend(check_safety.check_html_csp_and_handlers(root))
        errs.extend(check_safety.check_js_unsafe_patterns(root))
    if "swift" in kinds:
        errs.extend(check_safety.check_swift_eval_js(root))
        errs.extend(check_safety.check_swift_user_defaults(root))
        errs.extend(check_safety.check_swift_macros(root))
        errs.extend(check_safety.check_stage_web_isolated(root))
    if "html" in kinds or "swift" in kinds:
        errs.extend(check_safety.check_drift(root))
    if errs:
        return 1, "\n".join(f"SAFETY FAIL: {e}" for e in errs)
    return 0, f"ok  safety checks passed ({', '.join(kinds)})"


def _exec_step(step: CheckStep, root: Path) -> tuple[str, int, str, float]:
    t0 = time.monotonic()
    if step.safety_kinds:
        rc, out = _run_safety_kinds(root, step.safety_kinds)
        return step.name, rc, out, time.monotonic() - t0
    proc = subprocess.run(step.cmd, cwd=root, capture_output=True, text=True, check=False)
    combined = ((proc.stdout or "") + ("\n" if proc.stdout and proc.stderr else "") + (proc.stderr or "")).strip()
    return step.name, proc.returncode, combined, time.monotonic() - t0


def run_lint_steps(steps: list[CheckStep], root: Path, *, max_workers: int = 4) -> list[tuple[str, int, str, float]]:
    """Run independent lint steps concurrently and return results in planned order."""
    if not steps:
        return []
    workers = min(max(1, max_workers), len(steps))
    if workers == 1:
        return [_exec_step(s, root) for s in steps]
    results: dict[int, tuple[str, int, str, float]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {ex.submit(_exec_step, step, root): idx for idx, step in enumerate(steps)}
        for fut in concurrent.futures.as_completed(fut_map):
            results[fut_map[fut]] = fut.result()
    return [results[i] for i in range(len(steps))]


def _test_cmd(
    root: Path,
    script_name: str,
    args: argparse.Namespace,
    files: list[str],
    *,
    is_py: bool,
) -> list[str]:
    cmd = [sys.executable, str(root / "scripts" / script_name), "--affected", "--files", *_safe_file_args(files)]
    if args.jobs is not None:
        cmd.extend(["--jobs", str(args.jobs)])
    if is_py:
        if args.direct:
            cmd.append("--direct")
        if args.failfast:
            cmd.append("-x")
    return cmd


def _serialize_plan(
    base_ref: str | None,
    files: list[str],
    steps: list[CheckStep],
    py_sel: affected_tests.AffectedSelection | None,
    js_sel: affected_tests.AffectedSelection | None,
) -> dict[str, Any]:
    return {
        "base_ref": base_ref,
        "changed": files,
        "lint_steps": [
            {"name": s.name, "cmd": list(s.cmd), "safety_kinds": list(s.safety_kinds)} for s in steps
        ],
        "py_tests": None if py_sel is None else py_sel.as_dict(),
        "js_tests": None if js_sel is None else js_sel.as_dict(),
    }


def _print_dry_run(payload: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0
    base_label = payload["base_ref"] or ("files" if payload["changed"] else "none")
    print(f"fast-check plan (base: {base_label}, changed: {len(payload['changed'])} file(s))")
    lint_names = [s["name"] for s in payload["lint_steps"]]
    print(f"  lint: {', '.join(lint_names) if lint_names else '(none)'}")
    for key, label in (("py_tests", "test-py-affected"), ("js_tests", "test-js-affected")):
        sec = payload[key]
        if sec is None:
            continue
        if sec["fallback"]:
            print(f"  {label}: fallback to full suite ({sec['fallback_reason']})")
        else:
            print(f"  {label}: {len(sec['tests'])} suite(s)")
            for rel, why in sec["tests"].items():
                print(f"    - {rel}  <- {why}")
    return 0


def _run_test_phase(
    root: Path,
    args: argparse.Namespace,
    files: list[str],
    py_sel: affected_tests.AffectedSelection,
    js_sel: affected_tests.AffectedSelection | None,
) -> int:
    if py_sel.fallback or py_sel.tests:
        t_py = time.monotonic()
        rc = subprocess.run(_test_cmd(root, "run_py_tests.py", args, files, is_py=True), cwd=root, check=False).returncode
        if rc != 0:
            return rc
        print(f"ok  test-py-affected ({time.monotonic() - t_py:.1f}s)", flush=True)
    else:
        print("ok  test-py-affected (0 suites)", flush=True)
    if js_sel is None:
        return 0
    if js_sel.fallback or js_sel.tests:
        t_js = time.monotonic()
        rc = subprocess.run(_test_cmd(root, "run_js_tests.py", args, files, is_py=False), cwd=root, check=False).returncode
        if rc != 0:
            return rc
        print(f"ok  test-js-affected ({time.monotonic() - t_js:.1f}s)", flush=True)
    else:
        print("ok  test-js-affected (0 suites)", flush=True)
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Fast inner-loop lint, mypy, and affected test checks.")
    ap.add_argument("--lint-only", action="store_true", help="Run only diff-scoped lint, safety, codegen, and mypy checks")
    ap.add_argument("--base", default=None, help="Base git ref to diff against (default: origin/main or main)")
    ap.add_argument("--files", nargs="+", default=None, help="Explicit changed paths (skips git diff)")
    ap.add_argument("--no-mypy", action="store_true", help="Skip diff-scoped and incremental mypy checks")
    ap.add_argument("--no-js", action="store_true", help="Skip affected JS page tests")
    ap.add_argument("--direct", action="store_true", help="Pass --direct to run_py_tests.py --affected")
    ap.add_argument("-x", "--failfast", action="store_true", help="Pass -x to run_py_tests.py --affected")
    ap.add_argument("--jobs", type=int, default=None, help="Worker count for affected test runners")
    ap.add_argument("--dry-run", "--list", dest="dry_run", action="store_true", help="Print planned checks and affected suites without running them")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit plan as JSON (implies --dry-run)")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    root = Path(args.root).resolve()
    t_all = time.monotonic()
    explicit = args.files is not None
    if explicit:
        files: list[str] | None = affected_tests.normalize_paths(args.files, root)
        base_ref: str | None = args.base
        err = ""
    else:
        files, base_ref, err = affected_tests.changed_files(root, base=args.base)
    if files is None:
        print(f"FAST CHECK FAIL: cannot determine changed files ({err})", file=sys.stderr)
        return 2

    steps = plan_lint_steps(root, files, base=base_ref, explicit_files=explicit, skip_mypy=args.no_mypy)
    py_sel = None if args.lint_only else affected_tests.select_affected_tests(
        root, base=base_ref, changed=files, direct=args.direct
    )
    js_sel = None if (args.lint_only or args.no_js) else affected_tests.select_affected_js_tests(
        root, base=base_ref, changed=files
    )
    if args.dry_run or args.as_json:
        return _print_dry_run(_serialize_plan(base_ref, files, steps, py_sel, js_sel), args.as_json)

    with diag.span("fast_check", op="lint" if args.lint_only else "all") as sp:
        sp["changed_n"] = len(files)
        sp["steps_n"] = len(steps)
        if not files:
            print("ok  fast-check passed (no changed files)")
            return 0
        failed = False
        for name, rc, out, secs in run_lint_steps(steps, root):
            if rc != 0:
                failed = True
                print(f"FAIL {name} ({secs:.1f}s)", file=sys.stderr, flush=True)
                if out:
                    print(out, file=sys.stderr, flush=True)
            else:
                print(f"ok  {name} ({secs:.1f}s)", flush=True)
        if failed:
            sp["ok"] = False
            sp["rc"] = 1
            return 1
        if py_sel is not None and (test_rc := _run_test_phase(root, args, files, py_sel, js_sel)) != 0:
            sp["ok"] = False
            sp["rc"] = test_rc
            return test_rc
    print(f"ok  fast-check passed in {time.monotonic() - t_all:.1f}s")
    return 0


if __name__ == "__main__":
    diag.install("fast_check")
    sys.exit(main())
