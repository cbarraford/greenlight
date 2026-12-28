# Native Swift iOS PR/MR lifecycle

For native SwiftUI / UIKit iOS repositories. Runs on your Mac automatically (`host=auto`) or offloads Xcode and Simulator
commands from a Linux devbox over `scripts/ios_bridge.py`. Uses per-worktree cloned Simulators and isolated `DerivedData`
via `scripts/ios.py` so parallel agents never collide.

Options: `host=auto`

1. `mr_open` — An MR/PR exists for the branch. Owner: agent. Implement the goal, bootstrap the worktree (`python3 ~/.claude/skills/greenlight/scripts/ios.py bootstrap`) if `project.yml` or `Project.swift` is present, verify compilation and unit tests via `python3 ~/.claude/skills/greenlight/scripts/lifestage.py selftest -- python3 ~/.claude/skills/greenlight/scripts/ios.py test`, run `python3 ~/.claude/skills/greenlight/scripts/greenlight.py scan --workspace .`, then `python3 ~/.claude/skills/greenlight/scripts/audit.py gate push --execute` from the clean worktree. Put the draft PR/MR's exact title, body, and target branch in JSON outside the worktree and run `python3 ~/.claude/skills/greenlight/scripts/audit.py gate pr <metadata.json> --execute`.
2. `ci_green` — Every CI check on the head commit passed (or there is no CI). Owner: CI while running; agent when failed.
3. `no_conflicts` — No merge conflicts. Owner: agent (merge the target in; rebase a stack or a linear-history repo; regenerate `.xcodeproj` with `ios.py bootstrap --force` rather than hand-merging `.pbxproj` when `project.yml` or `Project.swift` exists).
4. `verified` — A fresh verifier built, launched, and visually verified the app on the worktree's isolated iOS Simulator on the current head commit (`ios.py run`, `ios.py snap --variants light,dark`, zero `.ips` crashes), and recorded the verdict with `greenlight.py verify --evidence`, with a `--quality` for each quality it checked (bugs, reliability, security, speed, design, clean code, UX).
5. `ready` — Not a draft. Owner: greenlight, unless the goal says to keep it as a draft. Then ask the user.
6. `threads` — No unresolved review threads. Owner: agent (verify, then fix or reply, and resolve).
7. `approved` — The required approvals are in. Owner: reviewers.
8. `merge` — The forge reports it mergeable. Owner: me (asks you first by default; opt in with `auto_merge` / `automerge` in `Options:` or `"auto_merge": true` in config.json).

## Rules

- Always build, test, and run through `python3 ~/.claude/skills/greenlight/scripts/ios.py` (or `greenlight.py ios`) so each worktree uses its own cloned Simulator (`GREENLIGHT_SIM_UDID`), isolated `DerivedData`, and shared SwiftPM cache.
- Never commit `DerivedData/`, `xcuserdata/`, `*.xcresult`, or secret `.xcconfig` files; put gitignored config templates in `.greenlight.json`'s `ios.copy_files` list.
- Give interactive SwiftUI/UIKit controls stable `.accessibilityIdentifier(...)` values so automated UI tests and verifiers can drive them reliably.
- Never claim an iOS UI change works from compilation alone: launch the app in the Simulator, verify both Light and Dark appearances, and check `ios.py crashes` for `.ips` crash reports.
- When fixing a bug that slipped past earlier verification, add a matching trigger to `## Checklist`.

## Checklist

- `**/*.swift` (SwiftUI/UIKit views): Run `ios.py test`, `ios.py run`, and `ios.py snap --variants light,dark`; inspect both light and dark screenshots and confirm `ios.py crashes` reports zero crashes.
- `project.yml`, `Project.swift`, `*.xcodeproj/**`: Run `ios.py bootstrap --force` and `ios.py build` to confirm a clean build with no missing file references.
- `**/Info.plist`, `**/*.entitlements`: Verify required privacy usage description strings (`NSCameraUsageDescription`, etc.) and signing/capability settings match the change.
- `Package.swift`, `**/Package.resolved`: Run `ios.py build` and `ios.py test` to verify SwiftPM resolution and compilation.
- `**/*Tests/*.swift`: Run tests via `lifestage.py selftest -- python3 ~/.claude/skills/greenlight/scripts/ios.py test` and verify zero skipped or weakened assertions.
