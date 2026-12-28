#!/usr/bin/env python3
"""Whole-tree zero-error mypy check for scripts/ and app/kokoro.py (`make typecheck`, the pre-push hook and CI's python-and-lint job).

check_diff_quality.py types only the lines a change adds, so a renamed function or a changed return type that
breaks unchanged lines passes it. This runs mypy on all of TARGETS and fails on any error.
"""
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_diff_quality import MYPY_VERSION, _mypy_cmd

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("scripts", "app/kokoro.py")
ERR_RE = re.compile(r"^((?:scripts|app)/[^:]+\.py):\d+:(?:\d+:)? error: ")


def run_mypy(root=ROOT):
    """mypy's output on TARGETS; raises RuntimeError when mypy can't run or crashed."""
    cmd = _mypy_cmd(root, ["--platform", "linux", *TARGETS])  # CI is Linux: the Mac hook checks the same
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


def main(argv=None, root=ROOT):
    _ = argv
    try:
        rows = parse(run_mypy(root))
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"MYPY FAIL: {e}", file=sys.stderr)
        return 1
    if rows:
        for rel, found in sorted(rows.items()):
            print(f"MYPY FAIL: {rel}: {len(found)} mypy error(s):", file=sys.stderr)
            for row in found:
                print(f"  {row}", file=sys.stderr)
        return 1
    print("ok  mypy passed (0 errors in scripts/ and app/kokoro.py)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
