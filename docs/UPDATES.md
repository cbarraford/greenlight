# Over-the-air updates: design

Status: backend updater and release pipeline built (`scripts/update.py`, `scripts/release.py`, `app/release.sh`, `.github/workflows/release.yml`); version checks between the app and the backend built (`PROTOCOLS`, `app/Sources/Setup.swift`); in-app update UI pending.

## Goals (decided)

1. **Anyone can download Greenlight and keep it current**: no clone and no compiler on the Mac.
2. **The user is asked first**: Greenlight never restarts itself without a yes.
3. **Two channels**: `stable` (tagged releases) and `main` (every merge to main).
4. **Chief turns survive the restart**: a turn that is running finishes, and its reply shows after relaunch.
5. **Terminals come back with their history**: the scrollback too, not just tmux's current screen.

A restart must leave everything as it was: windows, floors, terminals, chats, automations and workspace agents.

## One release ships both halves

Today the Mac app and the backend (`scripts/`, `SKILL.md`, `lifecycles/`, `prompts/`) are installed separately (`build.sh`, and
`git clone` plus `sync.sh`). They talk over ssh, so automatic updates would let them drift apart. Instead:

- **`Greenlight.app` carries its backend** in `Contents/Resources/backend/`, at the app's own version.
- **The app installs that backend** where Greenlight runs: locally, or over ssh on `GREENLIGHT_HOST`. That replaces `sync.sh` for
  people who download the app.
- **A checkout with `.git` is "managed by git"**: the app never overwrites it. It only tells you when the checkout is behind its
  own version. Developers keep working as they do now.
- **The two halves check each other's version** before the app runs a command: see Compatibility below.

## Compatibility

Either half can be updated first, on every machine Greenlight runs on.

- **The contract has a number.** `appProtocol` in `app/Sources/Config.swift` is the app's. The `PROTOCOLS` file at the root lists the
  ones a backend serves. A backend without the file serves protocol 1.
- **When to raise it**: a change to a command's input or output that the last release's app or backend would get wrong. A new field or a new
  command isn't one. Raise `appProtocol`, add the number to `PROTOCOLS`, and keep the one before, still answered the old way.
- **The check runs with the command.** The app puts a line of `sh` before each backend command, local or over ssh, that reads `PROTOCOLS`
  on that machine (`protocolGate`). No match: nothing runs, and it exits 96. So it holds for a backend that changed a second ago, and
  costs no extra round trip. `diag.py` and `update.py` always run, since they find and fix a mismatch.
- **What isn't checked**: terminals. A pane talks to tmux, so it stays open and usable whatever the versions are.
- **On a mismatch** the app opens the setup window once per host, which says which side is older. Exit 96 in a chat says the same.
  - The backend is older: **Update Greenlight** installs the app's own copy, but only over a versioned install. A checkout, a copy or
    a link belongs to whoever made it, so the window says how to update that instead. An app without a backend inside (a build of your
    own) never installs one.
  - The app is older: **Get the latest Greenlight** opens the releases page. The app never puts an older backend over a newer one.
- **Saved state**: scripts that read or write it refuse with the same exit 96 when it's from a newer schema than they can read. See
  State and schema.
- **Agent hooks and briefs name `code/current`** (`update.stable_script`), not a version's folder, which is deleted a day after it's replaced.

## The first install

Built in `app/Sources/Setup.swift`. Only an app that carries a backend does any of this; a build from a checkout doesn't.

- **At launch** the app asks to be moved if macOS runs it from a temporary copy, a read-only volume or Downloads. Otherwise it runs one
  probe in plain `sh` on the host greenlight runs on (this Mac, or over ssh). The setup window opens when that host has no Greenlight or
  no Python 3.12. A host that doesn't answer is left to the dashboard's own offline state. Help › Set Up Greenlight… opens it any time.
- **The probe isn't `diag.py doctor`**, which needs the Python it would be checking for. It never runs Apple's stand-ins at
  `/usr/bin/python3` and `/usr/bin/git`, which put up a dialog on a Mac without the Command Line Tools.
- **What it asks for**: Python 3.12+, tmux, git, Worktrunk, `gh` or `glab` signed in, and one agent CLI. Only Python is needed to install.
  It prints one block of commands for what's missing: Homebrew on a Mac, apt on Debian, Ubuntu, and other `apt-get` systems, nothing for other systems.
  `.github/workflows/clean-install.yml` runs the Mac's from nothing every week. The Linux ones were run by hand in clean Ubuntu 24.04
  and 22.04 containers.
- **Installing** sends `Resources/backend.tar.gz` to that host, runs its own `update.py install` and `swap --fresh`, then a bounded first
  scan (a failed or timed-out scan doesn't undo the install). A checkout, a copy, a link, an already-active managed install, or anything
  else at the skill path is left alone, and the window says so. An older versioned install is updated with a plain `swap`
  (Compatibility above).
- **Which Python**: when the host's plain `python3` is too old, the app remembers the folder of the one it found and puts it first in
  `PATH` for every later command there (`pythonPath`).
- **Before setup**, commands for this Mac's scripts fail at once with a reason (`waitsForSetup`).

## Building and signing (CI)

Built in step 5; `docs/RELEASING.md` has the setup and how to cut a release.

- **`.github/workflows/release.yml`** runs on a fresh GitHub-hosted macOS runner (the `xcode-27` image), and only in this repo.
  - **Stable**: a `vX.Y.Z` tag on a commit that's on main.
  - **Main**: every push to main, once the repo variable `RELEASE_MAIN` is on.
- **`app/release.sh`** builds the app for Apple silicon on macOS 15 or later, with the backend tarball inside (`Resources/backend.tar.gz`).
  It signs with the **Developer ID Application** cert under the hardened runtime, whose only entitlement is the mic. Then it
  **notarizes** (`notarytool`), staples and zips. Without the cert it signs ad hoc, and the feed records that; a stable release
  refuses to.
- **`app/bundle.sh`** writes the `Info.plist` and copies the resources, for both `build.sh` and `release.sh`.
- **`scripts/release.py`**: the version, a reproducible backend tarball, the notes, and the feed, which it signs and checks.
- **Why Developer ID**: the signing identity stays the same from release to release. macOS keeps the mic, speech and notification
  permissions, and the Keychain stops asking for access after every update (the `cdhash:` pinning issue from #54).
- **Versions:**
  - `stable`: `X.Y.Z` from the tag.
  - `main`: `main-<n>-<sha>`, where `<n>` is the commit count. It's also every build's `CFBundleVersion`, so builds sort in order.
- **Feed**: `channel-<name>.json` is `{body: base64(JSON), sig: Ed25519 over those bytes, key}`. The app checks the bytes, then
  parses them, so no JSON re-encoding has to match.
  - The body has the version, build, commit, `schema`/`compat`/`protocol`, `min_macos`, `signing`, `notarized`, the notes, and
    each file's URL, sha256 and size. So one signature covers the zip and the tarball too.
  - Each build is a GitHub Release. The rolling prereleases `feed-stable` and `feed-main` hold each channel's current feed.
- **Secrets**: the Developer ID cert, the notary key and the Ed25519 private key are CI secrets, and only push and tag events in
  this repo can reach them. Pull requests (forks included) never run the release workflow.

## Checking and asking

- **The app checks the feed** at launch and every 6 h. The request is an anonymous GET to GitHub with no identifiers in the URL or
  headers. Settings › Updates can turn it off (and has the channel and a "Check now" button). A missing, unreachable or
  unverifiable feed is "no update": no prompt, and the next check tries again.
- **A newer build** is downloaded in the background and checked (sha256, Ed25519, then `SecStaticCodeCheckValidity` against
  Greenlight's Team ID requirement). Then a quiet prompt:
  **"Greenlight 0.5.0 is ready. Restarting is safe: your agents keep running, and your windows, terminals, chats and drafts come
  back where you left them."** with **Restart now**, **When idle**, **Later** and the release notes.
  - **The promise is tested, not assumed**: every thing the prompt names has a check in the update test (see Work), and the prompt
    doesn't ship before that passes. Settings › Updates and the release notes say the same.
  - **Port forwards** end with the app. When any is open, the prompt adds "Open port forwards will close."
  - **When idle**: wait until nothing below holds the restart back, then restart without asking again. The user already said yes.
  - **Skip this version**: the next build asks again.
- **What holds a restart back**: an open voice session, an action still running (a merge just clicked, an answer being sent), an
  open bug report, a backend migration the new version can't undo (see State), or keystrokes in the last 10 s. Chief turns and running automations don't hold it back, because they survive it.
- **Changing channel**: `main` → `stable` moves only forward. It waits for a stable release newer than the installed main build,
  unless the user picks "Install stable now". That is a downgrade, and it is allowed only when the state schema matches.

## The restart

1. **Save the session**:
   - the existing `terminals*.json` (written now, not on the page's next save);
   - a new `resume.json`: which floor, each window's frame and screen, the open hex card, the chat drafts and scroll positions,
     and the running Chief turn ids per window (`chat`, `chat-<n>`).
2. **Update the backend first** (Backend swap below), on the host where it runs. If that fails, stop: nothing was swapped.
3. **Leave the app's helpers running.** The app writes `restart.planned` so the next launch doesn't log `prev_crash`, then
   **detaches**: `chat.py` turns keep running (Chief turns). Tmux sessions are already separate from the app. The helpers that are
   safe to restart (`dash.py stream`, outbox, trees, port tunnels, Kokoro) are terminated as they are today.
4. **A helper** (`Contents/Resources/update.sh`, copied to a temp dir first) waits for the app's pid to exit. It moves the old
   bundle to `~/Library/Application Support/Greenlight/previous/` and moves the new one into place (a rename on the same volume,
   as `build.sh` does now). Then it runs `open` on the app.
5. **The new app reads `resume.json`**: it restores the windows, reattaches the terminals with their history, starts the helpers
   before the first frame (so the dashboard doesn't flash empty), and picks up the running Chief turns.

## Chief turns survive the restart (new)

Today the app runs `ssh host chat.py send` and reads its stdout. If the app quits, ssh hangs up, and `chat.py`'s SIGHUP handler
kills the turn. Instead:

- **`chat.py send` starts the turn as a separate process.** A runner (`start_new_session`, stdin from `/dev/null` once the message
  is passed, SIGHUP ignored) writes each event as a line to `chat/turns/<id>.jsonl`, then a final `{"kind":"end"}`. The old pid file
  and birth check stay as they are.
- **The app follows the turn**: `chat.py follow <id> --from <offset>` streams lines from that file and exits at `end`. Today's
  `send` becomes "start, then follow", so the app's event handling doesn't change.
- **After a restart**, the app runs `follow` for each turn id in `resume.json`, from the offset it had already shown. A turn that
  ended during the restart shows its reply as soon as the app is back.
- **Old turn files** are deleted after 24 h. They hold message text, so they live under `chat/` (private, like the transcript) and
  never go into a bundle.
- `stop` and `new` still work, through the pid file.

## Terminal history (new)

- **Before reattaching** a pane, the app runs `tmux capture-pane -p -e -J -S - -E -1 -t =<session>` (the history above the
  screen, with colors), writes it into ghostty-web's scrollback, and then attaches. Tmux redraws the screen itself, so nothing
  shows twice.
- **This helps any reattach**, not only after an update: a relaunch or a reloaded page also brings the scrollback back. It replaces
  the "current screen only" ponytail at `App.swift:1793`.
- **Tmux's `history-limit` of 50000 lines** caps how much comes back. Fetching it is one ssh round trip per pane, done in parallel.

## Backend swap (local and remote)

Built in step 1: `scripts/update.py` (`version`, `status`, `install`, `swap`, `rollback`, `adopt`; JSON on stdout).

- **Layout:**

  ```
  ~/.greenlight/code/versions/<version>/   (one folder per version, each with memory -> ../../memory)
  ~/.greenlight/code/current               (relative symlink to versions/<version>)
  ~/.greenlight/code/memory/               (the notes every version shares; never copied from a release)
  ~/.claude/skills/greenlight              (symlink to current, for a downloaded install)
  ```

- **Installing** (`update.py install SRC`): unpacks a folder or a `.tar.gz` into a staging folder, checks it, and renames it
  into `versions/`. It refuses archives with `..`, absolute paths, hard links, devices or symlinks that point outside, and
  anything over 200 MB. It drops `.git`, `memory`, `app` and caches, and it doesn't switch anything.
- **Switching** (`update.py swap V`): takes the `orchestrate.py` tick lock and `ws_state.lock()` (waiting up to `--wait`
  seconds, then `busy`), and moves `current` with a single `rename(2)`.
  - Processes that were already running keep their own folder, because every script resolves its own path with `realpath`.
    `chat.py`, `auto.py`'s import path and `greenlight.py`/`orchestrate.py`'s `audit.py` path used to follow the symlink instead.
  - `auto.py install` writes `current/scripts/auto.py` into the systemd/launchd unit for a versioned install (`stable_script`),
    not the resolved version folder. Each swap reinstalls a unit that still runs a version folder or a copy.
  - A swap is refused for a git checkout (`managed_git`), a copy (`managed_copy`: run `adopt`), a version that isn't installed,
    and state whose schema the version can't read.
- **Smoke test**: the new version's scripts must compile and its `diag.py doctor --quick` must answer with JSON within 30 s,
  or `current` goes back. The doctor's own verdicts (auth, disk) describe the machine, not the version, so they don't fail it.
- **Keeping versions**: the current and previous version stay. Older ones are deleted 24 h after they were replaced, because a
  long automation may still be running from one.
- **Adopting a copy** (`update.py adopt`): a `sync.sh` copy at the skill path becomes `versions/<its VERSION>`. Its `memory/`
  notes move to `code/memory` (a note already there wins), and the skill path becomes a link to `current`.

## State and schema

- **`~/.greenlight/schema.json`** holds `{"schema": N}`. Each release declares the `schema` it writes and a `compat` range of
  schemas it can read (`SCHEMA` and `COMPAT` in `scripts/diag.py`).
- **`diag.install()` checks it** (`check_state`) at the start of every script that uses the state. State outside `compat`: the script
  stops before it reads or writes anything. Older state it can read: it stamps its own schema.
- **Raising `SCHEMA` is one-way for that home.** Once a script with the higher number has run on `~/.greenlight`, versions that can't read
  it stop. Try such a branch with its own `GREENLIGHT_HOME`.
- **Additive changes are the default**: new keys, old keys left in place. Most releases don't change `schema`.
- **A real migration**: back up the files it touches to `~/.greenlight/backup/<from>-<to>/`, run it forward only, and record it.
  The prompt says "this update upgrades your saved data". Rolling back restores the backup.

## Rollback

- **Crash check**: if the new app crashes within 60 s of starting, `restart.planned` is still there and `prev_crash` fires. If that
  happens twice, the next launch (launchd's `KeepAlive` on the helper, or the user opening the app) swaps `previous/` back in,
  switches the backend back, and marks the version as skipped. A notice then says what happened.
- **Settings › Updates › Go back to <previous>** runs the same swap on purpose.

## Diagnostics (enum tokens only, per AGENTS.md)

Events `update_check`, `update_download`, `update_apply` and `rollback`, with `channel` (`stable`/`main`), `outcome`
(`ok`, `bad_sig`, `bad_team`, `net`, `smoke_failed`, `crash_loop`, `declined`) and `secs`. The version numbers are already in
`v`. Never URLs, paths or host names. The new keys go in `diag.KEYS`.

## Work, in order

1. **Backend** (done in #139): `realpath` everywhere, the `auto.py` unit through `current`, the versioned install layout,
   `update.py` with a locked `swap`, `doctor --quick`, and `diag.py version`.
2. **Chief turns survive** (built: `chat.py follow`): the separate turn runner, `chat.py follow`, and the app following turns and picking them up again.
3. **Terminal history**: capture-pane on reattach.
4. **Restart path**: `resume.json`, `restart.planned`, `update.sh`, crash-check rollback. Built and tested on the Mac mini.
5. **CI release pipeline** (built; needs the owner's secrets, see `docs/RELEASING.md`): Developer ID signing, notarization,
   the Ed25519-signed feed, `stable` and `main` channels.
6. **Updater UI**: Settings › Updates, the prompt, "when idle". The version check between app and backend is built (Compatibility).

Steps 1–3 help even without an updater (a clean relaunch, a page reload), so they can merge first.

## Needs the owner

- **The Developer ID certificate and a notary key**, from the owner's Apple Developer account (`docs/RELEASING.md`). Until they're
  set, step 5 can ship only ad-hoc builds, and macOS warns on first open and re-asks for permissions after every update.
