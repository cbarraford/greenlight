---
name: harness
description: Add or change a coding-agent harness (a CLI greenlight runs, like claude, codex, opencode, pi, gemini, agy) or the models one offers. Use for "add <cli> as a harness", "support <agent>", "add model <id>", "new Claude/GPT/Gemini model", "harness X changed its flags", or when a harness or model shows up wrong in the app's pickers, dispatch, chat, usage meters or the Basement.
---

# Harnesses and models

A **harness** is an agent CLI greenlight drives headless (chat, automations, dashboard calls) and interactive (Basement/Orca
terminals). `scripts/harness.py`'s `H` is the source of truth for the names; about two dozen other places list them too
(Python modules that avoid importing `harness`, the Swift app, the pages). `tests/test_contracts.py::test_every_harness_list_names_every_harness`
checks every one of those lists against `H` and names each site a new harness is still missing from.

## Add a harness

### 1. Collect the CLI's facts first

Install it and read its `--help` (and its docs for the stream format). Write these down before touching code:

| Fact | Examples from existing harnesses |
|---|---|
| Headless one-shot invocation, prompt on stdin or as an arg | `claude -p`, `codex exec … -`, `opencode run`, gemini: stdin when not a TTY |
| Safe permission args (edits only / sandboxed) and full-bypass args | `--permission-mode acceptEdits` / `bypassPermissions`; none at all → `safe: None` (pi: runs only with bypass) |
| Toolless/read-only mode for untrusted prompts | `claude --tools ""`, `codex -c sandbox_mode=read-only`; none → `None` |
| System-prompt flag | `--append-system-prompt`; none → `system: False` (it rides in the first message) |
| Model and effort flags | `--model`/`-m`; `--effort`, `-c model_reasoning_effort=`, `--variant`, `--thinking`, or effort baked into the id (agy) |
| Streaming JSON output and its event shape | `--output-format stream-json`, `--json`, `--format json`, `--mode json` |
| Resume a session by id; continue the last one in this folder | `--resume ID` / `--continue`; `resume ID` / `resume --last` |
| Interactive launch with a first prompt | `-- PROMPT`, `--prompt`, `-i` |
| Folder-trust and approval prompt text in its TUI | "Do you trust this folder?", "Allow execution of …?" |
| Process names it runs as | `codex` or `node`; `opencode`, `node` or `bun` |
| Where its session transcripts and usage/plan quota live | `~/.codex/sessions`, an auth file, a usage endpoint |

### 2. Wire it in

1. `scripts/harness.py`: add it to `H` (`safe`, `bypass`, `system`), then add an explicit branch everywhere a function
   switches on the name. **Several fall through to another harness's flags** rather than failing: `argv` (the final `else`
   is pi's), `resume_cmd` (falls to `--resume ID`), `model_args` (falls to `--model`), `interactive`'s first-prompt flag
   (falls to `-- PROMPT`). Also: `argv`'s toolless `perms` dict, `CONTINUE`, `models()` (add it to the static list, or a
   dynamic lister like `_agy_models`), `answer()` if its toolless stdout isn't the plain reply, `_TOOLLESS_ISOLATE_CWD` if
   it reads repo config from its cwd, `ALIASES` if an ADE calls it something else, and the module docstring.
2. Run the drift test and fix each site it names:
   ```bash
   uv run --no-project --with pytest python -m pytest -q tests/test_contracts.py -k every_harness
   ```
   If you move or rename one of those lists, update `_HARNESS_LIST_SITES` in that test (a stale anchor fails it).
3. Behaviour the test can't check. Decide for each; most need code:
   - `scripts/chat_norm.py`: `Norm.<name>(event)` maps its stream JSON to the app's events (copy the nearest existing one).
   - `scripts/harness_limits.py`: `_window_applies` (which usage windows cap which models) and `is_limit_error`'s patterns if its quota message is new.
   - Plan usage and its footer meter: see [Usage](#usage-plan-quota-and-the-footer-meters) below.
   - `scripts/worktree_trust.py`: `trust_args`, if it has a folder-trust gate greenlight should pre-answer.
   - `scripts/ade_common.py`: prompt patterns (`trust`, `command`, `edit`, …) so the board reads its TUI as waiting on you.
   - `scripts/ade_basement.py`: `agent_type` (title glyph or command name → harness); `scripts/session_reaper.py` if its
     footer/draft lines are unusual.
   - `scripts/external.py`: `PACKAGES` if it runs as `node`/`bun` with a recognisable package path.
   - `scripts/agent_sessions.py` / `session_reaper.TRANSCRIPTS`: only if greenlight can read its transcripts.
   - Subsets by design: `bughunt._REVIEW_SAFE_HARNESSES` (only if its toolless mode is truly read-only),
     `llmInvocation` in `ModelCatalog.swift` (the app's own quick calls: claude/codex/agy).
   - UI: `harnessIcon`/`glanceMark`/`umMark`/`CommandPalette` icon (default `terminal`; a brand mark goes in `brand/icons/marks/`,
     then `python3 scripts/icons.py generate`, never an inline SVG), `ModelManufacturer` in `ModelCatalog.swift`,
     `terminal.html`'s interactive launch line, `app/web/shared/sessions.js`'s `RESUME_ID` (another contract test).
   - `scripts/uitest.py`: a stub binary for it beside the others.
4. Docs: `README.md` (supported CLIs, the safe/bypass table, usage sources), root `SKILL.md` (`--provider` list), and the
   chat's system prompt in `scripts/chat.py` (its "Agents:" line).
5. Tests: add its argv/interactive/resume cases to `tests/test_harness.py`, a `Norm` case to the chat tests, and a usage
   case if you added a source.

## Usage: plan quota and the footer meters

Every harness gets a usage entry, even one that can't report: the footer then says "n/a" and why, instead of leaving the
agent out silently.

**How the data flows.** `usage.SOURCES[name]()` is called by `usage.fetch`, cached in `$GREENLIGHT_HOME/usage.json`
(a minute, longer when rate-limited), and returned by `usage.current()` in config `agents` order. From there it goes to three places:
- **The footer meters** in Greenlight Center and the Basement: `dash.py` serves it, `app/web/shared/usage_meters.js` draws it
  (a mark, a bar, % used and the tightest window's reset; a click opens every window). That file is a shared block:
  edit it, then run `python3 scripts/web_build.py generate` to copy it into `dashboard.html` and `terminal.html`.
- **The menubar glance**: `glanceMeters` in `app/Sources/MenuBarPopover.swift` shows only the windows labelled `5h` and `week`,
  matched as a whole word. Any other label shows in the footer only.
- **Routing**: `harness_limits.is_capped` / `_window_applies` and `guardrails`' quota throttle read the raw cache. A window at
  100% takes that harness, or just the models its label names, out of rotation until it resets.

**Write the source** (`scripts/usage.py`, beside the others; add its line to the module docstring):
- Return `{"windows": [{"label", "pct" (0–100 used), "resets" (epoch s or None)}], "plan"?, "note"?, "src"?}`.
- `raise SignedOut()` when it isn't signed in: it's left out of the footer.
  `raise Unavailable(note, plan)` when it is signed in but has no usage API: it shows n/a with the note. Say where the user can see their usage (see `opencode()`).
  `raise Failed(note, code)` when the read fails: the meter keeps its last windows. `code` is a diag token such as `expired`, `auth` or `http`.
- Read credentials where the CLI keeps them (honour its env override for the folder). Never copy them, and never refresh a
  token: an expired one is `Failed(..., "expired")`, and the CLI renews it on its next run. Use the helpers: `_json`, `_get`
  (timeout plus the cache's rate-limit wait), `_expired`, and `google_pools` for Google's quota buckets.
- A harness that signs in through another provider's plan reuses that provider's source (`pi()` → claude's or codex's endpoint).
- Labels: `5h` and `Week` for rolling windows (the glance needs them). Name per-model pools after the family
  (`Opus`, `Flash`, `Pro`) so `_window_applies` caps only those models, and extend `_window_applies` when the new
  harness's labels mean something new.
- Add the source to `SOURCES` and the display name to `NAMES` (the drift test checks both).

**The meter's mark**: `umMark` in `usage_meters.js` and `glanceMark` in `MenuBarPopover.swift`, both defaulting to `terminal`.
A new mark goes in `brand/icons/marks/`, then `python3 scripts/icons.py generate`.

**Test it**: add a case to `tests/test_usage.py` (the `provider_home` fixture fakes the CLI's files; stub `_get`). Cover
signed in, signed out, an expired token and a bad answer. Then run `usage.py --force` against a real sign-in and look at the
footer: in light and dark, at 0%, near the limit (80%, amber), at the limit (100%, red), n/a and refresh failed.

## Add or change a model

Models route by id, not by a table: `harness.harness_of` (Python) and `harnessOf` (Swift, `ModelCatalog.swift`) must agree.

- **Same family as an existing prefix** (`claude-*`, `gpt-*`/`codex-*`/`o<N>`, `gemini-*`/`gpt-oss-*` → agy): nothing to route.
  Claude models are static: add to `CLAUDE_MODELS` (`scripts/harness.py`), the app's built-in fallback `models`
  (`ModelCatalog.swift`, shown until `harness.py models` answers), `claudeInputPrice` (Swift cost rank) and `PRICES`
  (`scripts/log_view.py`, prefix-matched, longest first). Codex and agy list theirs dynamically (`codex` cache, `agy models`).
- **A new family or prefix**: extend `harness_of` and `harnessOf` together, plus `ModelManufacturer.of` (Swift) and
  `harness_limits._model_family` if its quota is pooled per family. Ids any harness can take as `<harness>:<model>` need no code.
- **Display**: `modelIcon` and `modelCostRank` key off name tokens (`opus`, `flash`, `argon`, …): add the new tier word.
- **Effort**: `modelSupportsEffort` (Swift) and `EFFORT_SUFFIX` (Python) when an id bakes its effort in.
- **A new default**: `HAIKU` in `harness.py`/`decide.py` and the `savedModel(... fallback:)` values in `Core.swift`.
- Update the expectations in `app/Tests/CoreTests.swift` (catalog grouping and ordering) and `tests/test_harness.py`.

## Verify

Run all six gates in `AGENTS.md`: `make lint`, `make test-py`, `make test-js`, `make typecheck`, `make check-diff`, and
`make coverage`. Run `audit.py review` before opening a PR, and the Mac UI gates
(`tryout.py run --gates test-ui,test-webkit --screenshots`) if `app/` changed. Then run the real CLI once through
`harness.py` (a headless `chat.py` turn on a scratch `CHAT_DIR`, and an interactive Basement launch) so you see its real
stream and prompts, not just argv in a test.

## Reviewing a harness or model change

`lifecycles/greenlight.md`'s `## Checklist` has a trigger for changes to `scripts/harness.py`, `ModelCatalog.swift`
and `usage.py` that points here, so the PR reviewers, the verifier and the nightly bug hunt each walk this skill against the
diff. As a reviewer: go through every section above, and flag anything missing that the change doesn't explain away.
A behaviour gap (a fall-through branch, no `Norm`, a usage source that never says signed out) is a finding even when every test passes.
