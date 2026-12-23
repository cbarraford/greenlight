"""Measure matching nested pane directories to local worktrees without spawning tmux."""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

from bench_dashboard import count_lines


def measure(count, runs):
    import ade_basement
    import agent_sessions

    paths = [f"/base/project-{i // 10}/workspace-{i}" for i in range(count)]
    panes = [{"session": f"mc-agent{i}", "cwd": path + "/src/module", "cmd": "claude"} for i, path in enumerate(paths)]
    expected = {path: [pane["session"]] for path, pane in zip(paths, panes, strict=True)}

    def owners():
        index = ade_basement._path_map(paths)
        return [ade_basement._owner_of(pane["cwd"], index) for pane in panes]

    def sessions():
        return agent_sessions.agent_sessions(panes, paths)

    for operation, want in ((owners, paths), (sessions, expected)):
        samples = []
        for _ in range(runs + 2):
            start = time.perf_counter()
            result = operation()
            samples.append((time.perf_counter() - start) * 1000)
            assert result == want, f"incorrect {operation.__name__} at {count} worktrees"
        warm = sorted(samples[2:])
        yield {"rows": count, "runs": runs, "operation": operation.__name__,
               "warm_ms": {"p50": round(statistics.median(warm), 3),
                           "p95": round(warm[math.ceil(runs * 0.95) - 1], 3)},
               "warm_counts": {"lines": count_lines(operation)}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, nargs="+", default=[100, 500, 1000])
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()
    if min(args.rows) < 1 or args.runs < 1:
        parser.error("rows and runs must be positive")
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(HOME=home, GREENLIGHT_HOME=home, GREENLIGHT_ME="octo", GREENLIGHT_ADE="native",
                          GREENLIGHT_TMUX_SOCKET=f"gl-test-{os.getpid()}")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        for size in args.rows:
            for summary in measure(size, args.runs):
                print(json.dumps(summary))
