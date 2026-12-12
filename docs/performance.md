# Performance scorecard

Run `make perf` with Python, Node, playwright-core and Playwright Chromium installed. The command uses temporary fixture data. No credentials, live workspaces, agent requests or remote Mac are needed. The output includes the first run, sample counts, percentiles and maxima. Keep machine load and browser version comparable when comparing branches. For more samples run `PERF_SAMPLES=200 make perf` and `uv run --no-project python tests/bench_dashboard.py --runs 100`.

## Where the time went

These measurements compare commit `e8a24471` with the performance branch on a shared Linux host. The table reports warm p50 and p95 in milliseconds. The last column uses p50. Concurrent tests varied host load. Small differences can be noise. With fewer than 100 samples, the reported p99 is the maximum.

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

**Scrolling is a tradeoff.** Above 80 rows the browser can defer layout of offscreen items. This cut the tail of filter latency, while bringing new rows onscreen took more time at the median. Under heavier load the scroll p95 went from 29 to 41 ms. The fast filter result also varies across engines. Linux WebKit took 151 ms at p95 to narrow or clear the search. Validate on the target Mac, especially with long titles, keyboard navigation and high refresh rates. The workstation measurement does not establish native launch or frame budgets.

### Backend

`tests/bench_dashboard.py` supplies a native listing of 300 workspaces across ten repositories. All are Full Send members, with no agent prompt required. The benchmark builds both dashboard and sidebar data and serializes the delta. It excludes live process discovery, host probes and transport. The detail variant measures the full workspace lookup used by pages and suggestions before history, Git facts, forge requests and model calls.

Full Send file loads fell from 600 to 1 per combined frame. Lifecycle key computations fell from 1,512 to 22. When Git cannot identify a checkout, Git subprocesses fell from 600 to 10. Display checklists are shared within a frame. Launch settings cache only two immutable hook configurations. Action prompts still check trust and eligible automatic fixes recheck Full Send membership. A detail lookup keeps all card identities and terminal ownership paths to handle name collisions and nested worktrees. It builds details for just the requested name.

### Retention and idle work

`tests/perf_memory.cjs` rotates one of 50 workspaces per refresh. After 60 refreshes and garbage collection, the terminal retained 82,338 → 1,879 DOM nodes, 8,216 → 266 listeners and 4,090 → 2,567 KiB of JavaScript heap. Old event handlers previously retained earlier render buffers. The dashboard stayed at 3,280 nodes and 239 listeners. Its heap went from 1,497 to 1,565 KiB. This short stress test cannot establish multi-hour stability.

The terminal pauses offscreen working icons. Over 3.1 seconds with 50 working rows and no new input, Chromium task time measured 764 → 381 ms, including 15 → 24 ms of script. Both surfaces recorded zero idle layouts. Browser task time does not measure system CPU, resident memory or battery draw. The memory check fails on 25% growth in retained nodes or listeners, 1 MiB of heap growth or ten idle layouts. The regular test suites check row reuse, live updates, ownership and operation counts. Latencies are descriptive so shared-host scheduling cannot turn them into flaky test gates.

## Remaining work in priority order

1. **Profile the native heartbeat path.** A quiet stream sends a heartbeat about every five seconds per host. Swift still republishes a whole board to each ready dashboard. Measure main-thread serialization, bytes per window and p95 frame time before implementing metadata-only updates. Preserve merged host clocks, usage, pane events, rescan state, retries, initial window replay and reconciliation of optimistic edits. This has high potential and significant correctness risk.
2. **Measure a real page open over SSH.** The targeted lookup still needs the live worktree listing. Git and forge detail reads and a later design request can dominate. Measure them separately. Reuse a bounded facts result only when host, path and revision still match. Keep action validation fresh.
3. **Profile remaining filesystem work.** Repeated card metadata reads, lifecycle evidence and session discovery still scale with the fleet. Compare per-frame indexes with event-driven invalidation plus periodic reconciliation before introducing a persistent service.
4. **Validate the native budgets.** Use the test Mac to capture cold launch through interactivity, input to presentation, menus, terminal switching and output, agent send and streaming, Chief and voice, energy and RSS across a sustained run. Include slow SSH and several windows. Target local feedback within 16 ms, common interactions within 50 ms, cached content within 100 ms and a useful cold launch within 500 ms. Use the existing diagnostic trail and Instruments. The Linux run had no native samples, network byte counts or energy measurements.
