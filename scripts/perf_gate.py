#!/usr/bin/env python3
"""Fail when a key `make perf` benchmark does more work than its saved baseline (`make perf-gate`, CI's perf-gate job).

    perf_gate.py [--no-browser] [--json out.json]     compare with tests/perf_baseline.json
    perf_gate.py --update                             save the counts measured now as the baseline

Milliseconds move with the runner's load, so none are compared. What's compared is the work of one warm refresh, which
barely varies from run to run: Full send file loads, lifecycle keys, Git commands and subprocesses (none extra allowed),
stat calls (`files`, 15% spare: macOS and other Python versions take a few more) and lines of scripts/ executed (10% spare).
Python versions count lines differently, so those are only compared on the version that saved the baseline; in CI another
version fails, so a runner upgrade can't switch them off.
Time spent inside one C call (a regex, a sort, a scan of a long list) shows in none of these.
The browser check is tests/perf_memory.cjs, whose own limits cover retained DOM nodes, listeners, heap and idle layouts.

A change that needs the extra work runs --update and commits the file, so the cost shows in the diff.
"""
import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import bins  # noqa: E402
import diag  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "perf_baseline.json"
CASES: dict[str, tuple[str, ...]] = {
    "board, 300 rows": ("bench_dashboard.py",),
    "board, unresolved checkouts": ("bench_dashboard.py", "--unresolved"),
    "board, saved cards and previews": ("bench_dashboard.py", "--populated", "--thumb-kib", "64"),
    "one workspace's details": ("bench_dashboard.py", "--detail"),
    "50 real worktrees with panes": ("bench_dashboard.py", "--native", "--rows", "50", "--panes"),
    "50 real worktrees, page facts": ("bench_dashboard.py", "--native", "--rows", "50", "--detail"),
    "Chief's board note, 1000 rows": ("bench_dashboard.py", "--chief", "--rows", "1000"),
    "1000 panes to worktrees": ("bench_panes.py", "--rows", "1000"),
}
SPARE = {"files": 15, "lines": 10}  # percent; every other count is exact
TIMEOUT = 120
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
Counts = dict[str, int]


def measure(args: tuple[str, ...]) -> Counts:
    """One benchmark's operation counts; a benchmark that prints several rows has them summed. Its temp home is always in
    /tmp: resolving a path stats every folder above it, so a deep TMPDIR (a Mac's) would count as extra work. tmux's folder
    comes first on PATH: the search for it stats each folder before that, and a developer's PATH can be long."""
    env = {**os.environ, "TMPDIR": "/tmp"}  # noqa: S108 - the benchmark makes its own private folder there
    if t := bins._lookup("tmux"):
        env["PATH"] = os.pathsep.join(filter(None, (os.path.dirname(t), env.get("PATH", ""))))
    run = subprocess.run([sys.executable, str(ROOT / "tests" / args[0]), "--runs", "1", *args[1:]],
                         capture_output=True, text=True, timeout=TIMEOUT, env=env)
    if run.returncode:
        raise RuntimeError(f"exit {run.returncode}: {run.stderr.strip()[-1500:]}")
    total: Counts = {}
    for row in run.stdout.splitlines():
        for key, n in json.loads(row)["warm_counts"].items():
            key = "files" if key in ("stat", "lstat") else key  # pathlib picks one or the other by Python version
            total[key] = total.get(key, 0) + n
    if not total.get("lines"):
        raise RuntimeError("the benchmark counted no work")
    return total


def limit(key: str, saved: int) -> int:
    return saved * (100 + SPARE.get(key, 0)) // 100


def compare(saved: dict[str, Counts], now: dict[str, Counts]) -> list[str]:
    """What got worse: a count over its limit, or a case or count on one side only (a dropped one can't pass unseen)."""
    errs = []
    for case in sorted(saved.keys() | now.keys()):
        old, new = saved.get(case, {}), now.get(case, {})
        for key in sorted(old.keys() | new.keys()):
            if key not in old or key not in new:
                errs.append(f"{case}: {key} is only in {'the run' if key in new else 'the baseline'}")
            elif new[key] > limit(key, old[key]):
                errs.append(f"{case}: {key} {old[key]} -> {new[key]} (limit {limit(key, old[key])})")
    return errs


def check(saved: dict[str, Any], counts: dict[str, Counts]) -> list[str]:
    """Print every count beside its limit, then compare. A case that failed to run is already an error, not a missing one."""
    old = {case: dict(c) for case, c in saved["cases"].items() if case in counts or case not in CASES}
    errs = []
    if saved["python"] != PYTHON:
        said = f"lines not compared: the baseline is from Python {saved['python']}, this is {PYTHON}"
        if os.environ.get("CI"):
            errs.append(f"{said}. Save a new baseline on {PYTHON}")
        print(f"note: {said}")
        old = {case: {k: n for k, n in c.items() if k != "lines"} for case, c in old.items()}
        counts = {case: {k: n for k, n in c.items() if k != "lines"} for case, c in counts.items()}
    for case, new in counts.items():
        print(f"{case}: " + ", ".join(f"{k} {n}/{limit(k, old[case][k])}" for k, n in new.items() if k in old.get(case, {})))
    return errs + compare(old, counts)


def browser_check() -> str | None:
    """tests/perf_memory.cjs's verdict: None when it passed, else what it said."""
    from js_coverage import discover_node_path

    node, node_path = shutil.which("node"), discover_node_path()
    if not node or not node_path:
        return "needs node and playwright-core (or pass --no-browser)"
    run = subprocess.run([node, str(ROOT / "tests" / "perf_memory.cjs")], capture_output=True, text=True, timeout=TIMEOUT,
                         env={**os.environ, "NODE_PATH": node_path, "BROWSER": "chromium"})
    print(run.stdout, end="")
    return None if run.returncode == 0 else run.stderr.strip()[-1500:] or f"exit {run.returncode}"


def run_all(browser: bool) -> tuple[dict[str, Counts], list[str]]:
    """Every case side by side (counts don't depend on load), with what failed to run."""
    counts: dict[str, Counts] = {}
    errs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(CASES) + 1, os.cpu_count() or 4)) as pool:
        page = pool.submit(browser_check) if browser else None
        jobs = {case: pool.submit(measure, args) for case, args in CASES.items()}
        for case, job in jobs.items():
            try:
                counts[case] = job.result()
            except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
                errs.append(f"{case}: {e}")
        if page:
            try:
                said = page.result()
            except subprocess.TimeoutExpired as e:
                said = str(e)
            if said:
                errs.append(f"browser memory: {said}")
    return counts, errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--update", action="store_true", help="save the counts measured now as the baseline")
    ap.add_argument("--no-browser", action="store_true", help="skip tests/perf_memory.cjs (no playwright-core here)")
    ap.add_argument("--json", default=None, help="write the measured counts to this path")
    args = ap.parse_args(argv)
    saved: dict[str, Any] = {} if args.update else json.loads(BASELINE.read_text(encoding="utf-8"))
    with diag.span("perf_gate") as sp:
        counts, errs = run_all(browser=not args.no_browser and not args.update)
        sp["findings"] = len(errs)
    if args.json:
        Path(args.json).write_text(json.dumps(counts, indent=1) + "\n", encoding="utf-8")
    if args.update and not errs:
        BASELINE.write_text(json.dumps({"python": PYTHON, "cases": counts}, indent=1) + "\n", encoding="utf-8")
        print(f"ok  saved {BASELINE} (Python {PYTHON})")
        return 0
    if not args.update:
        errs += check(saved, counts)
    for e in errs:
        print(f"PERF FAIL: {e}", file=sys.stderr)
    if errs:
        print("If the extra work is needed, run `python3 scripts/perf_gate.py --update` and commit tests/perf_baseline.json.",
              file=sys.stderr)
        return 1
    print("ok  no benchmark does more work than its baseline")
    return 0


if __name__ == "__main__":
    diag.install("perf_gate")
    sys.exit(main())
