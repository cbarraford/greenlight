# greenlight PR lifecycle

This repo on GitHub. Same steps as `default.md`, run on the PR with `gh`. The maintainer is the only
reviewer, and GitHub won't let them approve their own PR, so a graded end-to-end try-out (`verified`) and
three independent reviews (`reviewed`) stand in for an approval: once they pass, greenlight merges by itself
(`automerge`). Running `verified` before `reviewed` catches runtime, UI, and macOS regressions before paying
for three full code reviews; any commit pushed during review invalidates `verified`'s SHA pin automatically.
There's no deploy step: a merged PR is done, and cleanup removes its workspace. Updating the host's skill
checkout to `main` (and `app/build.sh` when `app/` changed) is the maintainer's, outside the lifecycle.

Options: `automerge`

1. `mr_open` — A PR exists for the branch (Orca's linked PR, else the head branch, else the open PR that closes the goal's issue). Owner: agent. Implement the goal, optionally pin 3–5 acceptance scenarios with `python3 ~/.claude/skills/greenlight/scripts/lifestage.py scenarios --set "..."`, run `python3 ~/.claude/skills/greenlight/scripts/greenlight.py scan --workspace .`, then `python3 ~/.claude/skills/greenlight/scripts/audit.py gate push --execute` from the clean worktree to audit and push the exact commit (add `--target <base branch>` when the PR will target a nondefault branch). Put the draft PR's exact title and body, including `Closes #N`, in a JSON file outside the worktree as `{ "title": "...", "body": "...", "target": "<base branch>" }`, then run `python3 ~/.claude/skills/greenlight/scripts/audit.py gate pr <metadata.json> --execute` to audit and create it. Use the push gate again for every later agent push.
2. `ci_green` — Every check on the head commit passed (or there are none). Owner: CI while running; agent when one failed.
3. `no_conflicts` — GitHub reports no conflicts. Owner: agent (rebase).
4. `verified` — A fresh verifier tried the change out end to end at the real user surface and graded it on the 5-dimension quality rubric (`goal_fit`, `surface_realism`, `ux_craft` when UI changed, `ergonomics`, `proof_completeness`; ship bar ≥ 4.0/5 average, every dimension ≥ 3.0, all hard gates green, zero unproven touched surfaces). Owner: agent (fresh context, preferring a different model family from the builder). Run `python3 ~/.claude/skills/greenlight/scripts/tryout.py run --base origin/main --reuse-ci` (reuses tree-cached gates and green CI checks on clean `HEAD`, and offloads Swift/WebKit/UI/`--uitest` checks and screenshots to `mini` via `config.json`'s `tryout.host`/`tryout.hosts` or `--host mini`), exercise real user flows and edge cases, and record the SHA-pinned verdict with `python3 ~/.claude/skills/greenlight/scripts/greenlight.py verify <project> <iid> auto --sha <sha> --score ... --grade-file ...`. Pure `docs`-tier diffs (`.md`/`.txt`/`.rst` outside `app/`/`brand/`/`prompts/`/`lifecycles/`/`scripts/`/`tests/`/`.github/`, no pinned scenarios) may fast-track via `tryout.py run --reuse-ci --grade --record <project>#<iid>` (or orchestrator pre-bake auto-verify) without a full verifier session. Never wave through unproven macOS/UI changes: if `mini` is unreachable when `app/` changed, record `--unproven` so it escalates to the maintainer instead of automerging.
5. `reviewed` — Three independent reviews of the PR's whole diff found nothing left to fix. Owner: agent. Run the three in parallel, each in a fresh context given only the goal and the diff: one per agent where installed (a Claude subagent, `codex exec`, `opencode run`), else three Claude subagents (correctness; edge cases and lost data; simplicity). Verify each finding with a subagent told to refute it, fix the real ones (with a test when it's logic), push, and list in the PR what each reviewer found and what changed. Commits pushed after the label get the same three reviews on their own diff (and re-trigger `verified`'s SHA pin) before the PR merges. Done: `label=reviewed`
6. `ready` — Not a draft. Owner: greenlight (`gh pr ready`), unless the goal says to keep it as a draft. Then ask the user.
7. `threads` — No unresolved review threads. Owner: agent (verify, then fix or reply, and resolve).
8. `merge` — GitHub reports it mergeable. A PR into `main` is merged by greenlight (`gh pr merge --merge`) once every step above passes; a goal that says "hold" still comes to the user. A PR stacked on another branch waits on that branch's PR to merge first; greenlight never merges it into the side branch.

## Rules

- Keep `scripts/` stdlib-only Python (no third-party runtime dependencies).
- Every behavioral change needs a test exercising the real code path, not mocks that hide the logic.
- Verify UI changes through real user interactions (clicks, keyboard shortcuts, file inputs, drag), never by declaring victory from `page.evaluate()` shortcuts alone; list anything that could not be proven in the PR description and `--unproven`.
- When fixing a bug that slipped past earlier verification, add a matching trigger to `## Checklist` so that class of bug is caught upstream from then on.

## Checklist

- `scripts/*.py`: Run `make lint` and `make test-py`.
- `scripts/greenlight.py` (scan, lifecycle, or `last.json` schema): Check backward compatibility with an existing `~/.greenlight/last.json`, and that `lifecycle_doc` / `lifecycle_md` round-trip.
- `scripts/term_bridge.py`, `scripts/ade_basement.py`, `scripts/tmux_server.py` or `app/Sources/App.swift` `paneCmd` (anything that starts `tmux -L greenlight`): On the Mac the server must still come from `tmux_server.py ensure` (launchd): after a fresh start `python3 scripts/tmux_server.py status` shows `"launchd": true`, and no test's `gl-*` socket ever gets a LaunchAgent.
- `scripts/tryout.py`, `scripts/verify_grade.py`: Run `tests/test_tryout.py`, verify diff-tier classification, rubric threshold enforcement, and `tryout.py doctor --host mini` when `mini` is reachable.
- `app/dashboard.html`: Run `node tests/test_dashboard.cjs` and `tryout.py run --host mini --screenshots`; drive changed dialogs, sheets and cards through real user actions and confirm zero `pageerror`s.
- `app/dashboard.html` Stats sheet: Run `BROWSER=webkit node tests/test_stats.cjs`; click 7d/30d after a snapshot refresh and a stats response, and confirm the active control keeps focus. In the app, drive it with `uitest.py nclick`/`key` (real AppKit events, no Accessibility grant needed).
- `app/terminal.html`: Run `node tests/test_terminal.cjs` and `tryout.py run --host mini --screenshots`; check the keyboard shortcuts (`⌘B`, `⌘T`, `⌘W`, `⌘J`), sidebar collapse and restore, and zero `pageerror`s.
- `app/*.html` (a button whose click re-renders its own panel, like Files Retry, or a focus trap): macOS WebKit doesn't focus a clicked button and its own Tab skips buttons, so run the page's suite with `BROWSER=webkit` on the mini, confirm focus stays in the view after the click and its response, and make a trap move focus on every Tab, not only at the ends.
- `app/Sources/*.swift`: Run `tryout.py run --host mini --screenshots --fuzz` (`typecheck`, `test-swift`, `test-ui`, `test-webkit`, short `bughunt` fuzz), and confirm every `dash.py` JSON key the change reads matches the Swift side (`RulesStore` and the message handlers).
- `app/Sources/*.swift` (a SwiftUI view that reads `isDark`, `fg`/`sub`/`dim` or `DS.Palette` colours): Flip light ↔ dark while the view is open and check every row re-inks, `ForEach` rows and small `View` structs with unchanged data included (key them on `c.look` or pass it in); a render test drawing it after a flip vs. opened fresh (`runGlanceRenderUnitTests`) catches it.
- `scripts/chat.py`'s base prompt or `voiceNote` (`app/Sources/VoiceViews.swift`): Check that every reply form the base prompt prescribes (like `blocked: <the exact call>`) has a voice-mode form in `voiceNote` that keeps commands, paths, URLs and IDs after `[screen]`, never in the spoken gist.
- `scripts/greenlight.py` `screen()` or `scripts/ade_common.py` (reading an agent's terminal: idle prompt, draft, busy): Test with real screen text that has Claude's custom status line and its `-- INSERT -- ⏵⏵ auto mode on` line under the input box's bottom rule, and the negatives under that footer: an unsent draft, a numbered permission prompt, a spinner above the box, and a spinner above a task list as long as the screen read (60 rows) with the classifier forced to `finished`.
- `scripts/greenlight.py` `find_mr`, `holds_tip` or `_own_reflog` (matching a workspace to its MR/PR): Run `tests/test_find_mr.py`, then a read-only `RowScanner.find_mr` over every live worktree and compare with main: a merged PR (squash, merge commit, GitLab rebase before merge) stays found, with and without a local follow-up, and a reused branch name (fresh, renamed, fast-forwarded) adopts nothing.
- `scripts/orchestrate.py` or `scripts/fullsend.py` (a mode that changes who judges a workspace, like joining full send or Steward): Give the card a verdict and an open `@stuck` ping from before the change, and drive `plan_tick` then `act`: the new mode's model judges it once, its ping is reused or resolved (never a second one), and a user's answer or a rule's verdict stands. A sibling parked on such a question must not defer its hunk-conflict siblings.
- `prompts/*.md`, `lifecycles/*.md` or `SKILL.md`: Check that template placeholders match `COMMON` / `KINDS` in `scripts/dash.py` and that no standing rule contradicts `scripts/greenlight.py`.

## Local Checks

- `lint` — `make lint` Glob: `scripts/*` `tests/*` `app/*.html` `app/*.js` `app/*.sh` `app/kokoro.py` `brand/*` `.githooks/*` `Makefile` `ruff.toml` `pyproject.toml` Timeout: `300`
