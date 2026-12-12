"""Synthetic combined dashboard refresh, run with uv run --no-project python tests/bench_dashboard.py.

Times include joining scan rows to a supplied native worktree listing, building both floors and
encoding the stream frame. Excludes ADE, external process discovery, host probes and transport.
Use --unresolved to model directories for which Git cannot identify a main checkout.
"""
import argparse
import json
import math
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def seed(dash, count, unresolved):
    root = dash.greenlight.STATE
    live, rows, members = {}, [], {}
    for i in range(count):
        name, repo = f"ws-{i}", f"repo-{i % 10}"
        path = str(root / name)
        Path(path).mkdir()
        project = f"org/{repo}"
        if not unresolved:
            main = root / repo
            main.mkdir(exist_ok=True)
            dash.greenlight.REPO_MAIN[project] = (time.monotonic(), str(main))
        rows.append({"id": name, "name": name, "path": path, "project": project, "forge": "github", "goal": "Merge PR",
                     "mr": {"iid": i + 1, "ref": f"#{i + 1}", "forge": "github", "state": "opened", "role": "author"},
                     "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"},
                     "agent": {"state": "none", "type": None, "last": ""}})
        live[name] = ({"displayName": name, "worktreeId": name, "path": path, "comment": "Merge PR",
                       "branch": f"refs/heads/{name}", "repo": repo, "agents": []}, {})
        members[path] = {"id": name, "card": name, "path": path, "since": 1, "branch": name}
    (root / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))
    dash.fullsend.FILE.write_text(json.dumps({"members": members}))
    return live


def measure(dash, args):
    live = seed(dash, args.rows, args.unresolved)
    state = dash._stream_state()

    def refresh():
        if args.detail:
            frame = dash.snapshot(full=True, live=live, only_name="ws-0")
            return next(p for p in frame["pucks"] if p["name"] == "ws-0")
        frame = dash._frame(True)
        assert len(frame["pucks"]) == len(frame["basement"]["trees"]) == args.rows
        return json.dumps(dash._encode_delta_frame(frame, state, with_trees=True))

    samples = []
    with patch.multiple(dash, live_agents=lambda: live, ades=lambda: ["native"], host_metrics_now=lambda: None,
                        mark_external=lambda rows: None), patch.object(dash.ade, "is_native", lambda: True):
        for _ in range(args.runs + 1):
            start = time.perf_counter()
            refresh()
            samples.append(round(1000 * (time.perf_counter() - start), 2))
        with patch.object(dash.fullsend, "load", wraps=dash.fullsend.load) as loads, \
                patch.object(dash.greenlight, "_lifecycle_cache_key", wraps=dash.greenlight._lifecycle_cache_key) as keys, \
                patch.object(dash.subprocess, "run", wraps=dash.subprocess.run) as commands:
            refresh()
    warm = sorted(samples[1:])
    return {**vars(args), "cold_ms": samples[0], "warm_ms": {"p50": statistics.median(warm), "max": max(warm),
            **{f"p{p}": warm[math.ceil(len(warm) * p / 100) - 1] for p in (95, 99)}},
            "warm_counts": {"fullsend_load": loads.call_count, "lifecycle_keys": keys.call_count,
                            "git": sum(c.args[0][0] == "git" for c in commands.call_args_list)}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=300)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--unresolved", action="store_true")
    parser.add_argument("--detail", action="store_true", help="just the full puck lookup used by page facts and suggestions")
    opts = parser.parse_args()
    if opts.rows < 1 or opts.runs < 1:
        parser.error("rows and runs must be positive")
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(GREENLIGHT_HOME=home, HOME=home, GREENLIGHT_ME="octo", GREENLIGHT_ADE="native",
                          GREENLIGHT_TMUX_SOCKET=f"gl-test-{os.getpid()}", GREENLIGHT_USAGE="off")
        (Path(home) / "imported.json").write_text("{}")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import dash

        print(json.dumps(measure(dash, opts)))
