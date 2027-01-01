#!/usr/bin/env python3
"""Whole-tree zero-error mypy check for scripts/ and app/kokoro.py (`make typecheck`, the pre-push hook and CI's python-and-lint job).

check_diff_quality.py types only the lines a change adds, so a renamed function or a changed return type that
breaks unchanged lines passes it. This runs mypy on all of TARGETS and fails on any error.
Pass `--changed` (`make typecheck-fast` / `make test-fast`) to typecheck only changed Python files in
TARGETS plus their direct importers, falling back gracefully to TARGETS on config/git uncertainty.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import affected_tests
from check_diff_quality import MYPY_VERSION, _mypy_cmd

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("scripts", "app/kokoro.py")
ERR_RE = re.compile(r"^((?:scripts|app)/[^:]+\.py):\d+:(?:\d+:)? error: ")


def run_mypy(root=ROOT, targets=TARGETS):
    """mypy's output on `targets`; raises RuntimeError when mypy can't run or crashed."""
    cmd = _mypy_cmd(root, ["--platform", "linux", *targets])  # CI is Linux: the Mac hook checks the same
    if not cmd:
        raise RuntimeError(f"mypy not found (pip install mypy=={MYPY_VERSION}, or install uv)")
    p = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=300)
    if p.returncode >= 2 or (p.returncode and not parse(p.stdout or "")):
        raise RuntimeError(f"mypy failed (exit {p.returncode}): {(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout or ""


def parse(output):
    """{file: [error rows]} from mypy's output."""
    rows: dict[str, list[str]] = {}
    for row in output.splitlines():
        m = ERR_RE.match(row)
        if m:
            rows.setdefault(m.group(1), []).append(row)
    return rows


def _is_mypy_target(rel: str) -> bool:
    return rel.endswith(".py") and (rel.startswith("scripts/") or rel == "app/kokoro.py")


def select_changed_targets(
    root: Path,
    base: str | None = None,
    files: list[str] | None = None,
) -> tuple[tuple[str, ...], str | None]:
    """Return `(targets, fallback_note)` for `--changed` incremental mypy."""
    if files is None:
        resolved_files, _, err = affected_tests.changed_files(root, base=base)
        if resolved_files is None:
            return TARGETS, f"cannot determine changed files ({err}); falling back to full mypy check"
    else:
        resolved_files = affected_tests.normalize_paths(files, root)
    triggers = [f for f in resolved_files if f in affected_tests.MYPY_FALLBACK_FILES]
    if triggers:
        return TARGETS, f"shared mypy config/runner changed ({', '.join(triggers)}); falling back to full mypy check"
    changed_py = [f for f in resolved_files if _is_mypy_target(f)]
    if not changed_py:
        return (), None
    importers = affected_tests.direct_importers(root, changed_py)
    existing = tuple(
        f for f in sorted(set(changed_py) | importers) if _is_mypy_target(f) and (root / f).is_file()
    )
    return existing, None


def main(argv=None, root=ROOT):
    ap = argparse.ArgumentParser(description="Zero-error mypy check for scripts/ and app/kokoro.py.")
    ap.add_argument(
        "--changed",
        action="store_true",
        help="Check only changed Python targets and their direct importers (falls back to full check on config/git uncertainty)",
    )
    ap.add_argument("--base", default=None, help="Base git ref for --changed (default: origin/main or main)")
    ap.add_argument("--files", nargs="+", default=None, help="Explicit changed paths for --changed (skips git diff)")
    args = ap.parse_args([] if argv is None else argv)

    if (args.base or args.files) and not args.changed:
        ap.error("--base and --files require --changed")

    targets: tuple[str, ...] = TARGETS
    incremental = False
    if args.changed:
        targets, note = select_changed_targets(Path(root), base=args.base, files=args.files)
        if note:
            print(f"note: {note}", file=sys.stderr)
        if not targets:
            print("ok  mypy --changed passed (no changed Python targets in scripts/ or app/kokoro.py)")
            return 0
        incremental = targets != TARGETS

    try:
        rows = parse(run_mypy(root, targets=targets))
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"MYPY FAIL: {e}", file=sys.stderr)
        return 1
    if rows:
        for rel, found in sorted(rows.items()):
            print(f"MYPY FAIL: {rel}: {len(found)} mypy error(s):", file=sys.stderr)
            for row in found:
                print(f"  {row}", file=sys.stderr)
        return 1
    if incremental:
        print(f"ok  mypy --changed passed (0 errors in {len(targets)} file(s))")
    else:
        print("ok  mypy passed (0 errors in scripts/ and app/kokoro.py)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
