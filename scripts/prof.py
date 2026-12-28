#!/usr/bin/env python3
"""prof: pprof-style CPU, memory, macOS app, and span-trace profiler for Greenlight.

    prof.py py [opts] <script> [args...]   profile a Python script (cProfile + tracemalloc)
    prof.py app [opts]                     sample the running Greenlight macOS app (sample / heap)
    prof.py trace [--since 1h] [--run ID]  export diag spans to Perfetto/Chrome Trace JSON + top table
    prof.py diff <before> <after>          compare two saved .prof.json profiles (pprof -diff_base)
    prof.py list                           list saved local profiles

Profiles are saved locally under $GREENLIGHT_HOME/diag/profiles/ (mode 0600) and are never included
in `diag.py bundle` or `diag.py report`. Stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
import cProfile
import json
import math
import os
import pstats
import re
import runpy
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any, TypeGuard

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SAMPLE_LINE_RE = re.compile(r"^(?P<indent>[ +!:|]*)(?P<count>\d+)\s+(?P<rest>.+)$")
HEAP_ROW_RE = re.compile(
    r"^\s*(?P<count>\d+)\s+(?P<bytes>\d+)\s+(?P<avg>[\d.]+)\s+(?P<cls>.+?)\s*$"
)


def profiles_dir() -> Path:
    d = diag.home() / "diag" / "profiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_private_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fd, 0o600)
        fh.write(raw)


def _repo_rel(filename: str) -> tuple[str, bool]:
    if not filename or filename == "~" or (filename.startswith("<") and filename.endswith(">")):
        return filename, False
    p = Path(filename)
    try:
        if not p.is_absolute() and not p.exists():
            return filename, False
        return str(p.resolve().relative_to(REPO_ROOT)), True
    except (OSError, ValueError):
        return filename, False


def _top_functions(rows: list[dict[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    """Retain the deduplicated union of top `limit` by self_s and top `limit` by cum_s."""
    by_self = sorted(rows, key=lambda r: (-float(r["self_s"]), -float(r["cum_s"])))
    by_cum = sorted(rows, key=lambda r: (-float(r["cum_s"]), -float(r["self_s"])))
    seen: set[int] = set()
    kept: list[dict[str, Any]] = []
    for r in (*by_self[:limit], *by_cum[:limit]):
        rid = id(r)
        if rid not in seen:
            seen.add(rid)
            kept.append(r)
    kept.sort(key=lambda r: (-float(r["self_s"]), -float(r["cum_s"])))
    return kept


def _resolve_script(target: str) -> Path:
    p = Path(target)
    if p.exists():
        return p.resolve()
    cand = HERE / target
    if cand.exists():
        return cand.resolve()
    if not target.endswith(".py"):
        cand_py = HERE / f"{target}.py"
        if cand_py.exists():
            return cand_py.resolve()
    raise SystemExit(f"prof.py: script not found: {target}")


# ---- Python profiling (cProfile + tracemalloc)


def _extract_cprofile(
    profiler: cProfile.Profile, *, ours_only: bool = False
) -> tuple[list[dict[str, Any]], float, int]:
    stats = pstats.Stats(profiler)
    rows: list[dict[str, Any]] = []
    total_cpu = 0.0
    total_calls = 0
    for (filename, lineno, funcname), (cc, nc, tt, ct, _callers) in stats.stats.items():  # type: ignore[attr-defined]
        total_cpu += tt
        total_calls += nc
        short, ours = _repo_rel(filename)
        if ours_only and not ours:
            continue
        rows.append(
            {
                "func": f"{short}:{lineno}:{funcname}",
                "file": short,
                "line": lineno,
                "name": funcname,
                "calls": nc,
                "prim_calls": cc,
                "self_s": round(tt, 6),
                "cum_s": round(ct, 6),
                "ours": ours,
            }
        )
    rows.sort(key=lambda r: (-r["self_s"], -r["cum_s"]))
    return rows, round(total_cpu, 6), total_calls


def _extract_allocs(
    snapshot: tracemalloc.Snapshot, *, ours_only: bool = False, limit: int = 40
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for stat in snapshot.statistics("lineno"):
        frame = stat.traceback[0]
        short, ours = _repo_rel(frame.filename)
        if ours_only and not ours:
            continue
        out.append(
            {
                "site": f"{short}:{frame.lineno}",
                "file": short,
                "line": frame.lineno,
                "bytes": stat.size,
                "count": stat.count,
                "ours": ours,
            }
        )
        if len(out) >= limit:
            break
    return out


def _speedscope_doc(
    name: str,
    unit: str,
    frames: list[dict[str, Any]],
    samples: list[list[int]],
    weights: list[Any],
    end_value: Any,
) -> dict[str, Any]:
    return {
        "$schema": "https://www.speedscope.app/file-format-schema.json",
        "shared": {"frames": frames},
        "profiles": [
            {
                "type": "sampled",
                "name": name,
                "unit": unit,
                "startValue": 0,
                "endValue": end_value,
                "samples": samples,
                "weights": weights,
            }
        ],
    }


_CProfKey = tuple[str, int, str]


def _cprofile_top_callers(
    raw_stats: dict[_CProfKey, Any],
    key: _CProfKey,
    path: list[_CProfKey],
    *,
    use_self: bool,
    limit: int = 8,
) -> tuple[list[tuple[_CProfKey, float]], float]:
    entry = raw_stats.get(key)
    callers = entry[4] if entry else {}
    t_idx = 2 if use_self else 3
    timed = [
        (ck, float(cv[t_idx]))
        for ck, cv in callers.items()
        if ck not in path and float(cv[t_idx]) > 0
    ]
    total_w = sum(w for _, w in timed)
    if total_w > 0:
        timed.sort(key=lambda item: -item[1])
        return timed[:limit], total_w
    counted = [
        (ck, float(cv[1]))
        for ck, cv in callers.items()
        if ck not in path and float(cv[1]) > 0
    ]
    total_c = sum(w for _, w in counted)
    counted.sort(key=lambda item: -item[1])
    return counted[:limit], total_c


def _speedscope_from_cprofile(
    name: str,
    profiler: cProfile.Profile,
    *,
    ours_only: bool = False,
    max_depth: int = 32,
    max_samples: int = 2000,
) -> dict[str, Any]:
    """Build a Speedscope sampled flamegraph from cProfile's caller/callee graph (proportional edge attribution)."""
    raw_stats: dict[_CProfKey, Any] = pstats.Stats(profiler).stats  # type: ignore[attr-defined]
    min_weight = max(sum(float(v[2]) for v in raw_stats.values()) * 1e-4, 1e-6)
    rel_cache: dict[str, tuple[str, bool]] = {}
    frame_idx: dict[_CProfKey, int] = {}
    frames: list[dict[str, Any]] = []
    merged: dict[tuple[int, ...], float] = {}

    def _frame_info(key: _CProfKey) -> tuple[bool, dict[str, Any]]:
        fn, ln, funcname = key
        if fn not in rel_cache:
            rel_cache[fn] = _repo_rel(fn)
        short, ours = rel_cache[fn]
        return ours, {"name": funcname, "file": short, "line": ln}

    def _emit(path: list[_CProfKey], weight: float) -> None:
        if weight <= 0:
            return
        stack_keys = [k for k in reversed(path) if not ours_only or _frame_info(k)[0]]
        if not stack_keys:
            return
        idxs: list[int] = []
        for k in stack_keys:
            if k not in frame_idx:
                frame_idx[k] = len(frames)
                frames.append(_frame_info(k)[1])
            idxs.append(frame_idx[k])
        key_t = tuple(idxs)
        if key_t not in merged and len(merged) >= max_samples:
            key_t = (idxs[-1],)
        merged[key_t] = merged.get(key_t, 0.0) + weight

    def _walk(key: _CProfKey, path: list[_CProfKey], weight: float) -> None:
        if len(merged) >= max_samples or len(path) >= max_depth or weight < min_weight:
            _emit(path, weight)
            return
        cands, total_w = _cprofile_top_callers(
            raw_stats, key, path, use_self=(len(path) == 1)
        )
        if total_w <= 0:
            _emit(path, weight)
            return
        kept_w = 0.0
        for ck, cw in cands:
            kept_w += cw
            _walk(ck, [*path, ck], weight * (cw / total_w))
        if total_w > kept_w:
            _emit(path, weight * ((total_w - kept_w) / total_w))

    leaves = sorted(
        ((k, float(v[2])) for k, v in raw_stats.items() if float(v[2]) > 0),
        key=lambda item: -item[1],
    )
    for k, self_s in leaves:
        _walk(k, [k], self_s)

    samples = [list(k) for k in merged]
    weights = [round(v, 6) for v in merged.values()]
    return _speedscope_doc(name, "seconds", frames, samples, weights, round(sum(weights), 6))


def _speedscope_from_rows(
    name: str, rows: list[dict[str, Any]], unit: str = "seconds"
) -> dict[str, Any]:
    """Build a Speedscope sampled/evented-compatible JSON profile from flat or stack samples."""
    frames: list[dict[str, Any]] = []
    samples: list[list[int]] = []
    weights: list[float] = []
    for r in rows:
        w = float(r.get("self_s", 0.0))
        if w <= 0:
            continue
        idx = len(frames)
        frames.append(
            {
                "name": r.get("name") or r.get("func", "unknown"),
                "file": r.get("file", ""),
                "line": r.get("line", 0),
            }
        )
        samples.append([idx])
        weights.append(round(w, 6))
    return _speedscope_doc(name, unit, frames, samples, weights, round(sum(weights), 6))


def _exec_profiled(args: argparse.Namespace) -> int:
    """Internal subprocess entrypoint that runs the target script under cProfile + tracemalloc."""
    script_path = Path(args.script).resolve()
    out_file = Path(args.result_file)
    sys.argv = [str(script_path), *args.script_args]
    script_dir = str(script_path.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    profiler = cProfile.Profile()
    mem_on = bool(args.mem)
    if mem_on:
        tracemalloc.start(10)
    t0 = time.monotonic()
    cpu0 = time.process_time()
    exit_code = 0
    profiler.enable()
    try:
        runpy.run_path(str(script_path), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            exit_code = int(code)
        elif code is None:
            exit_code = 0
        else:
            print(code, file=sys.stderr)
            exit_code = 1
    except BaseException:
        exit_code = 1
        raise
    finally:
        profiler.disable()
        wall_s = round(time.monotonic() - t0, 6)
        cpu_s = round(time.process_time() - cpu0, 6)
        current_b, peak_b = (0, 0)
        allocs: list[dict[str, Any]] = []
        if mem_on:
            current_b, peak_b = tracemalloc.get_traced_memory()
            snap = tracemalloc.take_snapshot()
            tracemalloc.stop()
            allocs = _extract_allocs(snap, ours_only=args.ours)
        rows, profiled_s, total_calls = _extract_cprofile(profiler, ours_only=args.ours)
        payload = {
            "kind": "py",
            "ts": round(time.time(), 3),
            "v": diag.version(),
            "target": _repo_rel(str(script_path))[0],
            "exit_code": exit_code,
            "wall_s": wall_s,
            "cpu_s": cpu_s,
            "profiled_s": profiled_s,
            "total_calls": total_calls,
            "mem_current_b": current_b,
            "mem_peak_b": peak_b,
            "functions": _top_functions(rows),
            "allocs": allocs,
            "speedscope": _speedscope_from_cprofile(
                f"py:{script_path.name}", profiler, ours_only=args.ours
            ),
        }
        _write_private_json(out_file, payload)
    return exit_code


def _cmd_py(args: argparse.Namespace) -> int:
    script = _resolve_script(args.script)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_path = (
        Path(args.out)
        if args.out
        else profiles_dir() / f"py-{script.stem}-{stamp}.prof.json"
    )
    with tempfile.NamedTemporaryFile(suffix=".prof.json", delete=False) as tf:
        tmp_result = Path(tf.name)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_exec",
        "--result-file",
        str(tmp_result),
    ]
    if args.mem:
        cmd.append("--mem")
    if args.ours:
        cmd.append("--ours")
    cmd.extend(["--", str(script), *args.script_args])

    try:
        proc = subprocess.run(
            cmd,
            check=False,
            stdout=sys.stderr if args.json else None,
        )
        if not tmp_result.exists() or tmp_result.stat().st_size == 0:
            raise SystemExit(
                f"prof.py: target exited ({proc.returncode}) without writing profile"
            )
        data = json.loads(tmp_result.read_text(encoding="utf-8"))
    finally:
        tmp_result.unlink(missing_ok=True)

    speedscope = data.pop("speedscope", None)
    if not isinstance(speedscope, dict):
        speedscope = _speedscope_from_rows(f"py:{script.name}", data.get("functions", []))
    _write_private_json(out_path, data)
    speedscope_path = out_path.with_suffix(".speedscope.json")
    _write_private_json(speedscope_path, speedscope)
    data["profile_path"] = str(out_path)
    data["speedscope_path"] = str(speedscope_path)

    if args.json:
        print(json.dumps(data, indent=2))
    else:
        _print_py_report(data, top=args.top, sort_by=args.sort)
    return int(data.get("exit_code", 0))


def _print_py_report(data: dict[str, Any], *, top: int, sort_by: str) -> None:
    wall = data.get("wall_s", 0.0)
    cpu = data.get("cpu_s", 0.0)
    peak_mb = data.get("mem_peak_b", 0) / (1024 * 1024)
    print(
        f"Target: {data.get('target')}  exit={data.get('exit_code')}  "
        f"wall={wall:.3f}s  cpu={cpu:.3f}s  calls={data.get('total_calls', 0)}  "
        f"peak_mem={peak_mb:.2f} MiB"
    )
    funcs = list(data.get("functions", []))
    key = "cum_s" if sort_by == "cum" else "self_s"
    funcs.sort(key=lambda r: (-r.get(key, 0.0), -r.get("self_s", 0.0)))
    # Older profiles have no profiled_s; their cpu_s holds the cProfile total.
    denom = max(float(data.get("profiled_s") or cpu), 1e-9)
    print(f"\nTop {min(top, len(funcs))} functions (by {sort_by}, cProfile wall time):")
    print(f"{'self_s':>8} {'self%':>6} {'cum_s':>8} {'calls':>9}  function")
    for r in funcs[:top]:
        pct = (r["self_s"] / denom) * 100.0
        print(
            f"{r['self_s']:8.4f} {pct:5.1f}% {r['cum_s']:8.4f} "
            f"{r['calls']:9d}  {r['func']}"
        )
    allocs = data.get("allocs", [])
    if allocs:
        print(f"\nTop {min(10, len(allocs))} allocation sites:")
        print(f"{'KiB':>9} {'blocks':>8}  site")
        for a in allocs[:10]:
            print(f"{a['bytes'] / 1024:9.1f} {a['count']:8d}  {a['site']}")
    print(f"\nSaved: {data.get('profile_path')}")
    print(f"Flamegraph (Speedscope): {data.get('speedscope_path')}")


# ---- macOS app profiling (sample + heap)


def _collapse_sample_leaves(
    collapsed: dict[str, int],
) -> tuple[dict[str, int], dict[str, int]]:
    children_sum: dict[str, int] = {}
    for path_key, cnt in collapsed.items():
        if ";" in path_key:
            parent = path_key.rsplit(";", 1)[0]
            children_sum[parent] = children_sum.get(parent, 0) + cnt
    leaf_stacks: dict[str, int] = {}
    self_counts: dict[str, int] = {}
    for path_key, cnt in collapsed.items():
        self_cnt = max(0, cnt - children_sum.get(path_key, 0))
        if self_cnt > 0:
            leaf_stacks[path_key] = self_cnt
            leaf_sym = path_key.rsplit(";", 1)[-1]
            self_counts[leaf_sym] = self_counts.get(leaf_sym, 0) + self_cnt
    return leaf_stacks, self_counts


def parse_sample_output(text: str) -> dict[str, Any]:
    """Parse macOS `sample` call-graph text into collapsed stacks and flat symbol counts."""
    in_graph = False
    stack: list[tuple[int, str]] = []
    cum_counts: dict[str, int] = {}
    collapsed: dict[str, int] = {}
    total_samples = 0

    for line in text.splitlines():
        if line.startswith("Call graph:"):
            in_graph = True
            continue
        if not in_graph:
            continue
        if line.startswith(("Total number in stack", "Sort by top")):
            break
        m = SAMPLE_LINE_RE.match(line)
        if not m:
            continue
        depth = len(m.group("indent"))
        count = int(m.group("count"))
        sym = _clean_sample_symbol(m.group("rest"))
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if not stack and sym.startswith("Thread_"):
            total_samples += count
        stack.append((depth, sym))
        if not sym.startswith("Thread_"):
            cum_counts[sym] = cum_counts.get(sym, 0) + count
        path_syms = [s for _, s in stack if not s.startswith("Thread_")]
        if path_syms:
            key = ";".join(path_syms)
            collapsed[key] = collapsed.get(key, 0) + count

    leaf_stacks, self_counts = _collapse_sample_leaves(collapsed)
    all_syms = set(self_counts) | set(cum_counts)
    functions: list[dict[str, Any]] = [
        {
            "func": s,
            "name": s,
            "file": "",
            "line": 0,
            "self_s": float(self_counts.get(s, 0)),
            "cum_s": float(cum_counts.get(s, 0)),
            "calls": cum_counts.get(s, 0),
        }
        for s in all_syms
    ]
    return {
        "total_samples": total_samples or sum(self_counts.values()),
        "functions": _top_functions(functions),
        "collapsed": leaf_stacks,
    }


def _clean_sample_symbol(raw: str) -> str:
    # Strip trailing address/offset clutter, including grouped offsets/addresses and
    # unresolved `load address 0x...` trailers:
    #   "(in App) + 48 [0x104a...]"
    #   "(in libsystem_kernel.dylib) + 8,16  [0x19cbcf50c,0x19cbcf514]"
    #   "(in App) + 8,16,...  [0x19cbcf50c,0x19cbcf514,...]"
    #   "???  (in Greenlight)  load address 0x104a00000 + 0x1234  [0x104a01234]"
    s = re.sub(
        r"\s*\[0x[0-9a-fA-F]+(?:\s*,\s*(?:0x[0-9a-fA-F]+|\.\.\.))*\]\s*$",
        "",
        raw.strip(),
    )
    s = re.sub(
        r"\s+\+\s+(?:0x[0-9a-fA-F]+|\d+)(?:\s*,\s*(?:0x[0-9a-fA-F]+|\d+|\.\.\.))*\s*$",
        "",
        s,
    )
    s = re.sub(r"\s+load address\s+0x[0-9a-fA-F]+\s*$", "", s)
    return s.strip()


def _speedscope_from_collapsed(name: str, collapsed: dict[str, int]) -> dict[str, Any]:
    frame_idx: dict[str, int] = {}
    frames: list[dict[str, Any]] = []
    samples: list[list[int]] = []
    weights: list[int] = []
    for stack_key, weight in collapsed.items():
        if weight <= 0:
            continue
        idxs: list[int] = []
        for sym in stack_key.split(";"):
            if sym not in frame_idx:
                frame_idx[sym] = len(frames)
                frames.append({"name": sym})
            idxs.append(frame_idx[sym])
        samples.append(idxs)
        weights.append(weight)
    return _speedscope_doc(name, "none", frames, samples, weights, sum(weights))


def parse_heap_output(text: str, limit: int = 25) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = HEAP_ROW_RE.match(line)
        if not m:
            continue
        rows.append(
            {
                "site": m.group("cls"),
                "count": int(m.group("count")),
                "bytes": int(m.group("bytes")),
            }
        )
        if len(rows) >= limit:
            break
    return rows


def _find_app_pid(name: str) -> int:
    proc = subprocess.run(
        ["pgrep", "-x", name], capture_output=True, text=True, check=False
    )
    pids = [int(x) for x in proc.stdout.split() if x.isdigit()]
    if not pids:
        raise SystemExit(
            f"prof.py: no running process named {name!r} (pass --pid explicitly)"
        )
    return pids[0]


def _pid_process_name(pid: int) -> str:
    proc = subprocess.run(
        ["ps", "-p", str(pid), "-o", "comm="],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return ""
    raw = proc.stdout.strip()
    return Path(raw).name if raw else ""


def _cmd_app(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        raise SystemExit("prof.py app: macOS only (requires `sample` / `heap`)")
    if args.pid:
        pid = args.pid
        proc_name = args.name or _pid_process_name(pid) or f"pid-{pid}"
    else:
        proc_name = args.name or "Greenlight"
        pid = _find_app_pid(proc_name)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", proc_name).strip("_") or f"pid-{pid}"
    proc = subprocess.run(
        ["sample", str(pid), str(args.secs), "-mayDie"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"prof.py app: `sample` failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    parsed = parse_sample_output(proc.stdout)
    sample_warning = ""
    combined_out = proc.stdout + "\n" + proc.stderr
    if parsed["total_samples"] == 0 and "failed to get thread state" in combined_out:
        sample_warning = (
            "macOS blocked thread-state sampling (Hardened Runtime / missing "
            "com.apple.security.get-task-allow). Run with `sudo`, use "
            "`xcrun xctrace record --template 'Time Profiler' --attach ...`, "
            "or profile a GREENLIGHT_DEV build."
        )
    heap_rows: list[dict[str, Any]] = []
    if args.heap:
        hp = subprocess.run(
            ["heap", "-s", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if hp.returncode == 0:
            heap_rows = parse_heap_output(hp.stdout)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_path = (
        Path(args.out)
        if args.out
        else profiles_dir() / f"app-{safe_name}-{stamp}.prof.json"
    )
    payload = {
        "kind": "app",
        "ts": round(time.time(), 3),
        "v": diag.version(),
        "target": f"{proc_name} (pid={pid})",
        "wall_s": float(args.secs),
        "cpu_s": float(parsed["total_samples"]),
        "total_samples": parsed["total_samples"],
        "warning": sample_warning,
        "functions": parsed["functions"],
        "allocs": heap_rows,
    }
    _write_private_json(out_path, payload)
    speedscope_path = out_path.with_suffix(".speedscope.json")
    _write_private_json(
        speedscope_path,
        _speedscope_from_collapsed(f"app:{proc_name}", parsed["collapsed"]),
    )
    payload["profile_path"] = str(out_path)
    payload["speedscope_path"] = str(speedscope_path)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_app_report(payload, top=args.top)
    return 0


def _print_app_report(data: dict[str, Any], *, top: int) -> None:
    total = max(float(data.get("total_samples", 0)), 1.0)
    print(
        f"Target: {data.get('target')}  duration={data.get('wall_s')}s  "
        f"samples={int(data.get('total_samples', 0))}"
    )
    if data.get("warning"):
        print(f"Note: {data['warning']}")
    funcs = data.get("functions", [])
    print(f"\nTop {min(top, len(funcs))} sampled frames (by self samples):")
    print(f"{'self':>7} {'self%':>6} {'cum':>7}  symbol")
    for r in funcs[:top]:
        pct = (r["self_s"] / total) * 100.0
        print(f"{int(r['self_s']):7d} {pct:5.1f}% {int(r['cum_s']):7d}  {r['func']}")
    allocs = data.get("allocs", [])
    if allocs:
        print(f"\nTop {min(15, len(allocs))} heap classes:")
        print(f"{'KiB':>10} {'count':>9}  class")
        for a in allocs[:15]:
            print(f"{a['bytes'] / 1024:10.1f} {a['count']:9d}  {a['site']}")
    print(f"\nSaved: {data.get('profile_path')}")
    print(f"Flamegraph (Speedscope): {data.get('speedscope_path')}")


# ---- Cross-process span trace (events.jsonl + app.jsonl -> Perfetto / Chrome Trace JSON)

_DWELL_KINDS = frozenset({"step_move", "flow", "round", "checkin"})
_DWELL_SSH_VERBS = frozenset({"shell", "dash.stream"})


def _is_dwell_event(event: dict[str, Any]) -> bool:
    """Return True for lifecycle/human dwell, queue-wait, or persistent-session events whose `secs` is not an execution span."""
    kind = event.get("kind")
    return (
        kind in _DWELL_KINDS
        or (kind == "microtick" and event.get("op") == "enqueue")
        or (kind == "ssh_exit" and event.get("verb") in _DWELL_SSH_VERBS)
    )


def build_trace(
    events: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    include_dwell: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert diag span events into Chrome Trace events and a hotspot summary table."""
    trace_events: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {}

    for e in events:
        if run_id and e.get("run") != run_id:
            continue
        if not include_dwell and _is_dwell_event(e):
            continue
        secs = e.get("secs")
        ts = e.get("ts")
        if not _is_finite_number(secs) or not _is_finite_number(ts):
            continue
        label = str(e.get("kind", "span")) + "".join(
            f".{e[k]}" for k in ("tool", "name", "gate", "verb") if k in e
        )
        groups.setdefault(label, []).append(e)
        dur_us = max(int(secs * 1_000_000), 1)
        start_us = int((ts - secs) * 1_000_000)
        safe_args = {
            k: v
            for k, v in e.items()
            if k in ("ok", "rc", "err", "msg_class", "run", "comp", "op", "page")
        }
        trace_events.append(
            {
                "name": label,
                "cat": str(e.get("comp", "greenlight")),
                "ph": "X",
                "ts": start_us,
                "dur": dur_us,
                "pid": str(e.get("comp", "greenlight")),
                "tid": str(e.get("run") or e.get("pid") or "main"),
                "args": safe_args,
            }
        )

    summary: list[dict[str, Any]] = []
    grand_total = sum(
        sum(float(x["secs"]) for x in evs) for evs in groups.values()
    ) or 1e-9
    for label, evs in groups.items():
        vals = sorted(float(x["secs"]) for x in evs)
        tot = sum(vals)
        fails = sum(1 for x in evs if diag.failed(x))
        summary.append(
            {
                "span": label,
                "n": len(vals),
                "total_s": round(tot, 3),
                "pct": round((tot / grand_total) * 100.0, 1),
                "p50_s": diag.pct(vals, 0.5),
                "p95_s": diag.pct(vals, 0.95),
                "max_s": round(vals[-1], 3),
                "fail_pct": round((fails / len(vals)) * 100.0, 1),
            }
        )
    summary.sort(key=lambda r: (-r["total_s"], -r["p95_s"]))
    return trace_events, summary


def _cmd_trace(args: argparse.Namespace) -> int:
    after = diag.since(args.since) if args.since else 0
    events = diag.read(after=after)
    trace_events, summary = build_trace(
        events, run_id=args.run, include_dwell=args.include_dwell
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    suffix = f"-{args.run}" if args.run else ""
    out_path = (
        Path(args.out)
        if args.out
        else profiles_dir() / f"trace{suffix}-{stamp}.trace.json"
    )
    _write_private_json(out_path, {"traceEvents": trace_events})
    result = {
        "spans": len(trace_events),
        "since": args.since,
        "run": args.run,
        "trace_path": str(out_path),
        "hotspots": summary[: args.top],
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Exported {len(trace_events)} spans -> {out_path}\n"
            f"(Open in https://ui.perfetto.dev or chrome://tracing)\n"
        )
        print(
            f"{'total_s':>8} {'share':>6} {'n':>6} {'p50_s':>7} {'p95_s':>7} "
            f"{'max_s':>7} {'fail%':>6}  span"
        )
        for r in summary[: args.top]:
            print(
                f"{r['total_s']:8.3f} {r['pct']:5.1f}% {r['n']:6d} "
                f"{r['p50_s']:7.3f} {r['p95_s']:7.3f} {r['max_s']:7.3f} "
                f"{r['fail_pct']:5.1f}%  {r['span']}"
            )
    return 0


# ---- Profile diff (pprof -diff_base equivalent)


def _diff_func_key(entry: dict[str, Any]) -> str:
    file_name = entry.get("file") or ""
    fn_name = entry.get("name") or ""
    if file_name and fn_name:
        return f"{file_name}:{fn_name}"
    return str(entry.get("func", "unknown"))


def _is_finite_number(val: Any) -> TypeGuard[int | float]:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return False
    try:
        return math.isfinite(float(val))
    except OverflowError:
        return False


def _sum_entries(
    items: list[dict[str, Any]], key_fn: Any, field: str
) -> dict[str, float]:
    totals: dict[str, float] = {}
    for item in items:
        k = key_fn(item)
        totals[k] = totals.get(k, 0.0) + float(item.get(field, 0.0))
    return totals


def diff_profiles(
    before: dict[str, Any], after: dict[str, Any], *, by: str = "self"
) -> dict[str, Any]:
    if by == "alloc":
        b_map = _sum_entries(
            before.get("allocs", []), lambda a: str(a.get("site", "unknown")), "bytes"
        )
        a_map = _sum_entries(
            after.get("allocs", []), lambda a: str(a.get("site", "unknown")), "bytes"
        )
        unit = "bytes"
    else:
        field = "cum_s" if by == "cum" else "self_s"
        b_map = _sum_entries(before.get("functions", []), _diff_func_key, field)
        a_map = _sum_entries(after.get("functions", []), _diff_func_key, field)
        unit = "samples" if before.get("kind") == "app" else "s"

    rows: list[dict[str, Any]] = []
    for key in set(b_map) | set(a_map):
        bv = b_map.get(key, 0.0)
        av = a_map.get(key, 0.0)
        delta = av - bv
        if abs(delta) < 1e-6:
            continue
        pct = ((delta / bv) * 100.0) if bv > 0 else None
        rows.append(
            {
                "key": key,
                "before": round(bv, 6),
                "after": round(av, 6),
                "delta": round(delta, 6),
                "pct": round(pct, 1) if pct is not None else None,
            }
        )
    rows.sort(key=lambda r: -abs(r["delta"]))
    wall_before = float(before.get("wall_s", 0.0))
    wall_after = float(after.get("wall_s", 0.0))
    cpu_before = float(before.get("cpu_s", 0.0))
    cpu_after = float(after.get("cpu_s", 0.0))
    return {
        "by": by,
        "unit": unit,
        "wall_before": wall_before,
        "wall_after": wall_after,
        "wall_delta": round(wall_after - wall_before, 6),
        "cpu_before": cpu_before,
        "cpu_after": cpu_after,
        "cpu_delta": round(cpu_after - cpu_before, 6),
        "mem_peak_delta_b": int(after.get("mem_peak_b", 0))
        - int(before.get("mem_peak_b", 0)),
        "rows": rows,
    }


def _load_profile(path_str: str) -> dict[str, Any]:
    path = Path(path_str)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(
            f"prof.py diff: cannot read {path_str}: {exc.strerror or exc}"
        ) from None
    except ValueError as exc:
        raise SystemExit(f"prof.py diff: invalid JSON in {path_str}: {exc}") from None
    if not isinstance(data, dict):
        raise SystemExit(f"prof.py diff: expected JSON object in {path_str}")
    for list_field, num_keys in (
        ("functions", ("self_s", "cum_s")),
        ("allocs", ("bytes",)),
    ):
        if list_field in data:
            val = data[list_field]
            if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
                raise SystemExit(
                    f"prof.py diff: '{list_field}' must be a list of objects in {path_str}"
                )
            for item in val:
                for nk in num_keys:
                    if nk in item and not _is_finite_number(item[nk]):
                        raise SystemExit(
                            f"prof.py diff: '{list_field}[].{nk}' must be a finite number in {path_str}"
                        )
    for num_field in ("wall_s", "cpu_s", "mem_peak_b"):
        if num_field in data and not _is_finite_number(data[num_field]):
            raise SystemExit(
                f"prof.py diff: '{num_field}' must be a finite number in {path_str}"
            )
    return data


def _cmd_diff(args: argparse.Namespace) -> int:
    before = _load_profile(args.before)
    after = _load_profile(args.after)
    res = diff_profiles(before, after, by=args.by)
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    print(
        f"Diff ({res['by']}, unit={res['unit']}): "
        f"wall {res['wall_before']:.3f}s -> {res['wall_after']:.3f}s ({res['wall_delta']:+.3f}s), "
        f"cpu {res['cpu_before']:.3f} -> {res['cpu_after']:.3f} ({res['cpu_delta']:+.3f})"
    )
    print(f"\nTop {min(args.top, len(res['rows']))} changes:")
    print(f"{'before':>10} {'after':>10} {'delta':>10} {'chg':>8}  symbol/site")
    for r in res["rows"][: args.top]:
        chg = f"{r['pct']:+.1f}%" if r["pct"] is not None else "new"
        print(f"{r['before']:10.4f} {r['after']:10.4f} {r['delta']:+10.4f} {chg:>8}  {r['key']}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    pdir = profiles_dir()
    found: list[tuple[float, int, Path]] = []
    for p in pdir.glob("*.json"):
        with contextlib.suppress(OSError):
            st = p.stat()
            found.append((st.st_mtime, st.st_size, p))
    found.sort(key=lambda item: item[0], reverse=True)
    items: list[dict[str, Any]] = []
    for _mtime, size, f in found[: args.limit]:
        meta: dict[str, Any] = {
            "path": str(f),
            "name": f.name,
            "size_kb": round(size / 1024, 1),
        }
        if f.name.endswith(".prof.json"):
            with contextlib.suppress(OSError, ValueError):
                d = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    meta["kind"] = d.get("kind")
                    meta["target"] = d.get("target")
                    meta["wall_s"] = d.get("wall_s")
        items.append(meta)
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print(f"No profiles in {pdir}")
        return 0
    for it in items:
        extra = (
            f"  [{it.get('kind')}] {it.get('target')} ({it.get('wall_s')}s)"
            if "kind" in it
            else ""
        )
        print(f"{it['size_kb']:7.1f} KiB  {it['name']}{extra}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="prof.py",
        description="pprof-style CPU, memory, macOS app, and span-trace profiler for Greenlight",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    py = sub.add_parser("py", help="Profile a Python script with cProfile + tracemalloc")
    py.add_argument("--top", type=int, default=20, help="Rows to print (default: 20)")
    py.add_argument(
        "--sort", choices=("self", "cum"), default="self", help="Sort by self or cum time"
    )
    py.add_argument(
        "--ours", action="store_true", help="Only include frames inside this repo"
    )
    py.add_argument(
        "--mem",
        action="store_true",
        help="Also enable tracemalloc allocation profiling (adds CPU overhead)",
    )
    py.add_argument("--out", help="Output .prof.json path")
    py.add_argument("--json", action="store_true", help="Emit JSON on stdout")
    py.add_argument("script", help="Script name (in scripts/) or path")
    py.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments for script")

    app = sub.add_parser("app", help="Sample the running Greenlight macOS app")
    app.add_argument("--secs", type=int, default=10, help="Sample duration in seconds")
    app.add_argument("--pid", type=int, help="Explicit PID to sample")
    app.add_argument(
        "--name",
        default=None,
        help="Process name (default: Greenlight when --pid is omitted)",
    )
    app.add_argument("--heap", action="store_true", help="Also capture `heap -s` class counts")
    app.add_argument("--top", type=int, default=20, help="Rows to print")
    app.add_argument("--out", help="Output .prof.json path")
    app.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    tr = sub.add_parser("trace", help="Export diag spans to Perfetto/Chrome Trace JSON")
    tr.add_argument("--since", default="1h", help="Lookback window (e.g. 30m, 2h, 7d)")
    tr.add_argument("--run", help="Filter to a single diag run ID")
    tr.add_argument("--top", type=int, default=20, help="Hotspot rows to print")
    tr.add_argument(
        "--include-dwell",
        action="store_true",
        help="Include lifecycle/human dwell, queue-wait, and persistent-session events (step_move, flow, round, checkin, microtick enqueue, ssh_exit.shell/dash.stream)",
    )
    tr.add_argument("--out", help="Output .trace.json path")
    tr.add_argument("--json", action="store_true", help="Emit JSON on stdout")

    df = sub.add_parser("diff", help="Compare two saved .prof.json profiles")
    df.add_argument("before", help="Baseline .prof.json")
    df.add_argument("after", help="After .prof.json")
    df.add_argument("--by", choices=("self", "cum", "alloc"), default="self")
    df.add_argument("--top", type=int, default=20)
    df.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="List saved local profiles")
    ls.add_argument("--limit", type=int, default=30)
    ls.add_argument("--json", action="store_true")

    return p


def _parse_exec_args(argv: list[str]) -> argparse.Namespace:
    ep = argparse.ArgumentParser(prog="prof.py _exec")
    ep.add_argument("--result-file", required=True)
    ep.add_argument("--mem", action="store_true")
    ep.add_argument("--ours", action="store_true")
    ep.add_argument("script")
    ep.add_argument("script_args", nargs=argparse.REMAINDER)
    return ep.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    diag.install("prof")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "_exec":
        return _exec_profiled(_parse_exec_args(raw_argv[1:]))
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.cmd == "py":
        return _cmd_py(args)
    if args.cmd == "app":
        return _cmd_app(args)
    if args.cmd == "trace":
        return _cmd_trace(args)
    if args.cmd == "diff":
        return _cmd_diff(args)
    if args.cmd == "list":
        return _cmd_list(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
