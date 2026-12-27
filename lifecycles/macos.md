# Native Swift macOS Desktop PR/MR lifecycle

For native SwiftUI / AppKit macOS desktop repositories. Runs on your Mac automatically (`host=auto`) or offloads
builds and verification from a Linux devbox over `scripts/ios_bridge.py`. Uses isolated per-worktree bundle IDs,
isolated `UserDefaults` / `GREENLIGHT_APP_HOME` directories, background launches (`open -n -g`), and optional
ephemeral macOS VMs (`tart` / `lume`) so parallel agents never steal focus or touch live user data.

Options: `host=auto`

1. `mr_open` — An MR/PR exists for the branch. Owner: agent. Implement the goal, run unit tests via `python3 ~/.claude/skills/greenlight/scripts/lifestage.py selftest -- python3 ~/.claude/skills/greenlight/scripts/macos_app.py test`, audit entitlements with `python3 ~/.claude/skills/greenlight/scripts/macos_app.py audit-entitlements --base origin/main`, run `python3 ~/.claude/skills/greenlight/scripts/greenlight.py scan --workspace .`, then `python3 ~/.claude/skills/greenlight/scripts/audit.py gate push --execute` from the clean worktree. Put the draft PR/MR's exact title, body, and target branch in JSON outside the worktree and run `python3 ~/.claude/skills/greenlight/scripts/audit.py gate pr <metadata.json> --execute`.
2. `ci_green` — Every CI check on the head commit passed (or there is no CI). Owner: CI while running; agent when failed.
3. `no_conflicts` — No merge conflicts. Owner: agent (merge the target in; rebase a stack or a linear-history repo; regenerate `.xcodeproj` with `ios.py bootstrap --force` instead of hand-merging `project.pbxproj` when `project.yml` or `Project.swift` exists).
4. `verified` — A fresh verifier built and launched the isolated macOS app copy in the background (`macos_app.py run`), verified windows in Light and Dark appearances (`macos_app.py snap`), audited entitlements (`macos_app.py audit-entitlements`), checked `ios.py crashes` for zero `.ips` crashes, and recorded the verdict with `greenlight.py verify --evidence`, with a `--quality` for each quality it checked (bugs, reliability, security, speed, design, clean code, UX).
5. `ready` — Not a draft. Owner: greenlight, unless the goal says to keep it as a draft. Then ask the user.
6. `threads` — No unresolved review threads. Owner: agent (verify, then fix or reply, and resolve).
7. `approved` — The required approvals are in. Owner: reviewers.
8. `merge` — The forge reports it mergeable. Owner: me (asks you first by default; opt in with `auto_merge` / `automerge` in `Options:` or `"auto_merge": true` in config.json).

## Rules

- Always build, test, and run through `python3 ~/.claude/skills/greenlight/scripts/macos_app.py` (or `greenlight.py macos`) so each worktree gets an isolated bundle ID (`<bundle_id>.gl.<slug>`), isolated `GREENLIGHT_APP_HOME`, isolated `DerivedData`, and background-only launches (`open -n -g`).
- Never use raw `UserDefaults.standard` directly in app code when `GREENLIGHT_MACOS_BUNDLE_ID` / `--uitest` isolation is enabled; route preferences through a suite-scoped store so test runs never mutate the user's real settings.
- Never synthesize global mouse/keyboard HID events (`CGEvent` / AppleScript keystrokes) against the host Mac's live desktop; use PID-scoped Accessibility checks locally or Tier-2 ephemeral macOS VMs (`macos_app.py vm-test`) for OS-level HID, drag-and-drop, and TCC tests.
- Never weaken App Sandbox or Hardened Runtime entitlements to make a test pass; run `macos_app.py audit-entitlements --base origin/main` whenever `.entitlements` change.
- When fixing a bug that slipped past earlier verification, add a matching trigger to `## Checklist`.

## Checklist

- `**/*.swift` (SwiftUI/AppKit views): Run `macos_app.py test`, `macos_app.py run`, and `macos_app.py snap --variants light,dark`; inspect screenshots and confirm zero `.ips` crashes.
- `**/*.entitlements`, `**/Info.plist`: Run `macos_app.py audit-entitlements --base origin/main` and verify no unintended sandbox or Hardened Runtime regressions.
- `**/build.sh`, `**/release.sh`, signing/notarization scripts: Run `macos_app.py verify-release <app_path>` and confirm `codesign --deep --strict` and Gatekeeper assessment pass.
- `project.yml`, `Project.swift`, `Package.swift`, `*.xcodeproj/**`: Run `ios.py bootstrap --force` (if generated) and `macos_app.py build` to confirm a clean build.
- Global hotkeys, Finder drag-and-drop, pasteboard, Login Items, or TCC prompts: Run Tier-2 verification in a disposable VM via `macos_app.py vm-test`.
