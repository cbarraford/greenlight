# Over-the-air updates: design

Status: backend updater and release pipeline built (`scripts/update.py`, `scripts/release.py`, `app/release.sh`, `.github/workflows/release.yml`); version checks between the app and the backend built (`PROTOCOLS`, `app/Sources/Setup.swift`); the app's updater built (`app/Sources/Updater.swift`, `app/update.sh`) and proven from one real build to the next (`.github/workflows/update-proof.yml`), with test builds signed ad hoc: Developer ID and notarization still need a run with the owner's certificate.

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
- **A checkout with `.git` is "managed by git"**: the app never overwrites it. When the two are too far apart to work
  together, the app says to update the checkout; nothing says so when it's merely behind. To keep one current by itself, set
  `"self_update": {"source": "<the checkout>"}` in `~/.greenlight/config.json` and install the timer (`python3 scripts/auto.py install`):
  the minute tick checks at most every 10 minutes and fast-forwards it to `origin/main`. `diag.py doctor` fails its `self_update`
  check when it can't (your own edits or commits, another branch, a last try that failed), and `auto_timer` when the timer isn't
  running.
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

Built in step 4 of the work below; `docs/RELEASING.md` has the setup and how to cut a release.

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

Built in `app/Sources/Updater.swift`. Only a downloaded app updates itself: one built from a checkout carries no backend and says to pull and
build again, and one macOS runs from a temporary place asks to be moved to Applications first.

- **The app checks the feed** at launch and every 6 h, with an anonymous GET to GitHub: no version and no identifiers in the URL or
  headers. Settings › Updates can turn it off, and has the channel and Check now. Greenlight › Check for Updates… opens it.
- **What it believes**: the feed's Ed25519 signature, checked over the bytes before they're parsed, with the public key inside the app
  (`app/feed-key.pub`). Then the zip's size and sha256. Then the unpacked app: its signature is whole, it's the build the feed
  names, and it satisfies the running app's own designated requirement, so a Developer ID build takes only the same team's. The feed's
  `signing` field changes none of this. An ad hoc build has no team, so there the feed's signature alone vouches for the maker.
- **Where it looks** can't be changed while it runs. The feed's address is in the app's `Info.plist` (`GreenlightFeed`, for tests, or the
  built-in one), which the app's signature covers.
- **It never goes back**: only a higher build number counts. After `main` → `stable` the app waits for a stable release newer than the
  installed main build.
- **Hosts first**: before it asks, it looks at the scripts on every host the app uses. If one couldn't work with the new app and can't be
  updated from here (a checkout, a copy), or doesn't answer, it doesn't ask; Settings says why.
- **Then it asks**, in a small window that comes up behind what you're doing and never takes the keyboard:
  **"Greenlight 0.5.0 is ready. Restarting is safe: your agents keep running, and your windows, terminals, chats and drafts come back where
  you left them."** Open port forwards close, so it says so when there are any. **Later** (or closing it) asks again after a day, or
  for the next build.
- **What holds a restart back**: a voice session, a command that's still running (a merge, a scan), a bug report you haven't filed, and keys
  pressed in the last 10 s. **When idle** also waits until nobody has touched the Mac for 5 minutes. The window says what it's
  waiting for, with Don't restart. Chief turns, agents and automations don't hold it back, because they survive it.

## The restart

1. **The download is checked again**, since it has been on the disk since the first check.
2. **The scripts on each host** are installed and switched (Backend swap below). If one fails or is busy, the others go back and the
   app stays as it was.
3. **`Contents/Resources/update.sh` takes over**, and the app quits the normal way, which saves windows, floors, terminals and drafts as any
   quit does. The script waits up to a minute for it to exit; if it doesn't, nothing changes. It copies the new app next to the
   old one, swaps the two by renaming, and opens the new one.
   launchd runs it, and it leaves the old app alone for 3 s first. When an app quits, macOS 27 looks it up to decide if the
   processes it left may go on; it can't find one that's just been renamed, and then ends them all: this script, and a Chief turn.
4. **The new app says it's up** after 10 s, or when you quit it before that. Only then is the old app deleted.

Agents and terminals run in tmux, outside the app. `tests/test_uitest_relaunch.py` checks that windows, floors, tabs, splits and
unsent drafts come back after a quit and after a crash.

## Chief turns survive the restart

`chat.py send` runs the turn in a process of its own, which goes on when the app or ssh does not, and the next launch picks its reply up.
On this Mac that holds while macOS lets Greenlight run in the background, its default. With that off in System Settings › General ›
Login Items & Extensions, macOS probably ends a local turn when the app quits (not tried).

## Terminal history

A reattached pane shows tmux's screen, and the wheel and ⌘F reach the rest of its history in tmux (`history-limit`, 50000 lines). Nothing
is copied into the page, so nothing shows twice. `tests/test_uitest_relaunch.py` scrolls back to a line from before a crash.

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
  - One update runs at a time: `swap`, `rollback` and `adopt` hold `code/.update.lock` from choosing the version to recording
    it, so `busy` can also mean another update is running. Ticks don't take this lock, and run during the smoke test.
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

- **Two crashes at launch** (the new app exits before it says it's up, twice) make `update.sh` put the old app back and open it. The old app
  puts the hosts' scripts back, says what happened, and skips that build.
- **By hand**: download an older release and replace the app. The setup window then says if the scripts are too new for it.

## Diagnostics (enum tokens only, per AGENTS.md)

- Events `update_check`, `update_download`, `update_ask`, `update_apply` and `rollback`, with `channel` (`stable`/`main`), `outcome` and, for a
  download, `secs`. Never URLs, paths or host names.
- Outcomes: `ok`, `newer`, `unfit` (a host can't go along), `net`, `no_feed`, `bad_sig`, `bad_feed`, `bad_file`, `bad_team`, `disk`, `now`, `idle`,
  `declined`, `busy`, `backend`, `spawn`, `no_quit`, `not_swapped`, `crash_loop`.
- `update.sh` writes what it did to `~/Library/Application Support/Greenlight/update/update.log`, which stays on the Mac.

## Work, in order

1. **Backend** (done in #139): `realpath` everywhere, the `auto.py` unit through `current`, the versioned install layout,
   `update.py` with a locked `swap`, `doctor --quick`, and `diag.py version`.
2. **Chief turns survive** (done).
3. **Terminal history** (done: tmux keeps it).
4. **CI release pipeline** (built; needs the owner's secrets, see `docs/RELEASING.md`).
5. **The updater** (built).
6. **The proof** (built: `.github/update_proof.py`, on pull requests that touch the updater and every night). It drives the app from outside,
   with a feed and a key of its own: a bad signature, a wrong hash, a build that crashes, then a real update, with an agent, a Chief
   turn, a terminal, a draft and moved windows. Once with the backend on the same Mac, once on another host over ssh. The nightly Mac
   runs macOS 15. What macOS 27 does to an app's leftover processes was tried by hand on the test Mac. `RELEASE_MAIN` stays off while it fails.

## Needs the owner

- **The Developer ID certificate and a notary key**, from the owner's Apple Developer account (`docs/RELEASING.md`). Until they're
  set, the pipeline can ship only ad-hoc builds, and macOS warns on first open and re-asks for permissions after every update.
