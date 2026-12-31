"""Synthetic combined dashboard refresh, run with uv run --no-project python tests/bench_dashboard.py.

Times include joining scan rows to a supplied native worktree listing, building both floors and
encoding the stream frame. Excludes ADE, external process discovery, host probes and transport.
Use --unresolved to model directories for which Git cannot identify a main checkout.
Use --populated for scan rows that already have a lifecycle and a saved state card.
Use --thumb-kib to include saved verification evidence (one synthetic payload per repo).
Use --native to include real Git worktree discovery across four isolated repositories.
Combine --native --panes to include an idle shell in every linked worktree.
Combine --native --detail to build page facts with local Git history and a stub forge.
Use --chief to measure a fresh chat's board note from an existing snapshot, without a model.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
import json
import math
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch


def seed(dash, count, unresolved, *, populated=False, thumb_kib=0, native=False):
    root = dash.greenlight.STATE
    live, rows, members = {}, [], {}
    for i in range(count):
        name, repo = f"ws-{i}", f"repo-{i % (4 if native else 10)}"
        path = str(root / name)
        Path(path).mkdir()
        project = f"acme/{repo}" if native else f"org/{repo}"
        if not unresolved and not native:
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
        if thumb_kib:
            evidence = root / "verify" / f"{repo}.png"
            if not evidence.exists():
                evidence.parent.mkdir(exist_ok=True)
                evidence.write_bytes(bytes([i % 10]) * (thumb_kib * 1024))
            rows[-1]["mr"]["verify"] = {"screenshots": [str(evidence)]}
        if populated:
            rows[-1].update(card=name, life=dash.lifestage.place(rows[-1]))
            card = dash.ws_state.path(name)
            card.parent.mkdir(exist_ok=True)
            card.write_text(json.dumps({"ws": name, "id": name, "activity": [{"kind": "stage", "ts": 1}]}))
    if native:
        from uitest import _native_worktrees  # shared Git fixture only, no app or UI session

        _native_worktrees(root, root, [w for w, _ in live.values()], rows)
        for path, member in members.items():
            member["id"] = path
    (root / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))
    dash.fullsend.FILE.write_text(json.dumps({"members": members}))
    return live


def count_lines(run):
    """Lines of scripts/ that run() executes: work done, whatever the host's load. Exact for one Python version."""
    scripts, count = str(Path(__file__).resolve().parents[1] / "scripts") + os.sep, 0

    def line(_frame, event, _arg):
        nonlocal count
        count += event == "line"
        return line

    def call(frame, _event, _arg):
        return line if frame.f_code.co_filename.startswith(scripts) else None

    before = sys.gettrace(), threading.gettrace()
    threading.settrace(call)
    sys.settrace(call)
    try:
        run()
    finally:
        sys.settrace(before[0])
        threading.settrace(before[1])
    return count


def operation_counts(dash, refresh):
    """Instrument one extra warm iteration. Wrappers never affect latency samples."""
    counts = Counter(fullsend_load=0, lifecycle_keys=0, git=0, stat=0, lstat=0, subprocesses=0)

    def counter(key, fn):
        def measured(*args, **kwargs):
            counts[key] += 1
            if key == "subprocesses" and args and args[0][0] == "git":
                counts["git"] += 1
            return fn(*args, **kwargs)
        return measured

    with ExitStack() as stack:
        for key, module, attr in (
            ("fullsend_load", dash.fullsend, "load"),
            ("lifecycle_keys", dash.greenlight, "_lifecycle_cache_key"),
            ("subprocesses", dash.subprocess, "run"),
            ("stat", os, "stat"),
            ("lstat", os, "lstat"),
        ):
            stack.enter_context(patch.object(module, attr, counter(key, getattr(module, attr))))
        refresh()
    return dict(counts)


def _sample(dash, args, refresh):
    samples = []
    for _ in range(args.runs + 1):
        start = time.perf_counter()
        refresh()
        samples.append(round(1000 * (time.perf_counter() - start), 2))
    counts = operation_counts(dash, refresh) | {"lines": count_lines(refresh)}
    warm = sorted(samples[1:])
    return {**vars(args), "cold_ms": samples[0], "warm_ms": {"p50": statistics.median(warm), "max": max(warm),
            **{f"p{p}": warm[math.ceil(len(warm) * p / 100) - 1] for p in (95, 99)}},
            "warm_counts": counts}


def _measure_chief(dash, args):
    import chat

    count = args.rows
    board = "\n".join(f"- workspace-{i:04} (#{i+1}, octo/app): review · on me · waiting for #22" for i in range(count))
    allow = dash.BoardAllow({f"workspace-{i:04}": ("github", "octo/app", f"#{i+1}", "head") for i in range(count)})
    name, ref = f"workspace-{count-1:04}", f"#{max(1, count-3)}"

    def prepare():
        seen = {"key": "sample", "board": None, "lines": {}, "context": {}}
        note = chat.board_note(f"Inspect {name} and {ref}", "sample", seen, (board, allow))
        assert f"- {name} (" in note and f"({ref}," in note

    return _sample(dash, args, prepare)


def measure(dash, args):
    if args.chief:
        return _measure_chief(dash, args)
    live = seed(dash, args.rows, args.unresolved, populated=args.populated, thumb_kib=args.thumb_kib, native=args.native)
    state = dash._stream_state()

    def refresh():
        if args.detail:
            if args.native:
                facts = dash.facts("ws-0")
                assert facts["puck"]["name"] == "ws-0" and facts["git"]["commits"] and facts["mr_live"]["pipeline"] == "success"
                return facts
            frame = dash.snapshot(full=True, live=live, only_name="ws-0")
            puck = next(p for p in frame["pucks"] if p["name"] == "ws-0")
            if args.thumb_kib:
                assert puck["mr"]["verify"]["thumbs"]
            return puck
        frame = dash._frame(True)
        assert len(frame["pucks"]) == args.rows
        assert len(frame["basement"]["trees"]) == args.rows + (min(4, args.rows) if args.native else 0)
        if args.thumb_kib:
            assert all(
                p["mr"]["verify"].get("screenshots")
                and "thumbs" not in p["mr"]["verify"]
                and "thumbs_hash" not in p["mr"]["verify"]
                for p in frame["pucks"]
            )
        return json.dumps(dash._encode_delta_frame(frame, state, with_trees=True))

    with ExitStack() as stack:
        stack.enter_context(patch.multiple(dash, host_metrics_now=lambda: None,
                                           mark_external=lambda rows: None))
        if args.native:
            import ade_basement

            panes = [{"handle": f"%{i}", "session": f"shell-{i}", "cwd": w["path"], "title": "", "cmd": "zsh",
                      "created": "1", "at": "1", "pid": ""} for i, (w, _) in enumerate(live.values())] if args.panes else []
            stack.enter_context(patch.multiple(ade_basement, panes=lambda cmd=False: panes, revive=lambda: None,
                                               _pane_agent_status=lambda *args: (None, None, None, False, False)))
            stack.enter_context(patch.object(ade_basement.external, "by_worktree_safe", lambda paths: {}))
            stack.enter_context(patch.object(dash, "mr_facts", lambda *args: {"pipeline": "success"}))
            stack.enter_context(patch.object(dash.greenlight, "verify_status", lambda *args: None))
        else:
            stack.enter_context(patch.object(dash, "live_agents", lambda **kw: live))
        return _sample(dash, args, refresh)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=300)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--unresolved", action="store_true")
    parser.add_argument("--native", action="store_true", help="include discovery of real linked worktrees")
    parser.add_argument("--panes", action="store_true", help="include one idle pane per linked worktree (requires --native)")
    parser.add_argument("--populated", action="store_true", help="seed saved cards and lifecycle data")
    parser.add_argument("--thumb-kib", type=int, default=0, help="size of the verification thumbnail in KiB (0-512)")
    parser.add_argument("--detail", action="store_true", help="just the full puck lookup used by page facts and suggestions")
    parser.add_argument("--chief", action="store_true", help="prepare a chat board note from the supplied rows")
    opts = parser.parse_args()
    if opts.rows < 1 or opts.runs < 1:
        parser.error("rows and runs must be positive")
    if opts.chief and any((opts.native, opts.panes, opts.populated, opts.detail, opts.thumb_kib, opts.unresolved)):
        parser.error("--chief accepts only --rows and --runs")
    if opts.native and opts.unresolved:
        parser.error("--native requires real repositories")
    if opts.panes and not opts.native:
        parser.error("--panes requires --native")
    if not 0 <= opts.thumb_kib <= 512:
        parser.error("thumb-kib must be between 0 and 512")
    with tempfile.TemporaryDirectory() as home:
        home = str(Path(home).resolve())
        for key in list(os.environ):
            if key.startswith("GIT_"):
                del os.environ[key]
        os.environ.update(GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=home)
        os.environ.pop("GREENLIGHT_ONLY", None)
        memory = Path(home) / "memory"
        memory.mkdir()
        os.environ.update(GREENLIGHT_MEMORY=str(memory), GREENLIGHT_HOME=home, HOME=home, GREENLIGHT_ME="octo", GREENLIGHT_ADE="native",
                          GREENLIGHT_TMUX_SOCKET=f"gl-test-{os.getpid()}", GREENLIGHT_USAGE="off")
        (Path(home) / "imported.json").write_text("{}")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import dash

        print(json.dumps(measure(dash, opts)))
