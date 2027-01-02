---
name: harness
description: Add or change a coding-agent harness (a CLI greenlight runs, like claude, codex, opencode, pi, gemini, agy) or the models one offers. Use for "add <cli> as a harness", "support <agent>", "add model <id>", "new Claude/GPT/Gemini model", "harness X changed its flags", or when a harness or model shows up wrong in the app's pickers, dispatch, chat, usage meters or the Basement.
---

# Harnesses and models

A **harness** is an agent CLI greenlight drives headless (chat, automations, dashboard calls) and interactive (Basement/Orca
terminals). `contracts/harnesses.json` defines the harness names and aliases. `scripts/harness.py` builds `H` from the generated registry.
`tests/test_contracts.py::test_every_harness_list_names_every_harness`
checks the Python, Swift and web harness lists against `H` and names each site a new harness is still missing from.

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
| How it lists available models | CLI subcommand (`agy models`, `gemini models -o json`, `opencode models`, `pi --list-models`), JSON-RPC (`codex app-server` `model/list`), or provider API (`api.anthropic.com/v1/models`) |
| Where its session transcripts and usage/plan quota live | `~/.codex/sessions`, an auth file, a usage endpoint |

### 2. Wire it in

1. Add the harness to `contracts/harnesses.json`. Choose safe and bypass permissions explicitly. Run
   `python3 scripts/contracts.py generate` for `scripts/_gl/harnesses_gen.py`, `app/Sources/HarnessesGen.swift`
   and `app/web/shared/harnesses_gen.js`, then `python3 scripts/web_build.py generate` to sync the pages.
   Register its adapter in `scripts/harnesses/__init__.py` under the canonical name. Order matters: `identify_agent`
   uses first-match, while `ade_common.prompt_ask` picks the last matching prompt (`hits[-1]`) so later adapters win on
   the same row. Check alias lookup with `get_adapter`.
   In `scripts/harness.py` and `scripts/harness_models.py`, add an explicit branch everywhere a function
   switches on the name. **Several fall through to another harness's flags** rather than failing: `argv` (the final `else`
   is pi's), `model_args` (falls to `--model`), `interactive`'s first-prompt flag
   (falls to `-- PROMPT`). For `resume_cmd`, set `resume_args` with one standalone `{id}` and match
   `resume_template` to the harness name followed by those tokens. Check the separate OSC allowlist. Also: `argv`'s toolless `perms` dict, `CONTINUE`, dynamic model discovery in `scripts/harness_models.py`
   and `_catalog`/`_MODEL_HARNESSES` in `scripts/harness.py` (always wire live discovery — never a static-only list when the CLI or
   provider API can list models), `answer()` if its toolless stdout isn't the plain reply, `_TOOLLESS_ISOLATE_CWD` if
   it reads repo config from its cwd, contract aliases if an ADE calls it something else, and the module docstring.
2. Run the drift test and fix each site it names:
   ```bash
   uv run --no-project --with pytest python -m pytest -q tests/test_contracts.py tests/test_harnesses_contract.py -k harness
   ```
   If you move or rename one of those lists, update `_HARNESS_LIST_SITES` in that test (a stale anchor fails it).
3. Behaviour the test can't check. Decide for each; most need code:
   - `scripts/chat_norm.py`: `Norm.<name>(event)` maps its stream JSON to the app's events (copy the nearest existing one).
   - `scripts/harness_limits.py`: `_window_applies` (which usage windows cap which models) and `is_limit_error`'s patterns if its quota message is new.
   - Plan usage and its footer meter: see [Usage](#usage-plan-quota-and-the-footer-meters) below.
   - `scripts/worktree_trust.py`: `trust_args`, if it has a folder-trust gate greenlight should pre-answer.
   - `scripts/harnesses/`: adapter prompt patterns (`trust`, `command`, `edit`, …) so the board reads its TUI as waiting on you.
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

## Dynamic model discovery (no code change for new models)

Every provider discovers its available models dynamically via `scripts/harness_models.py` (invoked in parallel by
`harness.py models [--refresh]`), cached per harness in `$GREENLIGHT_HOME/models-<harness>.json` for `MODEL_CACHE_TTL`
(1 hour). Showing a `ModelSelector` (a model setting's row) triggers a debounced live refresh (`TelemetryStore.refreshModelsOnAppear` →
`harness.py models --refresh`), `TelemetryStore.loadModels` also refreshes after 1 hour, and the picker it opens
(`ModelPicker`) has a manual Refresh button. The picker's names come from the id (`cleanModelName`): a brand or a provider path it
spells wrong needs a word in `modelWords` or a case in `modelRouteName`.

| Harness | Live discovery source | Fallback chain |
|---|---|---|
| `claude` | `GET https://api.anthropic.com/v1/models?limit=100` using `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `~/.claude/.credentials.json`, or macOS Keychain (read-only, never refreshes tokens) | Fresh cache → live API → stale cache → bundled `CLAUDE_MODELS` |
| `codex` | `~/.codex/models_cache.json` when fresh, else `codex app-server --listen stdio://` JSON-RPC `model/list` (also on `--refresh`) | Fresh cache → live RPC → stale cache → `unavailable` |
| `agy` | `agy models` (tab-separated `slug\tlabel`, ANSI-stripped) | Fresh cache → live CLI → stale cache → `unavailable` |
| `gemini` | `gemini models -o json` (with text fallback, ANSI-stripped) | Fresh cache → live CLI → stale cache → bundled `GEMINI_FALLBACK_MODELS` |
| `opencode` | `opencode models` (`--refresh` when refreshing, ANSI-stripped) | Fresh cache → live CLI → stale cache → `unavailable` |
| `pi` | `pi --list-models` (ANSI-stripped) | Fresh cache → live CLI → stale cache → `unavailable` |

**Zero-code-change contract for new models:**
- **Routing:** Models route by prefix, not by a static table: `harness.harness_of` (Python) and `harnessOf` (Swift,
  `ModelCatalog.swift`) must agree. Any new `claude-*`, `gpt-*`, `codex-*`, `o<N>`, `gemini-*`, `gpt-oss-*`, or
  `<harness>:<model>` ID routes automatically.
- **Ranking & display:** `modelCostRank` falls back to family-level pricing for unknown `claude-*` versions (`fable`,
  `opus`, `sonnet`, `haiku`) and codename tiers for other providers, preserving newest-first API/CLI order within equal
  ranks. `modelIcon` falls back to the harness's brand mark for unknown codenames. `splitBakedEffort` collapses
  `agy` baked-effort variants (`-low`, `-medium`, `-high`, `-xhigh`, `-max`) automatically.
- **New harness rule:** When adding a harness, always wire a dynamic lister in `scripts/harness_models.py` with
  per-harness disk caching (`models-<harness>.json`), `--refresh` support, and a stale-cache/bundled fallback.

**When a code change *is* still needed:**
- **A brand-new family or routing prefix:** extend `routing_prefixes` in `contracts/harnesses.json` (and regenerate),
  `harnessOf` + `ModelManufacturer.of` in `ModelCatalog.swift`, and `harness_limits._model_family` if its quota is
  pooled per family. IDs scoped as `<harness>:<model>` need no code.
- **A new baked-effort suffix:** extend `effort_suffixes` and `ui_efforts` in `contracts/harnesses.json` (and regenerate)
  plus `stripEffortLabel` in `ModelCatalog.swift`.
- **A new default or cost table entry:** `default_fast_model` in `contracts/harnesses.json` (`HAIKU`), `savedModel(... fallback:)`
  in `Core.swift`, `bundled_models` / `claude_models` (offline cold-start fallback only), and `PRICES` in `scripts/log_view.py`
  (prefix-matched, longest first, for spend reporting).
- Update expectations in `app/Tests/CoreOfflineTests.swift` (catalog grouping and ordering) and `tests/test_harness.py`.

## Verify

Run every gate in `AGENTS.md`'s "Required Verification Gates". Run `audit.py review` before opening a PR, and the Mac UI gates
(`tryout.py run --gates test-ui,test-webkit --screenshots`) if `app/` changed. Then run the real CLI once through
`harness.py` (a headless `chat.py` turn on a scratch `CHAT_DIR`, and an interactive Basement launch) so you see its real
stream and prompts, not just argv in a test.

## Reviewing a harness or model change

`.greenlight/checklist.md` has a trigger for changes to `scripts/harness.py`, `ModelCatalog.swift`
and `usage.py` that points here (add new checklist items in `.greenlight/checklist/<branch name with slashes as dashes>.md`), so the PR reviewers, the verifier and the nightly bug hunt each walk this skill against the
diff. As a reviewer: go through every section above, and flag anything missing that the change doesn't explain away.
A behaviour gap (a fall-through branch, no `Norm`, a usage source that never says signed out) is a finding even when every test passes.
