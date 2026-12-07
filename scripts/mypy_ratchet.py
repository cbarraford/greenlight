#!/usr/bin/env python3
"""Whole-tree mypy ratchet for scripts/ (`make typecheck`, the pre-push hook and CI's python-and-lint job).

check_diff_quality.py types only the lines a change adds, so a renamed function or a changed return type that
breaks unchanged lines passes it. This runs mypy on all of scripts/ and fails when any file has more errors than
scripts/mypy_baseline.json allows. Counts may only go down: once a file's count falls, lower the baseline with
`mypy_ratchet.py --update` (it never raises a count unless given `--allow-raise`).
"""
import json
import re
import subprocess
import sys
from pathlib import Path

from check_diff_quality import MYPY_VERSION, _mypy_cmd

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "scripts/mypy_baseline.json"
ERR_RE = re.compile(r"^(scripts/[^:]+\.py):\d+:(?:\d+:)? error: ")


def run_mypy(root=ROOT):
    """mypy's output on scripts/; raises RuntimeError when mypy can't run or crashed."""
    cmd = _mypy_cmd(root, ["--platform", "linux", "scripts"])  # CI is Linux: the Mac hook counts the same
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


def compare(rows, base):
    """(failures, files whose count fell below the baseline)."""
    errs = []
    for rel, found in sorted(rows.items()):
        allowed = base.get(rel, 0)
        if len(found) > allowed:
            errs.append(f"{rel}: {len(found)} mypy errors (baseline {allowed}); fix the new ones "
                        "(a renamed file: move its entry in the baseline):")
            errs.extend(f"  {row}" for row in found)
    fell = [f"{rel} {n}→{len(rows.get(rel, []))}" for rel, n in sorted(base.items()) if len(rows.get(rel, [])) < n]
    return errs, fell


def load(root=ROOT):
    path = Path(root) / BASELINE
    return json.loads(path.read_text()) if path.is_file() else None


def update(root, rows, allow_raise=False):
    """Write today's counts, never above the old baseline unless `allow_raise`. Files at zero drop out."""
    base = load(root)
    counts = {rel: len(found) for rel, found in rows.items()}
    if base is not None and not allow_raise:
        counts = {rel: min(n, base.get(rel, 0)) for rel, n in counts.items()}
    path = Path(root) / BASELINE
    path.write_text(json.dumps({k: v for k, v in sorted(counts.items()) if v}, indent=1) + "\n")
    return path


def main(argv=None, root=ROOT):
    args = sys.argv[1:] if argv is None else argv
    try:
        rows = parse(run_mypy(root))
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"MYPY RATCHET FAIL: {e}", file=sys.stderr)
        return 1
    if "--update" in args:
        print(f"ok  wrote {update(root, rows, '--allow-raise' in args).relative_to(root)}")
        above = compare(rows, load(root))[0]
        if above:
            print(f"note: {sum(not e.startswith(' ') for e in above)} file(s) still above the baseline: --update never "
                  "raises a count (--allow-raise does)")
        return 0
    base = load(root)
    if base is None:
        print(f"MYPY RATCHET FAIL: {BASELINE} is missing (restore it from git)", file=sys.stderr)
        return 1
    errs, fell = compare(rows, base)
    for err in errs:
        print(err if err.startswith("  ") else f"MYPY RATCHET FAIL: {err}", file=sys.stderr)
    if errs:
        return 1
    print(f"ok  mypy ratchet passed ({sum(map(len, rows.values()))} known errors in {len(rows)} file(s))")
    if fell:
        print(f"note: mypy errors fell ({', '.join(fell)}); lower the baseline with `scripts/mypy_ratchet.py --update`")
    return 0


if __name__ == "__main__":
    sys.exit(main())
