# Performance scorecard

Run `make perf` with Python, Git, Node, playwright-core and Chromium. The scorecard uses temporary data, local Git repositories and a mock app bridge. It needs no live checkouts or credentials. The [dashboard walkthrough](dashboard.md) describes what each refresh shares and where actions recheck live state.

## Regression gate

`make perf-gate` runs the backend benchmarks above and the browser memory check. It fails when one does more work than [`tests/perf_baseline.json`](../tests/perf_baseline.json) allows. CI runs it on every pull request that changes `scripts/`, the app's pages or the benchmarks.

- **It compares counts and no timings.** A shared runner's load moves milliseconds. It doesn't move the number of Git commands, subprocesses, Full send file loads, lifecycle keys, stat calls or executed lines of `scripts/`.
- **Limits.** Stat calls may grow by 15% and executed lines by 10%. The other counts may not grow at all.
- **Python version.** Executed lines are compared only on the version that saved the baseline. In CI any other version fails until a new baseline is saved.
- **Blind spots.** Time spent inside a single C call doesn't show: a slow regular expression, a sort, a search through a long list. The timings of `perf_journeys.cjs`, `perf_terminal.cjs` and `perf_pty.cjs` are reported by `make perf` and not gated.

When a change needs the extra work, run `python3 scripts/perf_gate.py --update` with CI's Python version (3.12) and commit the file.

## Refresh and page requests

The comparison starts at `8ddab9af`. Both checkouts ran the same benchmark code on a shared Linux host. Each cell gives **p50 / p95 in milliseconds** over 20 warm samples. The first sample runs separately. A final instrumented refresh counts Python calls to `os.stat`, `os.lstat` and `subprocess.run`. The counts exclude work inside Git and the OS. Small timing differences can be noise.

| Workload | Before | After | stat + lstat, before → after |
| --- | ---: | ---: | ---: |
| Dashboard and sidebar, 100 rows | 69.4 / 71.3 | 21.3 / 21.9 | 6,514 → 483 |
| 300 rows | 185.8 / 192.3 | 50.3 / 51.2 | 18,914 → 883 |
| 500 rows | 304.9 / 312.3 | 79.1 / 80.5 | 31,314 → 1,283 |
| 1,000 rows | 608.2 / 623.1 | 150.6 / 156.2 | 62,314 → 2,283 |
| 1,000 saved cards and lifecycles | 560.1 / 606.6 | 193.1 / 199.0 | 38,310 → 2,283 |
| One detail row out of 1,000 | 39.7 / 41.3 | 10.3 / 11.5 | 4,084 → 62 |
| 300 rows with unresolved checkouts | 202.0 / 206.8 | 69.0 / 70.8 | 19,194 → 1,163 |
| 300 saved cards with 64 KiB previews | 261.4 / 296.7 | 62.8 / 63.8 | 17,110 → 939 |

These fixtures supply a listing across ten repositories and exclude process discovery, transport and host probes. The first combined 1,000-row frame took 709 → 238 ms within the process. A basic 300-row refresh spawned two commands before and one after. Resolving missing checkouts still needs one Git query per repository. A detail lookup keeps all identities for disambiguation and builds just the requested rows.

The next fixture creates 50 real linked worktrees across four temporary repositories. The pane variant supplies one idle shell per worktree. The page variant includes local history and a stub forge and verifier. These measurements exclude network calls, model time and UI rendering.

| Workload | Before | After | Git commands per refresh |
| --- | ---: | ---: | ---: |
| Combined refresh | 136.4 / 139.4 | 25.9 / 31.7 | 228 → 8 |
| Combined refresh with 50 panes | 139.7 / 146.0 | 28.8 / 31.2 | 228 → 8 |
| Page facts | 105.7 / 110.5 | 19.6 / 21.7 | 225 → 9 |

At 1,000 panes, matching sessions to workspace paths went from 60.9 / 62.4 to 2.1 / 2.1 ms. Finding the deepest owner went from 54.9 / 55.9 to 1.6 / 1.7 ms. The tests also exercise nested repositories, stale Git pointers, symlink aliases and ambiguous workspace names.

Preparing Chief's first message from a supplied 1,000-row board took 47.6 / 47.9 → 4.4 / 4.5 ms. The query names a workspace and a different request near the bottom of the board. The fixture uses an empty local context index and excludes scanning and the model. Only workspace names present in the query need a word-boundary check. Short boards skip the separate search for cards to keep on the board.

```sh
uv run --no-project python tests/bench_dashboard.py --rows 1000 --runs 20
uv run --no-project python tests/bench_dashboard.py --rows 1000 --runs 20 --populated
uv run --no-project python tests/bench_dashboard.py --rows 1000 --runs 20 --detail
uv run --no-project python tests/bench_dashboard.py --native --panes --rows 50 --runs 20
uv run --no-project python tests/bench_dashboard.py --native --detail --rows 50 --runs 20
uv run --no-project python tests/bench_dashboard.py --chief --rows 1000 --runs 20
uv run --no-project python tests/bench_panes.py
```

## Browser interactions

The same journey ran on both checkouts with playwright-core 1.65.1 on Linux. Navigation opens 12 fresh contexts in a warm browser. The other rows use 40 samples with immediate mock replies. Search alternates between a single match and all rows. Frame timings include scheduling up to an animation callback. They cannot establish when pixels reached a display. The heartbeat row measures synchronous JavaScript through layout with 500 outstanding questions.

| 1,000 rows, p50 / p95 in ms | Chromium before | Chromium after | WebKit before | WebKit after |
| --- | ---: | ---: | ---: | ---: |
| Navigate to focused search | 198 / 222 | 100 / 126 | 1,340 / 1,394 | 370 / 377 |
| Narrow and clear search | 34.2 / 42.3 | 20.8 / 23.3 | 130 / 444 | 51 / 56 |
| Scroll by 80 px | 17.6 / 19.3 | 16.3 / 19.2 | 82 / 155 | 24 / 27 |
| Switch pages | 16.7 / 18.0 | 16.6 / 16.8 | 24 / 25 | 22 / 25 |
| Append to transcript | 16.2 / 16.3 | 16.3 / 16.5 | 29 / 37 | 29 / 30 |
| Heartbeat through layout | 4.2 / 5.7 | 0.7 / 0.8 | 3 / 5 | 0 / 1 |

At 100, 200 and 500 rows, WebKit search p95 went from 68, 99 and 215 ms to 39, 40 and 45 ms. The 1,000-row case still exceeds the **50 ms** interaction target. Chromium search p95 stayed under 24 ms across all four sizes. Page switching and transcript updates changed little.

On the 1,000-row Chromium retention check, 60 refreshes kept 2,451 DOM nodes and 44 listeners. JavaScript heap grew from 2,812 to 3,061 KiB after garbage collection. The three-second idle interval had zero layouts.

An extended run exposed a leak in the sidebar. Each refresh replaced one path among 50 workspaces. With six warmup calls and 12,000 replacements, a Chromium heap snapshot still held 12,006 distinct workspace names. Keeping listing history on open tabs reduced this to the 50 live names. The post-GC JavaScript heap at that point went from 3,493 to 2,868 KiB. These readings cover the page's JavaScript heap alone.

```sh
PERF_ROWS=1000 PERF_SAMPLES=40 node tests/perf_journeys.cjs
BROWSER=webkit PERF_ROWS=1000 PERF_SAMPLES=40 node tests/perf_journeys.cjs
node tests/perf_memory.cjs
PERF_REFRESHES=5000 node tests/perf_memory.cjs
```

## Verification time

`make test-py` took 170 seconds at `8ddab9af` and 54 seconds on this branch
with 16 workers on the same host. The suite grew from 117 to 119 files.
The terminal tests wait for observable changes and reap their children.
The runner starts two complementary selections of the longest suite early.
A collection test checks that each test ID runs exactly once.

`make coverage-js` aggregates the browser's V8 coverage after the page tests finish.
On the same 527 dumps, aggregation alone took 101.2 seconds with the original
line-by-range search and 4.5 seconds with a sweep over sorted ranges. The sweep
keeps the narrowest range covering each executable line. It reuses line offsets
across dumps of the same source.

V8 counts UTF-16 code units. Counting Python characters shifted offsets after
six non-BMP characters in the terminal script. With the original offsets the
sweep produced identical counts. Using V8 offsets corrected 346 line hit counts
and reduced the reported total from 97.37% to 97.16%. A separate full search
with V8 offsets matched all 9,586 lines.

## Native dashboard

Run `uv run --no-project python tests/perf_native.py --host mini --idle-seconds 60` from the checkout, substituting your configured test Mac. It syncs a fresh tryout mirror, uses the shared CPU and GUI slots and runs a scratch Swift test build with an isolated 50-workspace fixture. It needs the macOS SDK, uv and an active GUI session. Launch includes polling until the dashboard can render the list. Debug builds, background scheduling and machine load affect these results.

The sampler reads macOS process counters for the Swift app. Energy, CPU, interrupt wakeups and physical footprint exclude WebContent, GPU and backend processes. A missing energy reading means the counter did not advance.

- **Background work** starts six seconds after the list opens. Each batch of suggestions changes the fixture's board and triggers a full update.
- **Idle** starts after the first sample and two consecutive quiet heartbeats. The test counts bridge calls in each window and ignores nested JavaScript calls. Both windows last 60 seconds here. The command defaults to 12 seconds per window.
- **Burst** sends 60 quiet ticks through the real stream handler. A production host typically sends one every five seconds. Round trips include the test socket and a WebView readback.

The test Mac ran the two builds in both orders with the same instrumentation. Each column represents one process. The first pair ran `8ddab9af` first and the second pair ran the refactor first.

| Metric | Before 1 | After 1 | Before 2 | After 2 |
| --- | ---: | ---: | ---: | ---: |
| Launch to test socket, ms | 633 | 695 | 661 | 562 |
| Launch to rows, ms | 3,667 | 1,374 | 3,437 | 1,129 |
| Launch to list, ms | 3,802 | 1,818 | 3,578 | 1,747 |
| Background updates | 10 | 12 | 10 | 12 |
| Background CPU | 0.90% | 1.18% | 0.90% | 1.17% |
| Background energy, mJ | 517 | 605 | 491 | 597 |
| Idle heartbeats | 10 | 11 | 10 | 11 |
| Idle CPU | 0.66% | 0.67% | 0.65% | 0.57% |
| Idle energy, mJ | 119 | 80 | 115 | 94 |
| Idle interrupt wakeups | 2,996 | 2,971 | 2,968 | 2,930 |
| Idle footprint, MiB | 43.8 | 43.9 | 44.0 | 42.8 |
| Burst handler p50 / p95, ms | 1.15 / 2.24 | 0.30 / 0.46 | 1.15 / 2.14 | 0.30 / 0.48 |
| Socket round trip p95, ms | 2.92 | 1.14 | 2.67 | 1.14 |
| CPU for 60 ticks, ms | 104 | 48 | 102 | 47 |
| Energy for 60 ticks, mJ | 165 | 28 | 189 | 26 |

Both orders showed a faster first list and cheaper bursts. Launch still missed 500 ms. **The first minute of background work used more CPU and energy.** More suggestion batches reached the page in that minute. The measurement does not cover the full cost of draining the queue. The later idle samples had no board updates. Idle energy fell in both runs and CPU moved in opposite directions. Two runs per build cannot establish a battery-life improvement.

In a separate run during other Mac test builds, the refactored app reached the list in 1,820 ms. Burst handler p95 rose to 3.53 ms. The idle window used 0.53% CPU and 120 mJ.

For the layout check, `perf_native.py` filters and scrolls 200 synthetic rows in one WKWebView, with 30 samples per mode in both orders. The eager control uses the same search code. Deferring offscreen contents reduced filter p95 from 90 to 42 ms and from 99 to 43 ms. Scroll p95 moved from 34 to 36 ms and from 51 to 30 ms. The filter improvement was consistent. Scrolling varied with load.

## What still needs measurement

- **Real page opens.** Separate SSH and forge time from checkout discovery, card lookup and rendering. Keep dispatch and approval checks live.
- **Launch and responsiveness.** Measure from launch to first useful content and input to presentation. Targets are 16 ms for local feedback, 50 ms for common interactions, 100 ms for cached content and 500 ms for a useful cold launch. Large boards and the native test build still miss some targets.
- **Sustained workloads.** Include WebContent, GPU and backend processes in CPU, memory and energy profiles. Test multiple windows, terminal output, agent streaming, Chief, voice and slow hosts.

The following measurements describe the earlier implementation. Its fixtures, sample sizes and load differ from this comparison.

## Earlier comparison through `ebeb34f6`

These measurements compare commit `e8a24471` with the first performance pass on a shared Linux host. The table reports warm p50 and p95 in milliseconds. The last column uses p50. Concurrent tests varied host load. Small differences can be noise. With fewer than 100 samples, the reported p99 is the maximum.

| Scenario | n | Before p50 / p95 | After p50 / p95 | Reduction | Speedup |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sidebar refresh, 100 workspaces | 30 | 28 / 35.2 | 3.9 / 5.8 | 86% | 7.2× |
| Sidebar refresh, 500 workspaces | 30 | 343.1 / 378.7 | 8.2 / 11.6 | 98% | 41.8× |
| Project picker, 500 workspaces | 30 | 111.5 / 135.8 | 2.9 / 5.4 | 97% | 38.4× |
| List update, 200 workspaces | 9 | 96.7 / — | 5.5 / 7 | 94% | 17.6× |
| Search retaining all 200 rows | 9 | 96.7 / — | 3.5 / 5.8 | 96% | 27.6× |
| Full detail lookup, 300 workspaces | 20 | 548.2 / 602.5 | 34.4 / 61.4 | 94% | 15.9× |
| Combined stream, known checkouts | 20 | 845.5 / 912.5 | 282.9 / 324.7 | 67% | 3.0× |
| Combined stream, unresolved checkouts | 20 | 2419.6 / 2690.2 | 320 / 380.5 | 87% | 7.6× |

The first sidebar update at 500 workspaces took 476 → 121 ms. The first combined stream frame took 899 → 327 ms for known checkouts and 2337 → 350 ms for unresolved checkouts. These single samples include cold caches within the process. They exclude starting the process.

### Terminal and dashboard

- `tests/perf_terminal.cjs` exercises 12 projects with five worktrees per repository. The sidebar builds repository ownership indexes when projects or trees change. Explicit placement wins, then a main checkout's folder, then the individual worktree's folder. Reusing rows avoids creating markup for unchanged workspaces. Menus still receive current action targets.
- `tests/test_list_perf.cjs` verifies a one-row change leaves 199 other rows mounted. The list compares displayed values and refreshes drag targets. A weak map lets a search reuse filtered rows while the current snapshot lives. Clocks catch up on reattachment.
- Both tests measure JavaScript through layout, with a mock native bridge. A short Linux WebKit cross-check measured 12 ms median for the list update and 13 ms for the 500-workspace sidebar refresh. Recheck with WKWebView on macOS.
- `tests/perf_journeys.cjs` opens 12 fresh contexts in a warm browser and times 100 interactions per journey. A frame measures the interval to the next animation callback, including scheduling. The workspace replies arrive immediately. The transcript starts with 500 entries and receives overlapping batches. The fixture models scrolling and DOM updates independently of network I/O.

`tests/perf_pty.cjs` runs Ghostty with 100 workspaces and a mock bridge. Across three paired runs the median of the run medians for opening a tab fell from 21.4 to 12.2 ms. Switching between ten open tabs fell from 13.1 to 6.0 ms. Keydown to bridge stayed at the timer resolution (p95 0.1 ms). Feeding a 32 KiB batch with ANSI escapes took 1.5 → 1.4 ms. Assertions check focus, forwarded keys and output markers. These measurements exclude shell startup, PTY echo, IPC and display time.

A second, back-to-back Chromium run gave these frame timings. The filter alternated between one match and all 200 rows. Each cell shows p50 / p95 / p99 / maximum in milliseconds.

| Journey | Before | After |
| --- | ---: | ---: |
| Fresh dashboard to focused search | 251 / 522 / 522 / 522 | 157 / 520 / 520 / 520 |
| Narrow and clear search | 27 / 154 / 163 / 170 | 20 / 31 / 34 / 34 |
| Scroll by 80 px | 13 / 24 / 26 / 29 | 17 / 20 / 20 / 22 |
| Switch between two pages | 17 / 17 / 19 / 40 | 17 / 17 / 21 / 28 |
| Append to a transcript | 19 / 24 / 31 / 39 | 16 / 16 / 18 / 20 |

**Scrolling is a tradeoff.** Above 80 rows the browser can defer layout of offscreen items. This cut the tail of filter latency, while bringing new rows onscreen took more time at the median. Under heavier load the scroll p95 went from 29 to 41 ms. The fast filter result also varies across engines. Linux WebKit took 151 ms at p95 to narrow or clear the search. The native comparison below isolates the layout setting. Long titles, keyboard navigation and high refresh rates still merit separate testing. The workstation measurement does not establish native launch or frame budgets.

### Backend

`tests/bench_dashboard.py` supplies a native listing of 300 workspaces across ten repositories. All are Full Send members, with no agent prompt required. The benchmark builds both dashboard and sidebar data and serializes the delta. It excludes live process discovery, host probes and transport. The detail variant measures the full workspace lookup used by pages and suggestions before history, Git facts, forge requests and model calls.

Full Send file loads fell from 600 to 1 per combined frame. Lifecycle key computations fell from 1,512 to 22. When Git cannot identify a checkout, Git subprocesses fell from 600 to 10. Display checklists are shared within a frame. Launch settings cache only two immutable hook configurations. Action prompts still check trust and eligible automatic fixes recheck Full Send membership. A detail lookup keeps all card identities and terminal ownership paths to handle name collisions and nested worktrees. It builds details for just the requested name.

### Retention and idle work

`tests/perf_memory.cjs` rotates one of 50 workspaces per refresh. After 60 refreshes and garbage collection, the terminal retained 82,338 → 1,879 DOM nodes, 8,216 → 266 listeners and 4,090 → 2,567 KiB of JavaScript heap. Old event handlers previously retained earlier render buffers. The dashboard stayed at 3,280 nodes and 239 listeners. Its heap went from 1,497 to 1,565 KiB. This short stress test cannot establish multi-hour stability.

The terminal pauses offscreen working icons. Over 3.1 seconds with 50 working rows and no new input, Chromium task time measured 764 → 381 ms, including 15 → 24 ms of script. Both surfaces recorded zero idle layouts. Browser task time does not measure system CPU, resident memory or battery draw. The memory check fails on 25% growth in retained nodes or listeners, 1 MiB of heap growth or ten idle layouts. The regular test suites check row reuse, live updates, ownership and operation counts. Latencies are descriptive so shared-host scheduling cannot turn them into flaky test gates.

### First compact heartbeat implementation

A full or changed board still builds the host index, merges rows and sends a complete snapshot. A quiet heartbeat updates just the timestamp, host clocks, usage and host metrics. Swift keeps a current full object for newly ready windows and invalidates its old encoding. The dashboard remembers rows edited locally until the next stream message so an optimistic reply cannot confirm itself. The normal reconciliation path still runs, including retries and action timeouts. Pane events, watchers and build scheduling stay active.

On the 8 GB Apple silicon test Mac, the paired run held both tryout slots and ran the compact build first, followed by `bcdcead6` with the same test instrumentation. Each ran the 50-row fixture in a fresh process. A separate run with concurrent compilation tested the opposite order.

| Quiet ticks, 60 per build | Full board | Compact |
| --- | ---: | ---: |
| Final JSON bytes per window | 74,676 | 342 |
| Swift handler p50 / p95 / max, ms | 13.83 / 147.22 / 168.03 | 4.97 / 106.05 / 139.60 |
| Web handler p50 / p95, ms | 0 / 1 | 0 / 1 |
| Test round trip p50 / p95, ms | 30.02 / 168.09 | 20.14 / 140.96 |
| Burst duration, seconds | 3.45 | 2.82 |
| Swift CPU time, ms | 432.52 | 251.20 |
| Swift process energy, mJ | 506.20 | 216.12 |
| Interrupt wakeups | 916 | 633 |
| End footprint, MiB | 52.1 | 42.5 |

Payload size fell 99.5%, CPU time fell 42% and burst energy fell 57%. The other run measured 75,015 → 350 bytes, 422 → 269 ms of CPU time and 470 → 219 mJ. Web handler times below the timer resolution appear as zero. The p95 native handler still exceeds 100 ms. Profile the remaining per-tick watch, build and voice work before changing its scheduling.

**Idle and launch remain inconclusive.** Paired idle CPU was 1.13% → 1.06%, wakeups 890 → 886, footprint 43.3 → 42.8 MiB and energy 99 → 106 mJ. Idle energy moved the other way under compilation (206 → 113 mJ). Time to the 50-row list was 9.99 → 8.34 seconds in the pair and 5.93 → 8.88 seconds under compilation. This includes fixture stream startup and polling. A single launch per build in each run does not establish a launch improvement. The process measurements cannot predict whole-device battery life.

### Scrolling and filtering

The layout comparison holds the app, fixture and list implementation constant. It switches only the long-list class on a synthetic 200-row board. Each pass alternates narrowing search to one row and clearing it 30 times, then scrolls 80 pixels 30 times. Two passes per layout run in reverse order for 60 samples per operation. Timings span animation callbacks around each change. They include rendering opportunities and scheduling delays. They cannot measure when pixels reached the display.

| Engine and layout | Filter p50 / p95 | Scroll p50 / p95 |
| --- | ---: | ---: |
| Chromium, eager | 20.2 / 97.3 | 16.8 / 17.3 |
| Chromium, deferred | 16.7 / 21.1 | 16.6 / 16.9 |
| WKWebView, eager, passes 1 and 2 | 102 / 321 and 105 / 393 | 17 / 27 and 21 / 67 |
| WKWebView, deferred, passes 1 and 2 | 45 / 202 and 49 / 182 | 16 / 63 and 16 / 77 |

All times are milliseconds. Chromium combines both passes. The native rows show each 30-sample pass separately for the compact build. With the older build, deferred scroll p95 was 19 and 30 ms versus 18 and 124 ms eager. This variability makes the scroll cost uncertain. Keep deferral above 80 rows for now given the consistent reduction in search latency and comparable median scroll time. A future experiment should pre-render rows just outside the viewport and check peak memory alongside scroll p95. The native filter still misses the 50 ms target at the tail.
