#!/usr/bin/env python3
"""Run the page tests (`tests/test_*.cjs`) side by side: `make test-js` / `make test-webkit`, CI and js_coverage.py.

    run_js_tests.py [--jobs N] [--node PATH] [--tests-dir DIR]     BROWSER=webkit picks the engine, as the files do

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
import diag  # noqa: E402
from run_py_tests import ROOT, cli, default_jobs, default_lock_slots, host_test_lock, run_jobs  # noqa: E402

SHARDS = {"test_dashboard.cjs": 3, "test_terminal.cjs": 3}  # ~210 s each on CI WebKit, alone; every other file is under 60 s


def js_jobs(node, tests_dir, env=None):
    """(label, argv, env) per file or shard, longest first."""
    base = dict(os.environ if env is None else env)
    jobs = []
    for tf in sorted(Path(tests_dir).glob("test_*.cjs"), key=lambda f: -f.stat().st_size / SHARDS.get(f.name, 1)):
        rel = str(tf.relative_to(ROOT)) if tf.is_relative_to(ROOT) else str(tf)
        n = SHARDS.get(tf.name, 1)
        for k in range(n):
            label = f"{rel} [{k + 1}/{n}]" if n > 1 else rel
            jobs.append((label, [node, str(tf)], {**base, "SHARD": f"{k}/{n}"} if n > 1 else base))
    return jobs


def run(jobs_n, node, tests_dir, env=None, label="make test-js"):
    """Run every page test; returns the failed labels."""
    with host_test_lock(label, slots=default_lock_slots(label)):
        jobs = js_jobs(node, tests_dir, env)
        if not jobs:
            return [f"no test_*.cjs suites found in {tests_dir}"]
        return run_jobs(jobs, jobs_n, os.environ.get("GITHUB_ACTIONS") == "true")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jobs", type=int, default=default_jobs())
    ap.add_argument("--node", default=shutil.which("node") or "node")
    ap.add_argument("--tests-dir", default=str(ROOT / "tests"))
    a = ap.parse_args(argv)
    engine = os.environ.get("BROWSER", "chromium")
    failed = run(a.jobs, a.node, a.tests_dir, label=f"page tests ({engine})")
    if failed:
        print(f"FAILED {len(failed)} page test file(s) on {engine}: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"ok  page tests passed on {engine}")
    return 0


if __name__ == "__main__":
    diag.install("run_js_tests")
    sys.exit(cli(main))
