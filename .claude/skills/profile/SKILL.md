---
name: profile
description: Profile Greenlight's Python scripts, macOS Swift app, and cross-process diagnostic spans using `scripts/prof.py` (pprof-style CPU, memory, and Perfetto trace profiling) to find hot spots and verify optimizations. Use when asked to "profile", "find bottlenecks", "find hot spots", "speed up", "optimize performance", "reduce memory/CPU", "investigate slowness or hangs", or compare before/after performance with `prof.py diff`.
---

# Profiling & Optimizing Greenlight

Use `scripts/prof.py` (Greenlight's stdlib `pprof`-style profiler) to measure before changing code, pinpoint the real hot spot across Python, Swift, and subprocesses, and prove the optimization worked with a before/after diff.

> [!IMPORTANT]
> Profiles live locally in `$GREENLIGHT_HOME/diag/profiles/` (mode `0600`) and may contain local file paths or symbol names. Never commit them and never attach them to `diag.py bundle` or bug reports.

## Step 1: Find where time actually goes (Macro -> Micro)

Never guess the bottleneck. Start with the diagnostic trail and cross-process span trace:

```bash
python3 scripts/prof.py trace --since 24h --top 25
python3 scripts/diag.py summary --since 24h
```

Look at the `total_s`, `share`, `p95_s`, and `max_s` columns:
- **Subprocess-heavy (`cmd.git`, `cmd.gh`, `cmd.glab`, `cmd.ssh`, `cmd.orca`)**: wall time is dominated by external commands. Look for redundant calls, serial loops that can be parallelized, missing caches, or overly broad queries. Open the generated `.trace.json` in [ui.perfetto.dev](https://ui.perfetto.dev/) to see serial vs. overlapping spans for a specific `--run ID`.
- **Python script slow (`dash.*`, `scan`, `audit`, `orchestrate`)**: drill in with `prof.py py`.
- **Mac app sluggish or hanging (`hang`, `ssh_exit`, high `cpu_pct`/`footprint_mb` in `diag.py summary`)**: drill in with `prof.py app`.
- **UI/dashboard/terminal jank**: run `make perf` to see synthetic JS/WebKit timings and memory.

## Step 2: Profile the target layer

### Python scripts (`scripts/*.py`)

Run any script under `cProfile` (and optionally `--mem` for `tracemalloc` allocation profiling — keep `--mem` off when measuring CPU so allocation hooks don't distort timings):

```bash
# Profile CPU, highlighting Greenlight's own frames (--ours)
python3 scripts/prof.py py --ours --out /tmp/before.prof.json scripts/dash.py -- trees

# Sort by cumulative time to see high-level callers instead of leaf functions
python3 scripts/prof.py py --sort cum --ours scripts/greenlight.py -- scan

# Profile heap allocation hot spots with tracemalloc (--mem)
python3 scripts/prof.py py --mem --ours scripts/audit.py -- review --path . --target main
```

Inspect the output:
- **High `self_s`**: hot inner loop, regex backtracking, repeated JSON parse/serialize, or O(N²) scan.
- **High `cum_s` with low `self_s`**: expensive orchestration or repeated I/O / subprocess calls.
- **High `calls`**: function called inside a hot loop that should be hoisted, memoized, or batched.
- **High `allocs` (KiB / blocks)**: unnecessary copies, huge intermediate strings/lists, or reading entire files repeatedly.
- **Visual flamegraph**: open the printed `.speedscope.json` in [speedscope.app](https://www.speedscope.app/).
- **Wall-time / live PID sampling (optional)**: if `py-spy` is installed and you need to profile a running process waiting on I/O or locks, run `py-spy top --pid <pid>` or `py-spy record -f speedscope -o out.json --pid <pid>`.

### macOS Swift app (`app/Sources/*.swift`)

`app/build.sh` compiles `GREENLIGHT_DEV` builds with `-g` and `com.apple.security.get-task-allow`, so `sample` and Instruments resolve full Swift symbols without shipping local source paths in release builds. On signed production builds without `get-task-allow`, run `sample` with `sudo` or use `xcrun xctrace`:

```bash
# Sample CPU stacks of the running Greenlight app for 10 seconds
python3 scripts/prof.py app --secs 10 --out /tmp/app-before.prof.json

# Include live heap class counts (`heap -s`) to find memory bloat / leaks
python3 scripts/prof.py app --secs 10 --heap

# Sample a specific helper or dev build by PID
python3 scripts/prof.py app --pid <pid> --secs 10
```

For deep main-thread hang or allocation timelines, use Apple's CLI profiler directly:
```bash
xcrun xctrace record --template 'Time Profiler' --attach Greenlight --time-limit 15s --output /tmp/gl.trace
```

### Frontend / WebKit (`app/*.html`, `app/web/`)

```bash
make perf
```
Run individual benchmarks (e.g. `python3 tests/bench_dashboard.py --chief --rows 1000` or `node tests/perf_terminal.cjs`) to isolate regressions.

## Step 3: Optimize & prove it with `prof.py diff`

1. **Save a baseline** (`--out /tmp/before.prof.json`) on a reproducible workload.
2. **Apply one focused optimization at a time** (avoid mixing refactors with perf changes).
3. **Re-run the exact same workload** (`--out /tmp/after.prof.json`).
4. **Diff the two profiles** (Greenlight's `go tool pprof -diff_base` equivalent):

```bash
python3 scripts/prof.py diff /tmp/before.prof.json /tmp/after.prof.json --by self
python3 scripts/prof.py diff /tmp/before.prof.json /tmp/after.prof.json --by cum
python3 scripts/prof.py diff /tmp/before.prof.json /tmp/after.prof.json --by alloc
```

5. **Confirm no regressions**: run `make lint`, `make test-py`, `make typecheck`, and `make check-diff` (plus `make perf` if touching hot dashboard/terminal paths).

## Checklist for turning a profile into a great PR

- Cite the **exact command** and **before → after numbers** from `prof.py diff` (wall time, CPU time, calls, or peak memory) in the PR summary.
- Add a unit test or benchmark guard if the hot spot came from an accidental O(N²) loop, redundant subprocess call, or unbounded cache.
- Clean up temporary files in `/tmp` when done; persistent local profiles stay in `~/.greenlight/diag/profiles/` (`python3 scripts/prof.py list`).
