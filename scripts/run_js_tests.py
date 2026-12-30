#!/usr/bin/env python3
"""Run the page tests (`tests/test_*.cjs`) side by side: `make test-js` / `make test-webkit`, CI and js_coverage.py.

    run_js_tests.py [--affected] [--base REF] [--files F ...] [--list] [--jobs N] [--node PATH] [--tests-dir DIR]
    BROWSER=webkit picks the engine, as the files do.

The two long files run as SHARDS slices each (`SHARD=k/n`, read by tests/js_harness.cjs). The run holds the host's
test lock (run_py_tests.host_test_lock): one full local test run at a time.
"""
import argparse
import os
import shutil
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import affected_tests  # noqa: E402
import diag  # noqa: E402
from run_py_tests import ROOT, cli, default_jobs, default_lock_slots, host_test_lock, run_jobs  # noqa: E402

SHARDS = {"test_dashboard.cjs": 3, "test_terminal.cjs": 3}  # ~210 s each on CI WebKit, alone; every other file is under 60 s


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def js_jobs(node, tests_dir, env=None, selected=None):
    """(label, argv, env) per file or shard, longest first."""
    base = dict(os.environ if env is None else env)
    jobs = []
    for tf in sorted(Path(tests_dir).glob("test_*.cjs"), key=lambda f: -f.stat().st_size / SHARDS.get(f.name, 1)):
        if selected is not None and tf.name not in selected:
            continue
        rel = _rel(tf)
        n = SHARDS.get(tf.name, 1)
        for k in range(n):
            label = f"{rel} [{k + 1}/{n}]" if n > 1 else rel
            jobs.append((label, [node, str(tf)], {**base, "SHARD": f"{k}/{n}"} if n > 1 else base))
    return jobs


def run(jobs_n, node, tests_dir, env=None, label="make test-js", selected=None):
    """Run selected (or all) page tests; returns the failed labels."""
    jobs = js_jobs(node, tests_dir, env, selected=selected)
    if not jobs:
        return []
    with host_test_lock(label, slots=default_lock_slots(label)):
        return run_jobs(jobs, jobs_n, os.environ.get("GITHUB_ACTIONS") == "true")


def _print_affected_js(sel: affected_tests.AffectedSelection, tests_dir: str) -> int:
    if sel.fallback:
        print(f"affected: fallback to full page suite ({sel.fallback_reason})")
        suites = sorted(Path(tests_dir).glob("test_*.cjs"))
        for p in suites:
            print(f"{_rel(p)}  <- fallback (full suite)")
        print(f"total: {len(suites)} page test file(s) (full suite)")
        return 0
    base_label = sel.base_ref or ("files" if sel.changed else "none")
    print(f"affected: {len(sel.tests)} page test file(s) selected (base: {base_label}, changed: {len(sel.changed)} file(s))")
    for rel, why in sel.tests.items():
        print(f"{rel}  <- {why}")
    return 0


def _resolve_js_selection(args, ap, engine: str):
    """Return `(selected_names_or_None, early_rc_or_None)`."""
    if args.files and not args.affected:
        ap.error("--files requires --affected")
    if args.affected:
        sel = affected_tests.select_affected_js_tests(
            ROOT, base=args.base, tests_dir=Path(args.tests_dir), changed=args.files
        )
        if args.list:
            return None, _print_affected_js(sel, args.tests_dir)
        if sel.fallback:
            print(f"note: --affected falling back to full page suite ({sel.fallback_reason})", file=sys.stderr, flush=True)
            return None, None
        base_label = sel.base_ref or ("files" if args.files else "none")
        if not sel.tests:
            print(f"ok  0 affected page test file(s) on {engine} (base: {base_label}, changed: {len(sel.changed)} file(s))")
            return set(), 0
        print(f"affected: running {len(sel.tests)} page test file(s) on {engine} (base: {base_label}, changed: {len(sel.changed)} file(s))", flush=True)
        return {Path(rel).name for rel in sel.tests}, None
    if args.list:
        suites = sorted(Path(args.tests_dir).glob("test_*.cjs"))
        for p in suites:
            print(_rel(p))
        print(f"total: {len(suites)} page test file(s)")
        return None, 0
    return None, None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--affected", action="store_true", help="Run only page test files affected by changes")
    ap.add_argument("--base", default=None, help="Base git ref for --affected (default: origin/main or main)")
    ap.add_argument("--files", nargs="+", default=None, help="Explicit changed paths for --affected (skips git diff)")
    ap.add_argument("--list", action="store_true", help="Dry-run: print selected page test files (and reasons with --affected) without running them")
    ap.add_argument("--jobs", type=int, default=default_jobs())
    ap.add_argument("--node", default=shutil.which("node") or "node")
    ap.add_argument("--tests-dir", default=str(ROOT / "tests"))
    a = ap.parse_args(argv)
    engine = os.environ.get("BROWSER", "chromium")
    selected, early_rc = _resolve_js_selection(a, ap, engine)
    if early_rc is not None:
        return early_rc
    failed = run(a.jobs, a.node, a.tests_dir, label=f"page tests ({engine})", selected=selected)
    if failed:
        print(f"FAILED {len(failed)} page test file(s) on {engine}: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"ok  page tests passed on {engine}")
    return 0


if __name__ == "__main__":
    diag.install("run_js_tests")
    sys.exit(cli(main))
