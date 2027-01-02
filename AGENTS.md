# Greenlight: notes & quality standards for coding agents

Read by Codex, Antigravity (`agy`), and other `AGENTS.md` harnesses; Claude Code reads it through `CLAUDE.md`, Gemini CLI through `GEMINI.md`.
The user-facing docs are `README.md` (setup, layout, tests) and `SKILL.md` (how the skill runs).

**Before you design, add, remove or change how something behaves, read [`PHILOSOPHY.md`](PHILOSOPHY.md)**: one page on which
option wins when two both work. A direct request beats it; if the two conflict, do what was asked and name the belief in the PR.

## Troubleshooting: read the diagnostic trail first

When something misbehaves (a failed scan, an automation that keeps failing, a slow or crashing app), query the trail
before reading code. It's JSON on stdout, built for you:

```bash
python3 scripts/diag.py summary              # version, env, config shape, error counts, top errors, p50/p95 per span, automations
python3 scripts/diag.py errors --since 24h   # failures grouped by component, kind, exception type, class and code location
python3 scripts/diag.py tail -n 50 [--kind cmd] [--since 1h] [--run ID]   # raw events, oldest first
python3 scripts/diag.py doctor               # setup checks: glab/gh auth, agent CLIs, disk, automations timer, dead pid files
python3 scripts/diag.py bench --since 30d    # scorecard per harness/model/step/repo_h: first-pass audit, verify grade, rounds, retries, dwell, spend, decision outcome rate
```

Use `uv run --no-project python` in place of `python3` when uv is there. On a remote host (the app's `GREENLIGHT_HOST`), run these on
the host: the checkout is `~/.claude/skills/greenlight`.

**Where it lives**
- Backend: `$GREENLIGHT_HOME/diag/events.jsonl` (default `~/.greenlight`), rotated at 5 MB to `.1`–`.3`.
- The Mac app: `~/Library/Logs/Greenlight/app.jsonl`. `diag.py` merges it in when the app runs on the same machine.
- The app writes `ssh_exit`, `action`, `floor`, `voice`, `stage`, `app_start`, `js_error`, `prev_crash` (a launch after a crash or a kill),
  `notify {ping_kind, shown, why, reply}` (every banner shown or suppressed: `shown`, `quiet`, `policy_desk`, `policy_board`, `replaced`, `away`, `budget`, `silent`),
  `ping_open {ping_kind, via, age_s}` (first open of a ping from a `banner`, `glance`, `queue`, `inbox` or `board`),
  `round {n, settled, answered, secs}` (a Desk decision round finished or closed),
  `canvas_reset {page, reason, scale}` (a terminal pane repaired its canvas: `restored` after WebKit's GPU process restarted, `scale` when only its transform was lost),
  `page_hang {page, secs}` (a terminal page answered nothing for that long with the app in front, so its process was ended and WebKit reloaded it),
  `hang {secs, wall_secs, slept, active, visible, screen_on, op, op_secs, last, last2, last3, last_ago}` (the main thread didn't
  answer for over 2 s: `secs` is awake time, `op` the handler it was in, from `Diag.enter`/`leave`, and `op_secs` its time in it;
  no `op`: stuck outside every wrapped handler; `last`… the last actions/RPC exits/floor moves before it), every 5 min `sample {rss_mb, footprint_mb, cpu_pct, up_mins,
  wc_n, wc_mb, wc_max_mb, page, wc_cpu_pct, gpu_mb, gpu_cpu_pct}` (the WebKit helpers too; `summary.app` rolls both up), and
  `trees {op, on, did, reason, skips}` (the sidebar's list: each `dash.py trees` fetch, stream poke, or skipped visit or action, by host).
- `summary.crashes`: the app's macOS crash reports (`~/Library/Logs/DiagnosticReports/Greenlight*.ips`), exception,
  signal and the crashed thread's frames as `image:symbol`. Only when `diag.py` runs on the Mac (not with a remote host).
- Field lists for `summary.stage`, `summary.app`, `summary.attention`, `summary.usage` and `bench` live in `scripts/diag.py` (`KEYS`) and `scripts/bench.py`.

**How to read it**
- Every event has `ts`, `v` (git short SHA), `comp` (the script, or `app`), `run`, `pid` and `kind`.
- `run` is a correlation id: one tick's `auto` → `orchestrate` → `adopt` / `greenlight` / `cleanup` share it. `tail --run ID` follows one.
- Spans (`cmd`, `scan`, `audit`, `chat_turn`, `decide`) carry `secs` and either `ok: true` or `err` (exception type),
  `msg_class` (`auth`, `rate_limit`, `timeout`, `network`, `not_found`, …) and `where` (`file.py:line:func`, our frames only).
- `dash.py` (`ask`/`answer`, `page`) and `local_gates.py` (`local_gate`) emit spans too; see their `diag.span` calls for fields.
- Point events: `script` and `phase` (orchestrator steps), `orch` / `adopt` / `cleanup` (what a tick did), `guard` (`guard`: `routing`,
  `concurrency`, `quota`, `watchdog` or `safety`; `did`: what it did), `automation`,
  `ping`, `dash_error`, and `uncaught` (a script's crash, with `err` and `where`).
- `cmd` is every external command (glab, gh, orca, …) made through `greenlight.run()`: `tool`, `sub`, `rc`, `tries`.
- Names are salted hashes (`ws_h`, `mr_h`, `name_h`): stable within one install, meaningless outside it. Ask the user
  which workspace or MR they mean; don't try to reverse them.

**Bug reports**: `diag.py bundle` (a file) and `diag.py report --title T --body-file F` (a preview; `--execute` files it on
cbarraford/greenlight). Both re-check every string with `audit.py`'s patterns and `leak.re` and fail closed. Never file
without the user's yes, and never attach anything but a bundle: only the app's report window adds files, ones the user picked, looked at and ticked. The app's own error reports (`diag.py bug`, `scripts/error_reports.py`)
follow the same rule: the yes is a click, or Settings › General › File new errors automatically. Never run its `file` op yourself.

## Privacy rules (the trail may be shared publicly)

- Never add free text to an event: no messages, argv, stderr, titles, goals, branch or workspace names, paths or hosts.
  `diag.event()` drops non-token strings and counts them in `dropped`; don't work around it.
- A new string field needs its key in `diag.KEYS` and must hold an enum-like token. Identifiers go in `<x>_h` via `diag.h()`.
- Never copy `~/.greenlight/diag/salt` anywhere, and never put the private journals (`log.jsonl`, `outbox.jsonl`,
  `decisions.jsonl`, `tasks.json`, `history/`, `pane-logs/`, `auto/*.log`, `report.html`) into a bug report, an issue or a commit.
- `~/.greenlight/leak.re` lists the user's private terms: nothing in the repo may match it (`tests/test_release.py`).

## Required Verification Gates (Before Commit / PR)

Run the local verification suite before considering any change done:

```bash
make lint        # ruff (scripts/, tests/, app/kokoro.py), check_safety.py (incl. JS syntax, token drift), tokens.py check, icons.py check, shellcheck
make test-py     # all Python test suites (auto-routes script tests and pytest tests)
make test-js     # Playwright Chromium UI & security tests (add `make test-webkit` for WKWebView parity)
make typecheck   # mypy ratchet on all of scripts/ and app/kokoro.py (typecheck-py), then Swift typecheck with -warnings-as-errors -strict-concurrency=targeted (off a Mac: on tryout.host, and only when the branch changes Swift, `app/sdk.sh` or the Makefile)
make check-diff  # diff-scoped quality ratchet (stricter ruff, mypy, function size, Swift evalJS)
make check-fast  # fast inner-loop check: diff-scoped lint/mypy + affected Python and JS tests (see also lint-fast, test-affected, test-py-affected, test-js-affected, typecheck-fast)
make coverage    # Python tests with combined coverage.xml (PR CI enforces >= 80% diff coverage)
make perf-gate   # benchmarks' operation counts against tests/perf_baseline.json, when scripts/ or app/*.html changed (PR CI)
make fuzz-smoke  # concurrent writers on the shared state files, and parser fuzz (PR CI)
```

- **Enable local git hooks once per clone:** `make setup-hooks` (activates `.githooks/pre-commit` and `.githooks/pre-push`). They run only lint, type and safety checks, never the test suites: run those yourself. Pre-push reuses the push gate's `make lint` pass when the commit, main and the tools are the same. Never pass `--no-verify` to bypass hooks.
- **Automated agent hooks:** Claude Code (`.claude/settings.json`), Antigravity (`.agents/hooks.json`) and Codex (`.codex/hooks.json`, after project trust and `/hooks` review) use `scripts/agent_hook.py` to block Git hook bypass, deleting the real `~/.greenlight`, and unsafe recursive `rm` (variable-built paths without `set -u` and `${VAR:?}`, command-substituted paths, and root/top-level paths) before shell commands and check edits. Greenlight also attaches the rm guard to every Claude interactive and headless `claude -p` tool launch (`scripts/harness.py`) and to global Codex/Antigravity hooks (`scripts/hook_setup.py`). Antigravity also checks dirty tracked files on Stop. The Git hooks apply to every harness after `make setup-hooks`.
- **Acceptance scenarios for `app/` changes:** before writing any code, pin 3–5 with `python3 ~/.claude/skills/greenlight/scripts/lifestage.py scenarios --set "..." --set "..." --set "..."` (one call: it replaces the list). Write them from the goal: each is one thing a user does and what they must then see. The verifier tries every one, and the push gate refuses a branch that changes `app/Sources`, `app/web` or the pages' HTML and JS with fewer than three.
- **UI / `app/` changes:** Also run the `--uitest` suite and screenshots on the test Mac, never on the machine you're on: `python3 scripts/tryout.py run --gates test-ui,test-webkit --screenshots` sends them to `config.json`'s `tryout.host` (e.g. `mini`) even from a Mac, and `macos_app.py` launches go to `macos.mac_host`. Always queue test Mac jobs through `scripts/tryout.py run`, including from that host. Never launch test commands directly over SSH. For OS-level HID checks (`⌘V` paste, Finder drag-drop, notifications), use `scripts/vm_test.sh`. Off a Mac (e.g. on a Linux server), `make typecheck` (when the branch changes Swift) and `make test-swift` run on `tryout.host` and fail when it can't be reached; `make build` / `restart` work only on a Mac.
- **Anything over ssh** (`peers.py`, `SshMux`, `SSHExecutor`, answers and reopens to a remote host): test it against `tests/ssh_loopback.py`, throwaway hosts behind a real sshd on 127.0.0.1 that can be stopped, dropped, frozen or made to refuse, never a real host. `tests/test_multi_host.py` covers the scripts between two of them; `--sshtest` (`app/Tests/SshTests.swift`, run by `make test-swift`) covers the app.
- **Pre-PR review gate:** Run `python3 scripts/audit.py review --path . --target main` before opening or merging a PR.

## Working on the code & Security Hygiene

- **GitHub issues & PR labels:** When opening a new GitHub issue or PR, check the repository's existing labels (`gh label list`) and apply the ones that fit (for example `ci`, `bug`, `enhancement`, `performance`, `security`, `refactor`, `polish`, `testing`, `documentation`, `priority::*`) instead of leaving items unlabeled or creating duplicate labels.
- **Adding a harness or model:** follow [`.claude/skills/harness/SKILL.md`](.claude/skills/harness/SKILL.md); `tests/test_contracts.py` names every list a new harness is missing from.
- **Python stdlib only (`scripts/`):** New scripts call `diag.install("<name>")` in `__main__` and wrap slow/failing work in `diag.span(...)`. Tests set `GREENLIGHT_HOME` to a tempdir before importing: never touch the real `~/.greenlight`.
- **Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn):** Build every test rig, scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` (for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).
- **Swift ↔ JS bridge:** Never use raw string interpolation inside `evaluateJavaScript(...)`. Always use `WKWebView.callJS(_:_:)` (`app/Sources/Config.swift`), or document genuinely raw expressions with `// safety-ok`.
- **Swift preferences & shell paths:** Always use `ud` instead of `UserDefaults.standard` (so `--uitest` stays isolated), `shellPath(_:)` for paths that may start with `~`, and `shellQuote(_:)` for arbitrary arguments.
- **Pure core:** every module in `scripts/_gl/`, `scripts/gl_core/` and `scripts/orch/` is pure unless `EFFECT_MODULES` (`scripts/check_safety.py`) lists it: no process, network or lock imports, and no importing an effect module or a top-level script. Take what it needs as an argument, or as a Protocol from `scripts/gl_core/capabilities.py`.
- **Python subprocesses:** Use argv lists; never add `shell=True` without owner-config justification and `# noqa: S602`.
- **HTML/CSP:** Keep `<meta http-equiv="Content-Security-Policy">` intact on `app/dashboard.html`, `app/terminal.html`, and `app/stage.html`. Never add inline event handlers (`onclick=`, etc.), and keep `stageWeb` free of `WKScriptMessageHandler`.
- **Modularity & tests:** Keep newly added Python functions in `scripts/` at or under **100 lines** and low complexity (`C901 <= 15`, enforced by `make check-diff`). Use `with open(...)` (`SIM115`), never leave `breakpoint()`/`pdb` (`T10`), and add tests in `tests/test_<module>.py` (script or `pytest` style — `scripts/run_py_tests.py` runs both and fails on empty files). Never weaken or skip existing assertions. `make typecheck-py` runs strict zero-error mypy across all of `scripts/` and `app/kokoro.py`.
- **Shell scripts:** Use `set -euo pipefail`, quote all expansions, and pass `shellcheck -S warning`.
- **Visual design:** Always design in Greenlight's own visual language, defined in [`brand/DESIGN.md`](brand/DESIGN.md): its tokens (`--ds-*` in the pages, `DS` in Swift), its component recipes (§10) and its do/don't list (§12). A UI change is done only when it passes the acceptance gate in §13: screenshots in light and dark, every state, and a fresh-eyes critique. `brand/README.md` is the short version.
- **Design tokens:** `brand/DESIGN.md`'s front matter is the token source. Never edit the generated `<style id="ds-tokens">` blocks or `app/Sources/Tokens.swift` by hand; change the spec and run `python3 scripts/tokens.py generate`. New UI code uses `--ds-*` / `DS` tokens, and `check_safety.py` enforces zero design-token drift.
- **Icons:** one set, `brand/icons/ui/*.svg` (16 grid, 1.5 stroke, round joins, `currentColor`; `-fill` names are the filled variants) plus the agents' marks in `brand/icons/marks/`. Use `dsIcon(name, px)` / `dsIconHTML` in the pages and `Image(ds: name, size:)` in Swift (`iconSize(pt)` for a size beside text); never inline an `<svg>` path or an SF Symbol in a custom view. Add or change an SVG, then run `python3 scripts/icons.py generate`; `icons.py sheet out.html` draws a contact sheet.
