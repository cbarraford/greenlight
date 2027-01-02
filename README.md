# Greenlight

**An agent manager for coding-agent workspaces.** Run Claude Code, Codex, Antigravity, Gemini CLI, opencode or pi agents
in parallel worktrees, and let Greenlight keep every one of them moving until its change merges.

Each workspace gets a **goal** ("Merge !42", "Review #17", or anything free-form). Greenlight walks it through its
repo's MR/PR lifecycle: it works out the next step and who owns it, does the mechanical steps itself (mark ready, set a
milestone, assign a review bot, merge), dispatches an agent to anything idle, cleans up finished workspaces, and only
asks you what only you can answer.

> **Status: alpha.** Greenlight is built and used daily by one person, against GitLab and GitHub. Expect rough edges
> and fast change. Issues and PRs are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## What you get

- **A Claude Code skill** (`SKILL.md` + stdlib Python): run `/greenlight` and it scans every workspace, reports what
  each needs and does the safe steps.
- **A scheduler** (`auto.py`): the same work on a timer, with or without an LLM session, so nothing sits idle overnight.
- **A macOS menubar app** with four floors:
  - **the Pipe**: just the terminal, dark;
  - **the Basement** (⌘B): the terminal with a sidebar of hosts and workspaces;
  - **Runway**: work you've handed to Chief: the one question that needs you, how far each change has come, and what merged
    with what proof;
  - **Greenlight Center** (⌘⇧G): the dashboard of every workspace and its lifecycle stage, plus a chat (text or voice)
    with **Chief**, Greenlight's own agent, which can answer questions about the board and act on it.
- **The Decision Queue** (⌘⇧U, or the bell): every gate waiting on you in one keyboard list: Chief's denied calls and
  Greenlight's questions, waiting agents, Steward drift pauses, then MRs to merge or sign off. `j`/`k` step, `1`–`9` pick,
  `R` replies, `S` skips, `Z` snoozes, `B` opens the Basement; a merge or a risky approval needs a second press.
- **A glance in the menu bar**: click the icon for what needs you, the top question (answer it in one tap), plan usage
  and quick actions (Center, Basement, Voice, Quiet). Settings › General › Menu bar click swaps it to right-click; ⌃⌥M still toggles the window.
- **Replyable notifications**: when other work is stuck behind a question, or all full-send work has stopped, answer from the banner (Quiet in the glance turns them off). Everything else shows in the app, with no notification.
- **Independent workspaces**: Worktrunk manages worktrees, Greenlight runs agents in its own tmux server, and Orca, cmux, herdr and T3 Code remain import sources.

## How it works

```
 your MRs/PRs ──adopt.py──▶ workspaces (git worktrees + an agent each)
                                   │
              scan (greenlight.py) │  lifecycle step, owner, next move
                                   ▼
        mechanical step? ──▶ Greenlight does it (ready, milestone, review bot, merge)
        agent's turn?    ──▶ dispatch the next agent with the workspace's state card
        your turn?       ──▶ one question, in the app, a notification or the chat
        merged / closed? ──▶ cleanup.py removes the workspace once nothing can be lost
```

A repo's lifecycle is a short Markdown file (`lifecycles/default.md`), so a team's own process (review bots, release
milestones, required approvals) is a config change, not a code change.

For a modeled workday, follow a [frontend developer switching between two previews](docs/developer-workdays.md#3-frontend-developer--vite-or-nextjs-with-parallel-ui-branches).
The [workflow audit](docs/workflow-audit.md) shows what worked across nine developer roles and where the walkthroughs found gaps.
Compare [Claude Code, Antigravity and Codex](docs/harness-parity.md) before switching agents mid-task.

## Download

For a Mac with Apple silicon and macOS 15 or later:

1. Download `Greenlight-<version>.zip` from the [latest release](https://github.com/cbarraford/greenlight/releases/latest) and unzip it.
2. Move Greenlight to your Applications folder and open it.
3. The setup window lists the tools that are missing, with the commands that install them, then installs Greenlight's
   scripts on this Mac. To run it on another machine instead, pick it in **Settings › Hosts** (any `Host` in
   `~/.ssh/config`) and relaunch: the setup window then opens for it. `ssh <host>` must connect without asking for a password or a yes.

You need an account with a coding agent (such as Claude Code) and with GitHub or GitLab.

Greenlight checks for updates and asks before it restarts. Your agents keep running through an update, and your windows,
terminals, chats and drafts come back where you left them. To get every change as it merges, pick the **Main** channel in
**Settings › Updates**; it's newer and less tested than **Stable**.

To run it from a checkout, or without the app, use the [Quick start](#quick-start) below.

## Requirements

- Python 3.12+ (stdlib only). macOS's own `python3` is 3.9 and Ubuntu 22.04's is 3.10: install a newer one first (`python3 --version` checks).
- `glab` 1.37 or newer (GitLab) and/or `gh` 2.48 or newer (GitHub; Ubuntu 24.04's own package is older), authenticated: `glab auth login`, `gh auth login`. A `GH_TOKEN`, `GITHUB_TOKEN` or `GITLAB_TOKEN` exported in `~/.zshrc` or `~/.bashrc` isn't enough: the app doesn't read those files.
- At least one coding agent CLI, signed in (run it once and answer its first questions; `diag.py doctor` checks the sign-in of the ones that can say): `claude`, `codex`, `agy` (Antigravity), `opencode`, `pi` or `gemini` (Gemini CLI).
- Install [Worktrunk](https://worktrunk.dev/) (`wt`) 0.35 or newer, `git`, and `tmux`; `diag.py doctor` checks all three. Orca and other ADEs are not required to run Greenlight. Greenlight creates and removes workspaces through Worktrunk with Worktrunk hooks disabled, since Greenlight runs its own repo setup and teardown. It lists the resulting Git worktrees, stores registered repos in `~/.greenlight/repos.json` (`greenlight.py repos add <path>`, `greenlight.py repos rm <path|name>`, or Settings → Repositories), runs agents in `tmux -L greenlight` (`tmux -L greenlight attach`; on a Mac that server starts from the LaunchAgent `dev.greenlight.tmux` (`scripts/tmux_server.py`), so a Force Quit of a Greenlight app, which ends everything in its process coalition, doesn't take the agents with it; `diag.py doctor` flags a server still in an app's coalition), and stores goals in `~/.greenlight/goals.json`. `GREENLIGHT_ADE`, if set, must be `native` (setting `GREENLIGHT_ADE=orca` or another legacy name raises an error), while existing `config.json` `"ade"` settings auto-migrate to `native` on the next run; the first native listing imports their repos and goals when those sources are available. `wt remove` keeps branches when Greenlight cleans up a workspace.
- Coming from another ADE: `greenlight.py import` to preview, `greenlight.py import apply` to do it (or Settings → Import, offered on first launch) copies Orca's, T3 Code's, cmux's or herdr's repos and workspace goals in, read-only on their side; `--path DIR` adds the git repos under a folder (Rex, plain terminals). The first native listing runs it once by itself (not when `repos.json` already exists; a source that wasn't up is tried again later). While another app runs an agent in a worktree, Greenlight sees it (`scripts/external.py`) and keeps off that worktree: no dispatch, merge or delete under that agent.
- Building the menubar app yourself: macOS with Xcode 27 or the Command Line Tools 27 (`xcode-select --install`); older ones don't compile it. The backend runs on macOS and Linux (Windows requires WSL2).

## Quick start

On a new Mac, install the tools first (Linux: the same ones from your package manager or their own sites):

```bash
xcode-select --install                               # git and swiftc
brew install python tmux worktrunk gh glab           # gh for GitHub, glab for GitLab; then sign in: gh auth login, glab auth login
```

Then, with a coding agent installed and signed in:

```bash
git clone https://github.com/cbarraford/greenlight ~/.claude/skills/greenlight   # Claude Code's personal-skill path
cd ~/.claude/skills/greenlight
python3 scripts/diag.py doctor         # checks glab/gh and agent sign-in and the rest of the setup; each failure says how to fix it
python3 scripts/greenlight.py repos add /path/to/your/repo   # register your first repo
python3 scripts/decide.py config --provider haiku            # enable model-backed semantic audit (or set audit.require_model=false)
python3 scripts/greenlight.py report   # first scan: writes ~/.greenlight/report.html
python3 scripts/auto.py install        # the scheduler (systemd user timer, or launchd on macOS; remove with `auto.py uninstall`)
app/build.sh                           # optional: ~/Applications/Greenlight.app, a few minutes to compile (set GREENLIGHT_SIGN=adhoc to skip keychain setup)
```

**Update** a checkout with `git pull`, on each host Greenlight runs on (and `app/build.sh` again for the app). **Uninstall**: quit the app and delete it, then
`auto.py uninstall`. It never ends an agent that's still running: `tmux -L greenlight kill-server` does. Your repos and workspaces stay; settings and history are in `~/.greenlight`.
**Linux without systemd** (some WSL2 setups, containers): `auto.py install` can't set the timer, so have cron run `auto.py tick` every minute.
**Before you delete a checkout**, take out what you added from it: `python3 scripts/hook_setup.py remove` (the Codex and Antigravity hooks) and
`python3 scripts/phone_api.py uninstall` (the phone service).

For Claude Code, Antigravity or Codex, [set up the harness on each agent host](#set-up-a-workspace-agent).
You can also run `/greenlight` in Claude Code, or add a scheduled run with `auto.py add` (see `SKILL.md`). For a scheduled run
with no LLM session, `auto.py add greenlight --schedule "*/30 * * * *" --orchestrator` runs `orchestrate.py tick`.

Between scheduled ticks, micro-ticks act on one workspace within seconds (`orchestrate.py tick --workspace <path>`).
Hand-edited `--orchestrator` entries need a valid name, cron schedule and timeout (if set) for polls and answers to trigger work.
With a valid enabled entry, the timer runs `microtick.py poll` every minute. It queues a micro-tick when
a scanned workspace's agent stops working (any harness, any ADE; once it has stayed stopped for `settle` seconds,
default 120, so a pause isn't taken for the end) or a pipeline it was waiting on finishes, then drains the queue.
Answering one of greenlight's questions queues one too, and so does a step or dispatch the orchestrator left because
its scan went stale, or a CI retry it started. A scheduled tick that finds a micro-tick running waits for it (up to
`lock_wait` seconds, default 600, and at most a third of the automation's timeout) instead of skipping. Set `"microticks": {"poll": false}` in `config.json` to turn
the poll off. Set `"microticks": {"local": true}` to also
queue one the moment a local agent pane goes from working to done or waiting, or exits, and run `auto.py watch` to
drain within seconds; without it, the minute timer drains the queue. Bursts within the debounce window run once, and each workspace has a cooldown.

Greenlight can run on another machine (a dev box that's always on): put the checkout there, and pick it in the app's **Settings › Hosts** (any `Host` in `~/.ssh/config`; **Test** checks it, then relaunch; `ssh <host>` in a terminal must connect without asking for a password or a yes), or set `GREENLIGHT_HOST`. Update that checkout with `git pull` there, or `make deploy` here. `scripts/sync.sh` is for trying a branch on a host without a checkout: it copies this one there.
When a remote host is selected, Greenlight Center combines its workspaces with those on the local Mac, regardless of which host runs Chief or each repo. The Basement also lists workspaces from both machines; its other SSH hosts are shell destinations.
Chief's board lists the workspaces on other hosts that run greenlight too: `config.json` `peers` names them (ssh host aliases, e.g. `["buildbox"]`; when Chief runs on the Mac, the app adds the selected host). `scripts/peers.py` lists their boards over ssh (cached 2 minutes; one that doesn't answer shows as unreachable) and runs an allowlisted greenlight command on one (`peers.py run <host> -- greenlight.py ade worktree rm --worktree id:<id>`), and a "no workspace" error for one names the host it lives on.

### Skills and repository checks

From the Quick start checkout, link the main skill into the personal skill folders for
[Codex](https://developers.openai.com/codex/skills/) and
[Antigravity](https://antigravity.google/docs/skills/). Claude Code already sees this checkout.
Link the directory named `greenlight` because Codex skips symlinked `SKILL.md` files. The pane installer refreshes its own copies.

```bash
mkdir -p ~/.agents/skills ~/.gemini/config/skills
ln -s "$PWD" ~/.agents/skills/
ln -s "$PWD" ~/.gemini/config/skills/
python3 scripts/greenlight.py pane skill --install all
make setup-hooks
```

Restart each CLI in the checkout. Look for `greenlight`, `harness` and `greenlight-pane` in
the skill picker (type `$` in Codex or `/` in Claude Code and Antigravity). The maintenance
skill `harness` is project-local. Its entry under `.agents/skills` links to the Claude source.
For just one pane installation use `--install claude`, `--install codex` or `--install agy`.
Rerun it after pane skill updates.

Review the project hooks before enabling them. In [Codex](https://developers.openai.com/codex/hooks/),
project trust and command review in `/hooks` remain yours. Check again after changes.
No setup command grants trust. Inspect `/hooks` in each CLI for these registrations.

| Project settings | Before commands | After edits |
| --- | --- | --- |
| Claude Code `.claude/settings.json` | Bash | Edit and Write |
| [Antigravity](https://antigravity.google/docs/hooks/) `.agents/hooks.json` | run_command | write_file and edit_file, plus Stop for tracked changes |
| Codex `.codex/hooks.json` | Bash | apply_patch |

The pre-check rejects Git hook bypass flags. Edits run applicable Ruff, ShellCheck and safety
checks. Antigravity CLI versions supporting `overwriteResult` show failed checks in
place of the successful edit result. Stop can also request fixes for tracked changes.
For disabled or missing events and edits made through the shell, `make setup-hooks` enables
the shared Git fallback per clone. Pre-commit checks staged files and safety, and pre-push
runs lint and typechecking. Git hooks can't prevent their own bypass. Dashboard refresh
hooks are installed separately.

### Faster agent updates with lifecycle hooks

Greenlight's Basement agents can wake the dashboard stream when they ask for permission or a question, finish or interrupt a turn, or edit a file. An edit or a successful iOS/macOS screenshot capture also signals the open App preview drawer to reread screenshots for that workspace. The hook sends only a fixed event token and Greenlight's workspace and launch IDs to a socket on the **host running the agent**. The stream then reads the live pane and workspace data before changing the board; hook text and tool arguments never enter the relay. Its five-second stream refresh and terminal detection still recover a missed event. Repeated wakeups are coalesced, and confirmed waiting or completion can use the existing workspace micro-tick queue when `"microticks": {"local": true}` is enabled.

For a fresh install, use the Quick start above on the Mac or Linux host that will run the harness. For an existing install, update that checkout before enabling hooks. Add `"hook_relay": {"enabled": true}` to that host's `~/.greenlight/config.json` (merge it with any existing keys). The relay is off until this opt-in is set. Greenlight automatically supplies session-only Claude Code hooks to **its own interactive Basement launches**; it does not edit your Claude settings. Codex and Antigravity read hook files instead, so enable their adapters on each host where Greenlight launches them:

```bash
cd ~/.claude/skills/greenlight
python3 scripts/hook_setup.py install
python3 scripts/hook_setup.py status
```

The installer merges Greenlight entries into `$CODEX_HOME/hooks.json` (or `~/.codex/hooks.json`) and `~/.gemini/config/hooks.json`, preserving other entries. It must be run from the stable installed checkout, since the hook commands point to that checkout's `agent_hook.py`. After updating Greenlight, rerun `python3 scripts/hook_setup.py install` on each harness host to refresh installed hook settings. Codex requires a one-time review in the CLI: open `/hooks` and trust the new Greenlight commands. Antigravity CLI loads its global file from `~/.gemini/config/hooks.json`; inspect active hooks with `/hooks`. Neither adapter changes Codex's existing hook review or Antigravity's other hooks. Greenlight-launched sessions set `GREENLIGHT_SESSION` and `GREENLIGHT_WORKSPACE`; the relay ignores hooks from other sessions. Antigravity's hook API has no separate permission or interrupt event, so its question tool, invocation and Stop hooks supply the signals it exposes.

For an SSH-hosted Basement, install or update the checkout **on that SSH host** (`git pull`), set `hook_relay.enabled` there, run `hook_setup.py install` there, and complete Codex's trust step in a Codex CLI on that host. The Mac app receives the update over the host's existing dashboard stream; no hook or listener is needed on the Mac for a session running remotely. For agents running on the local Mac, enable the relay and run setup on the Mac instead. Repeat on both hosts if both run agents.

To verify, open Greenlight Center, launch a Basement agent, and make it reach a real permission prompt or question. The workspace should enter **Needs you** before the next regular five-second refresh. On the harness host, run `python3 scripts/diag.py tail --kind relay -n 30`; sanitized `send`, `confirmed`, and `visible` events show the wakeup and whether the live pane confirmed it, with only a hashed workspace ID. For a transport-only smoke test while a dashboard stream is open, set `GREENLIGHT_SESSION=mc-1234abcd` and `GREENLIGHT_WORKSPACE` to a real worktree and run `python3 scripts/agent_hook.py --relay question </dev/null`; this checks delivery, not prompt detection. If an event is missing, check `hook_relay.enabled`, `hook_setup.py status`, Codex `/hooks` trust, and `python3 scripts/diag.py doctor` on the harness host. To disable the relay for all harnesses, set `"hook_relay": {"enabled": false}` on that host. To uninstall the global Codex and Antigravity adapters, run `python3 scripts/hook_setup.py remove`; it removes only Greenlight's entries.

> **Safety.** Agents run with safe permissions by default. Setting `bypass` for a harness (below) lets an agent run any
> command unattended: only do that on a machine you're comfortable letting an agent drive.

**Verbose activity** (Settings › Chat & voice, off by default) adds a live log above the chat's message box: Chief's every command with its output and thinking, each workspace agent's state, and every move Greenlight makes.

**Thinking motion** (Settings › Chat & voice › Voice mode, on by default): while Chief works in voice mode, a field of needles drifts on the stage and falls into step as the answer arrives, landing as the lines of what it shows. Turn it off for a still stage; Reduce Motion keeps it still either way. **Thinking visual**, just under it, picks what plays while Chief works: Phyllotaxis (the default), Murmuration, Prime sieve, Contour lines or Flow field, each tile a live preview.

## Configuration

State and config live in `$GREENLIGHT_HOME` (default `~/.greenlight`). Start from [examples/config.example.json](examples/config.example.json); `config.json` overrides these defaults (each key replaces its default whole). A setting of the wrong type counts as not set: `scan` names it and `diag.py doctor` reports it. A goals, repos, Full send or card file that can't be read is kept beside its replacement as `<file>.unreadable-<time>`; the other ledgers refuse to write until you fix or move theirs.

| key | default | what |
|---|---|---|
| `me` | asked from `glab`/`gh` once | your forge username |
| `review_bot` | `null` | a bot the `review_bot` lifecycle step assigns; `null` skips the step |
| `agents` | `["claude", "codex", "agy"]` | dispatch order for Claude Code, Codex and Antigravity; left unset, it starts with one that is installed |
| `bins` | `{}` | paths for CLIs the backend can't find on its PATH, e.g. `{"wt": "~/tools/wt"}`; it already looks in `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, `~/.cargo/bin`, `/opt/local/bin`, Nix profiles, `~/bin`, and where npm, pnpm, mise or asdf puts an agent (nvm, fnm, Volta, Bun and `~/.npm-global` too), then `~/.claude/bin` and Claude Code's older `~/.claude/local` |
| `harnesses` | `{}` | per agent: `{"bypass": true}` for full access, `{"bin": "/path"}`, or `subscriptions` for separate Claude/Codex logins |
| `llm_harness` | `"claude"` | runs the dashboard's own LLM calls (page design, suggestions) |
| `forges` | `{}` | your own GitLab or GitHub servers, e.g. `{"git.example.com": "gitlab"}`; without it Greenlight knows only github.com and gitlab.com. Sign in with `glab auth login --hostname git.example.com` (or `gh`) |
| `merge_method` | `"merge"` | `merge`, `squash` or `rebase`; where a GitHub repository doesn't allow it, the method you last used there or that repository's default |
| `auto_ready` | `false` | automatically mark draft MRs/PRs ready once CI & conflicts are green (`false` asks you first; per-repo `Options: auto_ready` or `automerge` opts in) |
| `auto_merge` | `false` | automatically merge approved MRs/PRs after semantic audit (`false` asks you first; per-repo `Options: auto_merge` or `automerge` opts in) |
| `system_one` | `{"provider": "local"}` | fast decision/audit model (`decide.py config --provider haiku` or `jev`; required when `audit.require_model` is `true`) |
| `audit` | `{"require_model": true, "threshold": 0.8, ...}` | semantic audit gates (`require_model: false` allows pushes/PRs without a configured `system_one` model; deterministic secret/PII scan still runs) |
| `require_human_approval` | `true` | without `automerge`, a human signs off every merge: a reviewer where the forge requires approvals, else you ("merge it?"); `false`: a mergeable MR with no other human's approval merges anyway |
| `adopt` | `{"cap": 10, "roles": ["author", "reviewer"]}` | workspaces `adopt.py` creates per run, and for which of your MRs |
| `intake` | `null` | `intake.py`: tracker issues (GitHub, GitLab, Linear, Jira) tagged with a label or state, by an allowlisted author or labeler, become workspaces (`{"enabled": true, "cap": 2, "max_active": 2, "sources": [...]}`, see its docstring); `null` turns it off |
| `blocking` | `null` | GitLab only: a team roster for `blocking.py` (see its docstring); `null` turns it off |
| `suggest_rules` | `[]` | extra rules for the dashboard's suggested prompts |
| `name` | `"greenlight"` | what the dashboard's LLM prompts call it |

**Lifecycles.** A repo's steps come from `~/.greenlight/lifecycles/<repo>.md`, else the repo's own committed `.greenlight/lifecycle.md` (read from its main checkout only, never a worktree's branch, and only once you approve it: see **Trusted in-repo playbooks** below), else the bundled `lifecycles/<repo>.md`, else `lifecycles/default.md`. Your own copy, as Settings saves it, records the lifecycle it overrides (a `<!-- greenlight-base: … -->` line): each part you never changed (steps, options, rules, checklist, local checks, intro) keeps following that base when it changes, and each part you edited stays yours. A Settings save makes yours only the parts you changed on that page (the app sends back what it loaded), so a page opened before the base changed leaves the rest following; a part the page showed as yours, or one whose base is now another (a repo playbook awaiting re-approval, a bundled file gone), is saved as the page showed it. Your copy follows only the very lifecycle it was saved over: never another repo's playbook that shares its name (repos are told apart by their origin remote, however it's spelled; a path under a user's home on a self-hosted server, `host:repo`, is that user's), nor the bundled or default lifecycle standing in while a repo playbook awaits your re-approval (your copy follows that playbook again once you approve it); a copy saved over a bundled lifecycle keeps following it after you approve a repo playbook, and one saved over `default.md` keeps following it even after a bundled one for the repo ships (reset the copy to take the new one). Edit your copy in Settings: the file holds only the text it had when last saved, not what it follows since, so a hand edit starts from that. A part whose text equals its base's when you save follows that base from then on, whether you edited it back or the base came round to it. A copy written by hand without that line is yours whole. `examples/lifecycles/release-train.md` adds a review bot and release milestones. A lifecycle's `## Rules` section is standing requirements every agent on the repo follows, and its `## Checklist` section is diff-triggered reliability checks (`` - `app/*.html`: drive the changed dialogs with real clicks ``) that an agent runs when its diff matches; every brief carries both, and Settings › Repositories › Rules edits them. A long list can live in its own `.greenlight/checklist.md` and `.greenlight/checklist/*.md` (one file per PR, `.greenlight/checklist/<branch name with slashes as dashes>.md`, so open PRs don't conflict), as this repo's does: the section then tells agents to run `scripts/checklist.py`, which prints the items the diff triggers, read from the target branch. Those files are only read, never run, so a change to them needs no approval. Its `## Local Checks` section is the deterministic part: commands greenlight itself runs in the worktree when the diff matches (`` - `lint` — `make lint` Glob: `scripts/*.py` Timeout: `300` ``), before `audit.py gate push` asks a model anything and before a fresh `verified` verifier or an LLM re-review is dispatched; a failure goes straight back to the builder with the command's output tail. A pass is cached per worktree tree and merge-base, a failure for 15 minutes (the orchestrator's only: the push gate reruns a failed check); a check must not edit files, and the orchestrator gives one workspace's checks at most 6 minutes (10 for the whole tick), skips a check that doesn't fit, and skips a dirty worktree (`scripts/local_gates.py`). The built-in `verified` step (add it before `ready`) needs a fresh verifier's pass on the head commit: `greenlight.py verify <project> <iid> auto --sha <sha> --score ... --grade-file <bundle.json> --summary ...` records it (a pass needs every required score and every required hard gate run and green, and no defect not marked minor; `fail` or `uncertain` may be recorded ungraded) in `verify.json` (with an evidence page under `verify/`), a new commit invalidates it (a rebase that left the change's own lines as they were keeps it once CI is green), and a `fail` goes back to the builder for up to 3 rounds before it comes to you.

**Goal tags.** Words in a goal that change what Greenlight does: `(hold)` / `don't merge` (never auto-merge), `(stay draft)`, `(parked)` (ignored and hidden, until it needs you for something new: then Greenlight takes the mark off and works on it again), `(revisit YYYY-MM-DD)` (ignored until then), `(automation)` (driven by an automation, Greenlight leaves it alone).

**Trusted in-repo playbooks.** A repo can commit `.greenlight/lifecycle.md`, `.greenlight/prompts/<step>.md` (between yours in `~/.greenlight/prompts/` and the bundled ones) and, in `.greenlight/config.json` (or the legacy `.greenlight.json`), a `setup` and a `teardown` shell command and the `lifecycle`, `prompts`, `automation`, `web`, `ios` and `macos` sections. Each is code the repo hands your machine (a lifecycle's `Run:` commands and `automerge`, the hooks), so, as with direnv, none is used until you approve its exact bytes: `scripts/trust.py status <repo>` shows what the main checkout holds and its SHA-256, `trust.py allow <repo> [--sha HEX]` approves it, `revoke` and `list` the rest (`~/.greenlight/trusted_playbooks.json`). Any changed, added or removed byte blocks it again at once, and Greenlight pings you to review it. Approved hooks run headless too: `setup` when Greenlight makes a workspace (adopt, the CLI; a failure starts no agent), `teardown` before it removes one (cleanup; a failure only warns), each killed after 10 minutes. A symlink out of the checkout or a file over its cap (64 KB, 16 KB for the config files) is never read; Greenlight pings you about it, and `diag.py doctor` counts such files under `playbook_files`. The New workspace and Delete dialogs still show the command and run it only on your say-so.

**`.greenlight/config.json`: a repo's shared defaults.** A repo can commit `.greenlight/config.json` (next to `.greenlight/lifecycle.md`) to give every developer of it the same starting point: its look, dev cycle, prompts, automation and the keys below. The legacy `.greenlight.json` still works beneath it, key by key. Each value is only a default: **your settings win**. Precedence, lowest to highest: built-in < the repo's `.greenlight.json` < its `.greenlight/config.json` < your `~/.greenlight/config.json` (only the keys you set, and only these: `web`, `ios`, `macos`, `merge_method`, `review_bot`, `auto_ready`, `auto_merge`, `auto_stack`, `require_human_approval`) < your per-repo override `~/.greenlight/repos/<org>__<repo>.json` (and `repos/by-host/<host>__<org>__<repo>.json` for hooks/host-specific overrides) < env (`GREENLIGHT_IOS_HOST`, …). Every other key, `appearance.theme` and `name` included, has no global setting: override it per repo. `setup` and `teardown` are kept per forge, port included (a remote URL that names a port gets a file name ending in a digest), so one repository's never run or reset in another; the other keys are shared by every checkout of that `<org>/<repo>`, whatever its forge, unless a `by-host/` file sets them. The lifecycle knobs slot in with your lifecycle document: the repo's `lifecycle` section < your config.json key < the lifecycle's own `Options:` line (yours or the repo's) < your per-repo override. Once you edit the Options yourself (more than picking where agents run), they're yours whole: the repo's knobs are off, and an option you leave out stays off (Options that match the base's again follow it, and the repo's knobs, as before). `web`, `ios` and `macos` read the main checkout's approved files (never a linked worktree's branch), then yours (`macos` inherits all `ios` layers beneath all `macos` layers, so set `macos.mac_host` to override a repo's `macos.mac_host`). **Settings › Repositories › Config** shows every key's effective value and where it came from (Greenlight, the repo, you), overrides one for you or resets it to the repo's. When connected to a server, the Mac mirrors Config saves and resets only when both checkouts identify the same forge and full project path. If the remotes differ, or either one is missing or uses an explicit port, the server keeps the change, the Mac copy stays as it was, and Settings says why. Files are read from the main checkout only (never through a symlink, at most 16 KB); unknown keys and wrong types are dropped and listed there. Its `lifecycle`, `prompts`, `automation`, `web`, `ios` and `macos` sections steer agents, start dev servers, or direct SSH/build bridges, so they apply only once you approve the repo's playbook (`trust.py`, above); a repo that holds none of them keeps the approval digest it had.

| Key | Type | What it does |
|---|---|---|
| `name`, `look`, `host`, `hosts`, `commands`, `setup`, `teardown` | as `.greenlight.json` below | the terminal project, its look, the Basement's saved commands (`[{name, run, agent?}]`), the workspace hooks |
| `appearance` | `{theme: "forest"\|"night"\|"phosphor", colors: {light: {key: "#RRGGBB"}, dark: {…}}}` | color keys `canvas`, `chrome`, `chrome_fg`, `surface`, `fg`, `muted`, `accent`, `needs`, `your_move`, `working`, `crashed`; the sidebar's `cfg.appearance` carries it resolved (not yet applied to the window's theme), with `yours` naming the keys your override set |
| `lifecycle` | `{doc, merge_method: "merge"\|"squash"\|"rebase", review_bot: string\|null, auto_ready, auto_merge, auto_stack, human_approval: bool, host: "server"\|"mac"\|"auto"}` | the dev cycle's knobs; `doc` is the lifecycle markdown (default `.greenlight/lifecycle.md`) |
| `prompts` | `{<kind>: string}` | default prompts for the card moves (`review`, `verify`, `threads`, `ci`, `conflicts`) and `dispatch` (notes every dispatched agent's brief carries); a `.greenlight/prompts/<kind>.md` file wins over the inline one, and yours over both |
| `automation` | `{autorun: {<kind>: gate}}` | Auto-run's default gates until you save your own in Settings › Repositories › Auto-run |
| `web`, `ios`, `macos` | objects | the preview/run settings the web, iOS and macOS tools read |

`examples/repo-config.example.json` uses every section.

**`.greenlight.json`.** A repo can name its terminal project in its main checkout, so a teammate who clones it gets the same one. A window showing just that project asks, top right, whether to wear its look (its **Local Lights**; No keeps the default colors, and the look dialog switches between Default and Local Lights any time), opens its first shell on `host` (when it's one of yours) and lists only `hosts` (plus Local and any with shells open). The look dialog's **Save to <repo>** writes only the colors you set, in the half (Dark or Light) you set them in, plus the name of a project you made in the app when neither the repo nor your override has one; commit it to share. Folders stay per machine, in the app's own `projects.json`, which **Settings › Projects** edits (each project's name, folders, default folder and repos; the Basement's and Greenlight Center's **Edit projects…** open it); a repo you put in a project yourself stays there.

```json
{"name": "Platform", "host": "devbox", "hosts": ["devbox", "gpu"],
 "look": {"dark":  {"strip": "#1d2330", "fg": "#d8dee9", "accent": "#88c0d0"},
          "light": {"strip": "#eef1f5", "fg": "#2e3440", "accent": "#5e81ac"}}}
```

`look` is a pair: `dark` for the Basement (the terminal, always dark), `light` kept for Greenlight Center (the dashboard, always light; nothing wears it yet). A flat `look` (older files) is the dark half. Keys: `strip fg dim hair accent focus o r g b p y t` (CSS colors, the chrome only). Repos in no project are **No Man's Land**. In a window, the look dialog (brush icon) also has eight **premade looks** under the prompt (a click wears one; Undo walks back) and **Advanced** (a color picker for every key, live).

### Local goals and run profiles

From a branch worktree, run `greenlight.py repos add .`, set its goal in the Basement and run `greenlight.py scan --workspace .`. A goal without a GitHub or GitLab origin appears on the board as local. It needs no forge account. Use `greenlight.py workbench pause`, `complete --outcome "Prototype measured"`, `archive` or `reopen` in that worktree. Scan again to refresh the board. Archive hides the card and keeps the checkout and outputs. `workbench status` shows the last recorded result. Adding an origin leaves a tracked local goal local until `workbench promote` hands it to the normal PR/MR scan.

In `$GREENLIGHT_HOME/run-profiles.json` (default `~/.greenlight/run-profiles.json`), key profiles by the absolute main checkout path from `greenlight.py repos list`. All its worktrees share these settings.

```json
{
  "/path/to/shop": {
    "store": {
      "folder": "apps/web",
      "start": ["{pm}", "run", "dev", "--port", "{port}", "--strictPort", "--host", "127.0.0.1"],
      "health_url": "http://127.0.0.1:{port}/",
      "checks": ["web", "api", "docs"],
      "host": "local"
    }
  }
}
```

Declare the names in the trusted lifecycle's Local Checks section. Checks run at the worktree root, so a shared change can match multiple packages.

```markdown
## Local Checks

- `web` — `pnpm --dir apps/web test` Glob: `apps/web/*` `shared/*`
- `api` — `go -C apps/api test ./...` Glob: `apps/api/*` `shared/*`
- `docs` — `make docs` Glob: `docs/*`
```

Run `greenlight.py workbench inspect store` to preview the folder, host, command and checks. Omit `start` to infer the package script. `workbench start store` launches in the package folder and waits for readiness. Use `workbench stop store` to stop it. Launching a package runs its code, so inspect it first.

`greenlight.py workbench check store` and `tryout.py profile store` use the same verification checks and cache. Both include uncommitted changes and accept `--base branch` (default `main`). Results distinguish unmatched paths (`out_of_scope`), push-only checks (`not_on_verify`) and checks left after a failure (`unrun`). For an SSH host, install Greenlight at `~/.claude/skills/greenlight` there and provide the same checkout path, profile and trusted checks. The runner compares the plan, Git tree, HEAD and changed files before executing. It does not copy dependencies or files.

### Add another test Mac over SSH

List it in `tryout.hosts` in `config.json`, beside the main one in `tryout.host`; each job goes to a free one. If the account you log in to has no desktop session (a separate account just for tests, say), list it in `tryout.windowless_hosts` too, so it gets only jobs that open no windows (`typecheck`, `test-ios`, `test-webkit`):

```json
"tryout": {"host": "mini", "hosts": ["spare"], "windowless_hosts": ["spare"]}
```

When no host with a desktop can take the other jobs, they don't run and are reported as unproven. The rule covers the machine you run it on too: list it by name or as `local`. Naming a host with `--host` skips this rule.

### Use your Mac as a second test host

When Greenlight runs on a remote host (with a primary test Mac in `tryout.host`), your own Mac can join `tryout.py` as a second test host with no inbound SSH (Remote Login stays off):

- **Turn it on or off anytime:** Open **Settings › Hosts › Test host** in Greenlight on your Mac and flip **Use this Mac as a test host**. The Mac connects outbound over your existing SSH route via `scripts/tryout_worker.py` and registers under `$GREENLIGHT_HOME/tryout/workers/`.
- **Plugged in only:** Jobs run only while on AC power.
- **Daytime (08:30–03:00 local time):** Takes only proven windowless jobs (`typecheck`, `test-ios`, `test-webkit`). Any gate that opens windows or takes focus (`test-ui`, `test-swift`, screenshots, `bughunt-fuzz`) stays on the other host.
- **Overnight (03:00–08:30 local time):** Takes all jobs, including app UI tests and screenshots, while unlocked. If the screen is locked, app UI tests route to the other host while windowless jobs still run.
- **08:30 cutoff and drop recovery:** At 08:30 local time, any running app UI test on your Mac stops cleanly and reruns on the other host while running windowless jobs finish. If the Mac sleeps or drops off mid-job, the job reruns on the other host.
- **Optional 03:00 wake schedule:** Greenlight never runs `sudo` or changes `pmset`. First check existing schedules with `pmset -g sched` (`pmset repeat` replaces any existing repeating schedule, and `pmset repeat cancel` clears all repeating schedules). To wake your Mac before 03:00 while plugged in, run once in Terminal on your Mac (also printed by `python3 scripts/tryout.py wake-schedule` and copyable in Settings › Hosts):

```bash
sudo pmset repeat wakeorpoweron MTWRFSU 02:58:00
```

Check with `pmset -g sched`, or clear repeating schedules later with `sudo pmset repeat cancel`.

Each test Mac runs one job of each kind at a time (`tryout.max_slots` in `config.json`). To let one bigger Mac take more, give it its own number: `"tryout": {"host_slots": {"spare": 2}}`. Jobs that open the app always run one at a time. Remote Macs with 8 GB or less also share one slot across pools. To cap other hosts, set `"tryout": {"heavy_slots": {"mini": 1}}`. Queue jobs through `scripts/tryout.py run`, including on the test Mac. Clean revisions reuse successful CI checks by default and wait up to 120 seconds for mapped jobs in progress (`tryout.ci_wait_secs`, or `--no-reuse-ci` to run independently). After all iPhone shards pass, the Notifications suite still runs on a test Mac. Its tests require a push token.

## Agent harnesses

`harness.py` builds every headless agent command. Each harness runs with safe permissions unless you opt into bypass:

| harness | default | `harnesses.<name>.bypass: true` |
|---|---|---|
| claude | `--permission-mode acceptEdits` | `--permission-mode bypassPermissions` |
| codex | workspace-write sandbox | `--dangerously-bypass-approvals-and-sandbox` |
| agy | `--mode accept-edits` | `--dangerously-skip-permissions` |
| opencode | permission asks are rejected | `--auto` |
| pi | **refuses to run** | no flags (pi has no permission gate or sandbox) |
| gemini | `--approval-mode auto_edit --skip-trust` (headless Gemini CLI won't start in an untrusted folder; trusting it loads that folder's `.gemini` settings) | `--approval-mode yolo --skip-trust` |

**Chief in safe mode** uses a narrower profile for Claude, Codex and Antigravity. It includes Greenlight state and code, worktrees on the window's board, Claude and Codex transcripts, and read-only `gh` and `glab` commands. Claude uses default permission mode and Antigravity uses request review. Codex skips user configuration and uses a read-only filesystem profile with a local `chief_read` tool for files, directory listings and forge queries.

**Approve & run** runs the displayed command once on the chat host and sends its output to the same provider. Switch back to the issuing provider and window scope before approving. **Always allow** saves the listed command prefixes for Claude across windows. Other Claude tool rules apply to one turn. Codex and Antigravity offer one-time commands only. Unsupported grants appear as blocked calls.

An interactive session (a dispatch, a Basement tab) gets `--skip-trust` only in one of Greenlight's own worktrees, or anywhere with gemini's `bypass` on. Review and fork checkouts never get it, even with `bypass` on. agy and codex follow the same rule: they get a trust override for that one session, never saved to their config.

**direnv.** Agents start from a command, not a prompt, and direnv loads `.envrc` only at a prompt, so an agent doesn't get its variables. To load them, add this line after direnv's hook in `~/.zshrc`: `eval "$(direnv export zsh)"` (bash: `eval "$(direnv export bash)"` in `~/.bash_profile`). direnv blocks the `.envrc` of every new workspace until you allow it: run `direnv allow` there, or make it part of the repo's `setup` command.

**Claude's first launch in a repo.** Claude has no flag that trusts a folder for one session, and Greenlight doesn't edit `~/.claude.json` (every running Claude session rewrites that file). So the first Claude that Greenlight starts in a repo's worktree can stop on two one-time screens. Until you answer, the board shows the agent as waiting on a trust prompt, never done. Answer both in the workspace terminal:

- **Folder trust** ("Quick safety check: Is this a project you created or one you trust?"). Claude records trust per repository: a worktree inherits its main checkout's answer, and answering *Yes, I trust this folder and its repository* in any worktree trusts them all. To skip it entirely, run `claude` once in the main checkout and accept. Trusting a parent folder (like `~/.worktrees`) doesn't cover the git repos inside it. Because the answer covers the whole repository, review and fork worktrees of a trusted repo also start without this dialog, and Greenlight can't take that trust away for one worktree.
- **Bypass mode's warning** ("WARNING: Claude Code running in Bypass Permissions mode"). With `harnesses.claude.bypass: true`, Greenlight passes `skipDangerousModePermissionPrompt` in that session's `--settings`, so Greenlight's launches skip it without writing to your `settings.json`. A `claude` you start yourself shows it once; *Yes, I accept* saves the same key to `~/.claude/settings.json`.

Unattended work (automations, the menubar chat) runs shell commands, so in safe mode some tasks stop at a refused permission. Only set `bypass` on a machine you're comfortable letting an agent drive.

### Set up a workspace agent

Use the checkout from [Quick start](#quick-start) on the machine that runs the agent. The directory
`~/.claude/skills/greenlight` also works as the script directory for Codex and Antigravity. You can use
Greenlight Center without installing Claude Code or invoking a slash command.

1. Start each CLI you plan to use as the account that runs Greenlight. Complete its sign-in and
   try a short prompt. On an SSH host, do this there too. Authenticate `gh` or `glab` on that host
   for forge reads. Configure approved MCP servers, plugins and search access separately in each
   CLI that supports them. Switching providers does not transfer credentials or connector access.
2. Merge the keys below into that host's `~/.greenlight/config.json`. This example puts Antigravity
   first for dispatch and selects it for dashboard calls. List only CLIs you’ve signed in to,
   including fallbacks. For one default CLI, use its name (`claude`, `agy` or `codex`) as the sole entry
   in `agents` and the value of `llm_harness`, for example `"agents": ["codex"], "llm_harness": "codex"`.
   Chief uses its own model selection. Other installed CLIs can still enter the fallback order
   through `harnesses`, [model fallbacks](#quota-fallback) or a workflow’s default. Check these
   and any model pins before switching. Use `<harness>:<model>` to pin a model to a specific CLI.

   ```json
   {
     "agents": ["agy", "claude", "codex"],
     "llm_harness": "agy"
   }
   ```

3. From the checkout, run `python3 scripts/diag.py doctor` and check the configured agent binaries
   and forge login. Run `python3 scripts/harness.py models` to inspect model IDs. A listed model
   can still be unavailable to your account or out of quota. For an SSH host, also check the
   noninteractive environment with `ssh <host> 'cd ~/.claude/skills/greenlight && python3 scripts/diag.py doctor'`.
4. Register a trusted scratch repository with `python3 scripts/greenlight.py repos add /path/to/repo`.
   In the Basement on that host, choose **New workspace…**, select the repo and enter a goal such as
   “Read README.md and tell me its first heading.” Check the agent named on the Start tile and review
   any repo setup command before choosing **Create workspace**. Confirm the reply matches the file
   on the new branch. This checks the default workspace launch. In Chief, select each provider
   in turn and ask it to read a known item from an approved source. Check which provider replied.

### What changes with the provider

Claude Code, Antigravity and Codex support workspace dispatch, automations, Chief chat,
dashboard avatars, page design, suggestions, tab naming, System One decisions and quota fallback.
The Basement can launch and detect all three and show alerts. View transcripts in **All output**.

| CLI | Model source | Chief images | Recovery after tmux loss |
|---|---|---|---|
| Claude Code (`claude`) | Anthropic `/v1/models` (cached 1h), fallback to bundled list | Sent with the message | Uses the recorded interactive session ID or tries the latest conversation in that directory |
| Antigravity (`agy`) | `agy models` (cached 1h) | Must open each image with its file tool, or the reply fails | Can reopen the latest conversation |
| Codex (`codex`) | Local model cache or `codex app-server` `model/list` (cached 1h) | Passed directly with `--image` | Can reopen the latest conversation |

When several sessions share a directory, check the conversation before continuing work. If a
question has no reply card, answer in the terminal. For image tasks, choose a model that can
interpret images and confirm it can describe the contents. Chief sends images only to these three.

Chief refreshes standing instructions when you resume a conversation. When you switch providers
or quota fallback kicks in, Chief shares the scoped board and excerpts from up to four recent
exchanges in the same window and workspace selection. After a workspace leaves the window, later
exchanges stay with their provider until you add it back or Clear, which removes this local
history. Keep key decisions in workspace notes because native conversation history stays with the
original provider.
Under **Context**, **Compact** uses Claude Code’s built-in summary. On other providers it starts
a fresh session with those excerpts.

Chief's Claude permission profile can turn supported denials into approval cards. On Codex and
Antigravity, check the CLI permissions if a read fails without a card. Leave bypass off. A
workspace agent's default permissions can allow edits. For background text generation and nightly review, see [Restricted calls](#restricted-calls).

The [harness parity audit](docs/harness-parity.md) documents the source code and live checks behind these differences.
See [lifecycle hooks](#faster-agent-updates-with-lifecycle-hooks) for each CLI’s setup.
[Cross-harness parity](https://github.com/cbarraford/greenlight/issues/552) tracks the remaining
differences, including skill discovery, repository hooks, desktop helpers, usage reporting and
local and SSH verification.

### Other harnesses

- opencode, pi and Gemini CLI: dispatch, automations, the menubar chat, limit fallback, and Basement tmux launch/detection under native mode (`ade_basement.py` detects `claude`, `codex`, `agy`, `gemini`, `opencode`, and `pi`). The plain **Gemini CLI** entry runs that CLI's default model; `gemini-*` model IDs run through `agy`.
- All six: Greenlight reads an agent's terminal (its last ~60 lines, `ade_common.agent_state`) as one of working, waiting for you, finished, stuck in a loop, rate limited, logged out or an unsent draft. Claude, Codex, agy and Gemini drafts are recognised (`ade_common.draft`); opencode and pi drafts read as empty.

In Settings, the model selector shows where the selected catalog came from, refreshes live when opened (debounced to 5 s, with a manual Refresh button), and caches plain `harness.py models` lookups for an hour. Claude queries Anthropic's `/v1/models` using `ANTHROPIC_API_KEY` or read-only Claude Code OAuth credentials (`.credentials.json` or macOS Keychain), falling back to a stale cache and bundled choices. Codex reads its local cache when fresh on non-refresh lookups or queries `codex app-server` (`model/list`). Antigravity, OpenCode and Pi query their CLIs, and Gemini CLI queries `gemini models` when supported (otherwise falling back to bundled choices). A stale catalog stays selectable if refresh fails. Each harness also has a default that respects its configured model. Search appears for groups with more than 20 choices.

The footer shows signed-in accounts in fallback order, followed by other installed accounts. Open a meter to see family limits and retained readings. A dash means the reading is unavailable or has reset. In All output, hover the token count for each transcript’s input and output. Input includes cache reads. Partial totals exclude missing readings, and an estimated cost appears only for complete usage with known Claude pricing.

### Restricted calls

Background text generation (including suggestions, page design and System One CLI calls) runs without tools. Nightly patch review receives only the supplied prompt and diff. Both use a fresh directory and ignore `bypass`. Claude Code qualifies for both. It must support safe mode, strict MCP configuration, disabled commands, an empty tool list and explicit file read denial to prevent automatic `@file` expansion. Codex and Antigravity qualify for text generation only. Codex runs with no filesystem, a read-only sandbox, no user config or rules, and its tool features off. Antigravity denies each of its tools by name. A run whose events show a tool step is discarded. The desktop helpers launch all three with the same controls. Greenlight skips other CLIs, even when selected as the primary. Without an eligible runner, generation returns no answer and review fails.

## Quota fallback

Greenlight tries available models in order for Chief, automations, workspace launches, reviews, suggestions, and page design. It uses the cached usage windows and remembers quota errors across requests. A model-specific limit leaves other models eligible, while a subscription-wide limit pauses that account's candidates. The primary becomes eligible again when the window resets or the cooldown expires.

Background dispatch, automations and nightly reviews skip missing CLIs and check local sign-in for Claude Code, Codex and Antigravity. Run `python3 scripts/bughunt_quality.py pick-reviewer claude --all` to see eligible lifecycle reviewers for a Claude-authored patch. Omit `--all` to pick a single [prompt-only nightly reviewer](#restricted-calls). It prints skips to stderr and lists the author’s harness last if configured. An empty list means no reviewer is available. For dispatch diagnostics, run `python3 scripts/diag.py tail --kind candidate_skip`.

For separate Claude or Codex logins, list the existing credential directories in preference order. Greenlight tries each subscription of a provider before moving to the next provider, and checks each login's sign-in in its own directory. Direct launches use the first one; existing installs with no list keep their current login. Greenlight reads credentials from these directories and does not copy or edit them.

```json
"harnesses": {
  "claude": {"subscriptions": [
    {"id": "work", "label": "Work", "config_dir": "~/.claude-work"},
    {"id": "personal", "label": "Personal", "config_dir": "~/.claude-personal"}
  ]},
  "codex": {"subscriptions": [
    {"id": "team", "label": "Team", "home": "~/.codex-team"}
  ]}
}
```

Each `id` must be unique within its provider and cannot be `default`. Credential paths must be absolute or start with `~/`. `~/.claude` and `~/.codex` mean the CLI's own default login, so they can be listed beside others. Sign in to any other directory under the same path you list, without a trailing slash: `CLAUDE_CONFIG_DIR=~/.claude-work claude`, or `CODEX_HOME=~/.codex-team codex login`. On macOS, Claude names that login's Keychain item after the path. Settings shows each login’s sign-in state. Open the footer usage meters to see each login’s reset windows. `python3 scripts/harness.py limits` shows per-subscription limits; `limits --clear claude:work` clears one recorded cooldown, while `limits --clear claude` clears them all.

Set `agents` to the harnesses you want Greenlight to use. In `config.json`, `model_fallbacks` accepts an ordered list of model IDs, with optional `@effort`, for each workflow. For example:

```json
"model_fallbacks": {
  "chat": ["agy:gemini-4-neon-medium", "codex"],
  "review": ["claude"],
  "default": ["codex", "agy"]
}
```

`decide` covers System One and its semantic audit checks, `review` covers nightly patch grading, and `dispatch` covers workspace launches from the console. Background workspace dispatch follows the repository and step order in `routing`. For TypeSafe-backed reviews, set `system_one.fallback` to `haiku` to use the CLI model chain when TypeSafe is capped.

## System One

`scripts/decide.py` makes Greenlight's quick, calibrated calls: `bool`, `choice`, `score` and `batch` over one piece of text, each answer with its probability and the provider that gave it. It reads agents' terminals, the instructions in your goals (hold, stay draft, park, revisit on a date) and which hexes Chief's reply is about (P > 0.70 lights one; a lone hex at P > 0.85 opens its card). Set it in config.json, or in Settings › Automation › System One:

```json
"system_one": {"provider": "jev", "fallback": "haiku"}
```

- `jev`: TypeSafe's System One API. Key: `TYPESAFE_API_KEY`, then `decide.py key` (stdin; Settings' Set key… uses it).
- `haiku`: Claude Haiku 5.5 with structured output, over the Messages API when `ANTHROPIC_API_KEY` is set, else through `claude -p`.
- `local` (the default): no model. Every answer comes back uninformative (provider `local`), so Greenlight's own patterns decide, as before. Any failure falls back to this.

When the model's login fails across 15 minutes with no answer in between (an expired `claude` login, a revoked key; another CLI's failed login isn't seen), the orchestrator's tick pings you once (`@auth-outage:`; a quiet 30-minute tick sees it 30 minutes in): until then every call quietly fell back to `local`. A call that answers again (`decide.py test` counts) resolves the ping, as do 2 hours without a login failure.

A model can only add to what the patterns find: it can add a hold or a draft but never remove one, and it parks a workspace only at P ≥ 0.85. `decide.py test` asks each configured model a question with a known answer.

## Runway

The top floor, for work you've handed over. Reach it from the floor bar, with ⌘↑ from Center, or as "Runway" in the command palette.
If something needs you, one question sits on top with its context and its answers: pick one there, or press its number. Under it, each
change Chief is driving is a track over Build, Review, Check, Try it out and Merge (earliest stage first), bright where it moved since you last looked, with
its PR link and how long Chief has had it. Merged changes stay listed, newest first, with what was checked and what wasn't, until you
clear them, or press **Hide** to keep them folded to a count until **Show** (search still finds them). Click a change to open Full send's swimlanes under it, with **Jump** to its agent's session; click again to close it. Goals you haven't handed over are one line: open it and use **Hand to Chief**. Reviews stay in Center.

## Full send

Send a workspace to the Runway and Chief takes it from there. In Center you can:

- ⌘-click it, or press **R** on it.
- Drag it up. The board slides down to uncover a landing strip; drop it there.
- Type "send" and its name in the chat, or "send everything in review". What you name lights up as you type.
- Take Chief's offer. When work needs nothing from you, one card in the chat lists it. Untick any you want to keep. **Not now** keeps it quiet until something new is ready.

It lands on the strip at the stage it has reached, with an **Undo**. One that is asking you something shows its question first and goes once you answer.

The workspace moves from the Overview and List into the **Full send** view: open it from a goal's **Show in Center**, or from the search note that counts what's there. Chief drives it to merge. Its coding agents and Chief's calls about it run on one strong model
(the fresh verifier keeps its own, different agent). The merge that would be yours ("merge it?", or your solo review) is
Chief's once it passes the semantic audit, as `automerge` would take it: only with a step of your own before merge, a lifecycle
you trust, and into the default branch. It still stops for a sign-off, a merge you held, a stacked MR, a forge or repo that
requires a human approval, and any call Chief isn't sure of. A question is answered for you (and logged, with its undo) only
when the model is sure, your past answers agree, and neither the question nor the answer is a merge, delete, stop or reset.
Return it to the board from its row; it leaves on its own once it's merged.

Full send authorizes audited pushes to your PR branch even when the repository’s ordinary Auto-run setting stops before a push.
This also applies to saved CI, conflict and review-thread fixes you launch from Center. Your saved prompts stay unchanged.
Chief checks that the worktree is clean and the remote head is unchanged. A rewritten branch requires an explicit lease and
proof from Greenlight’s rebase record, Git’s reflog or an independent review. A different harness can check the
commit ranges and trees for conflict resolutions preserving both sides’ intent or a squash declared in the goal.
Greenlight signs the approval for the exact old and new heads, target and goal. Findings go to you for a decision.
Before a Full send force-push, Greenlight keeps the old head on the local branch `backup/<branch>-<old head>`.
The signature detects edits to a receipt. It assumes that processes with access to the signing key in Greenlight’s private state are trusted.
A target branch that moves forward gets a fresh audit, up to two publishing agents for the same commit before Chief asks you. Missing evidence, a changed PR head, a failed audit, or a separate human decision still
blocks publication. Withdrawing a workspace cancels its queued push authorization.

If two agent launches leave the same step stuck on the same evidence, Chief pauses and asks once. **Dispatch again**
allows one more attempt. **Leave it** keeps work paused. A new failed CI run can reopen an automatic decision, while
your answer stands. A forge retry has its own allowance. A launch that may have succeeded is checked again before
Chief offers a retry. With the orchestrator enabled, joining Full send and known recovery times (such as a quota reset)
queue a fresh check of that workspace.

```json
"full_send": {"model": "claude-opus-5-5", "effort": "high"}
```

The model is any id or `harness:model` (a `gemini-*` id runs on agy); set it in Settings › Automation › Full send (saved on
greenlight's host and on this Mac) or with `fullsend.py config --model M --effort E`. The effort applies to the coding agents;
Chief's calls use the model with System One's own call settings. The Full send view also includes a **Confidence** dial (saved to
`config.json`'s `orchestrator.min_confidence`, default `0.75`, or via `fullsend.py config --min-confidence <0.0-1.0|cautious|balanced|bold|yolo>`):
**Cautious** (`0.90`), **Balanced** (`0.75`), **Bold** (`0.50`), and **YOLO** (`0.0`). Turning the dial all the way to **YOLO** removes
confidence-based pauses on forks, rig-only verify triage, and Full send written questions whenever the model answers, while hard safety
boundaries still stop it (sign-offs, held merges, keep-draft goals, required forge approvals, audit blocks, destructive command guards,
retry/loop caps, unprovable rewritten branches below 90% certainty, dirty worktrees, and unreachable models). YOLO also never asks you
anything about a PR: it takes the answer that merges soonest, accepts what's left once its tries are used up (never a serious verifier fault, a weakened test or a skipped review), adds bugs it left out to the repo's one open
"Follow-ups" issue and drops nits (GitHub repos you own), and parks a suspected secret or a step that can't go on. A daily digest lists what it decided, filed and parked. `fullsend.py on|off <ws>` and `list` do the rest from a shell. With no workspace selected, Chief's moves draws fleet lanes across every full-send workspace (up to 500 kept moves each) with a longest-waiting needs-you banner, optional `max_concurrent_agents` cap in the summary line, and numbered cards for anything off (including slow running steps). Picking a lane or card opens that workspace's own swimlanes and log, recording what Chief did, which agent and model, how long each step and agent run took, and how sure each call was; closing it returns to the fleet at the same scroll.

## Diagnostics & privacy

Greenlight keeps a local diagnostic trail so an AI can troubleshoot it: `scripts/diag.py summary | errors | tail | doctor | bench` (JSON).
It records structured events only (which command ran, how long it took, its exit code, the exception type and a class
such as `auth` or `timeout`, the code location, the app's menu and button commands) in `~/.greenlight/diag/events.jsonl` and
`~/Library/Logs/Greenlight/app.jsonl`, each capped at 5 MB × 4. It never records message text, titles, goals, argv,
stderr, paths, hosts, or workspace, branch and MR names: those appear only as salted hashes, and the salt never leaves
`~/.greenlight/diag/salt`. Nothing is uploaded. Delete it any time with `rm -r ~/.greenlight/diag ~/Library/Logs/Greenlight`.

To report a bug, use the app's **Help › Report a Bug…**, ask Chief to file one, or run
`diag.py report --title "…" --body-file -` (a preview) and then the same command with `--execute`, which files it on
cbarraford/greenlight with `gh` (or opens GitHub's form without it). The report carries the trail's summary, its
errors and its newest events. Every string is checked again against the secret and personal-data patterns `audit.py`
uses and your `leak.re`: an event that matches is left out, your own text must pass the same check, and if the check
can't run, nothing is exported. In the app you can add screenshots and video, up to GitHub's limits. Greenlight redraws still PNG and JPEG
files without their metadata, takes the location out of MOV and MP4, and gives every file a neutral name. It can't check what's in a picture, so
look before you tick the box. GitHub takes uploads through `gh` only from people who can write to the repo; for everyone else the app files the text, opens the issue and shows the
files in Finder to drag in. `diag.py bundle` writes the same data to a file (mode 0600) for you to read or attach.

The footer's **Report a bug** button becomes **Report a new error** when a Greenlight script crashes, or a page throws, in a way this
install hasn't seen before, and stays so until you file or skip it. The report holds only versions, the error's type and its place in the
code, and you can read all of it first. Settings › General chooses between never asking, asking (the default) and filing new errors by
itself, at most three a day. Failures from the network, a sign-in or a timeout don't count. `scripts/error_reports.py` does the work.

Greenlight keeps a private list (`~/.greenlight/diag/bug-records.json`) of the bugs you hit or reported and asks GitHub how their issues
are doing. When an update holds a merged fix for one, the update prompt says so; a fix that arrived another way is announced once in the
footer. If a fixed error happens again on a version with the fix, the footer offers to reopen its issue, with the exact comment shown first.

## Layout

| path | what |
|---|---|
| `SKILL.md` | the skill: how Claude Code runs Greenlight |
| `AGENTS.md` | notes for coding agents (Codex, agy; `CLAUDE.md` and `GEMINI.md` point at it): the diagnostic trail and its privacy rules |
| `PHILOSOPHY.md` | what Greenlight believes: which option wins when two both work; read it before changing how something behaves |
| `scripts/greenlight.py` | scan, next step per workspace, report, pings |
| `scripts/adopt.py` | a workspace for each open MR/PR of yours or awaiting your review |
| `scripts/intake.py` | opt-in: a workspace for each allowlisted, tagged tracker issue (GitHub, GitLab, Linear, Jira), and the ticket hears when its MR opens and merges |
| `scripts/placement.py` | where each workspace's agent runs; flags and recreates ones not on the host greenlight runs on |
| `scripts/lifestage.py` | where each change is in its lifecycle (stage and sub-stage), who holds it, the suggested move |
| `scripts/dwim.py` | the fast path for board commands said, typed in the chat or in ⌘J (“park the two auth ones”, “hold #42”, “fix CI on the red ones”): done in under a second with an Undo toast, or handed to Chief when it’s ambiguous or destructive; and the voice stage’s instant table / timeline / diff / lifecycle card |
| `scripts/cleanup.py` | deletes finished workspaces when nothing can be lost |
| `scripts/decisions.py` | the decision record: every question Greenlight asked you, the situation, and your answer (`~/.greenlight/decisions.jsonl`) |
| `scripts/auto.py` | Greenlight's own cron-style automations (`--orchestrator`: the deterministic tick instead of an agent) |
| `scripts/microtick.py` | the micro-tick queue: debounced, cooled-down single-workspace ticks (`enqueue`, `drain`, `poll`, `watch`) |
| `scripts/phone_api.py` | opt-in server for the iPhone app: pair and revoke phones, open questions out, answers in, on loopback behind `tailscale serve` (`check`, `pair`, `revoke`, `install`; see [docs/iphone.md](docs/iphone.md)) |
| `scripts/phone_answers.py` | what a paired phone may see and answer; merges, sign-offs, promotions, verdicts and trust stay on the Mac |
| `scripts/phone_push.py` | tells paired phones, straight through Apple's push service, that a question holds you up or has closed; no question text in the push |
| `scripts/attention.py` | the one rule for when a question interrupts you: work is stuck behind it, or all full-send work has stopped |
| `scripts/away.py` | your away hours, shared by the Mac app, every host and the phone |
| `scripts/phone_loft.py` | the phone's Loft: your goals and how each stands, what shipped, and what Chief decided |
| `scripts/phone_runway.py` | the phone's Runway: Chief's tracks over five stages, recent step moves, and merged changes with recorded proof |
| `scripts/phone_center.py` | the phone's Center: the board, one workspace, its terminal to read, and what may be typed to its agent |
| `scripts/phone_chief.py` | the phone's own conversation with Chief: messages, streamed replies, what you allow, and the answers Chief acts on |
| `scripts/phone_live.py` | the phone's Live Chat: a tunnel to OpenAI's or Gemini's voice service that keeps the key on the host |
| `scripts/phone_origin.py` | what Chief may not do when a phone asked: merges, sign-offs, promotions, verdicts, trust, and commands off its list |
| `scripts/orchestrate.py` | a greenlight run with no LLM session: adopt, scan, `next.cmd`, goal backfill, templated dispatch with state cards, cleanup; `decide.py` only at ambiguous forks (`plan` shows what a tick would do) |
| `scripts/guardrails.py` | the orchestrator's guardrails: config `routing` (agent and model per step and repo), `orchestrator.max_concurrent_agents` (fleet-wide live agents), `quota_throttle_pct` (background headroom per harness, from usage.py's cache) and `watchdog_minutes` / `watchdog_action` (after 90 min by default, one retry for a confirmed stalled Full send agent, otherwise escalation and optional session termination) |
| `scripts/ci_intel.py` | CI failure & flake intelligence for the tick: fingerprints failed job logs (bounded, cached fetches), holds N Fix CI agents behind one `@ci-outage` ping when a repo's base or its CI is broken, retries an infra failure, a verified flake or a job its target branch fails too once per (sha, job), leaving an aggregate GitHub `ci-gate` job out; `summary` / `flakes` / `classify` |
| `scripts/ws_state.py` | per-workspace state cards (`~/.greenlight/state/<ws>.json`) carried into every dispatch and failover, and the top-K retrieval the chat uses instead of the whole board |
| `scripts/conflict_radar.py` | the overlap radar: active sibling workspaces of one repo that change the same files (`file_overlap`) or the same lines (`hunk_conflict`), read-only from `git diff`; on scan rows and cards, warned in every brief, and the orchestrator merges the further-along sibling first (`show` lists them) |
| `scripts/blocking.py` | opt-in: what you're blocking under a team's GitLab review rules |
| `scripts/harness.py` | the agent CLIs |
| `scripts/usage.py` | each agent's plan usage (Claude, Codex, pi through its Claude or ChatGPT sign-in, Antigravity and Gemini CLI through their Google sign-ins; OpenCode n/a) for the footer meters, read with the CLIs' own sign-ins and cached a minute |
| `scripts/diag.py` | the diagnostic trail: structured, hashed events and the `summary`/`errors`/`tail`/`bench` queries (see `AGENTS.md`) |
| `scripts/error_reports.py` | new crashes offered as public GitHub issues, behind `diag.py bug` and the footer's Report a new error |
| `scripts/bug_notices.py` | the bugs you hit, followed from issue to merged fix to the build that holds it: the update prompt's and footer's “fixed” notices, and the offer to reopen |
| `scripts/bench.py` | harness outcome scorecard, spend/token burn, step dwell, retry hotspots and +24 h decision outcome rates behind `diag.py bench` and the Center's Stats sheet |
| `scripts/update.py` | versioned backend installs for over-the-air updates: `install`, a locked `swap` with a smoke test, `rollback`, `adopt` (see `docs/UPDATES.md`) |
| `scripts/release.py` | builds and signs releases for the `stable` and `main` channels: version, backend tarball, notes, the signed feed (see `docs/RELEASING.md`) |
| `scripts/decide.py` | System One: quick calibrated decisions (Jev, Haiku, or none) |
| `scripts/ade.py` | the native workspace contract and import adapter registry |
| `scripts/ade_basement.py`, `scripts/worktrunk.py` | Worktrunk worktrees, `tmux -L greenlight` agents, repos.json and goals.json |
| `scripts/bins.py` | finds wt, tmux, gh, glab and the agent CLIs off a bare PATH (ssh, launchd, systemd); `bins` in config.json |
| `scripts/ade_orca.py`, `ade_cmux.py`, `ade_herdr.py`, `ade_t3.py` | legacy adapters used by the read-only Orca, cmux, herdr and T3 importers |
| `scripts/importers.py` | read-only one-shot imports of another ADE's repos and goals |
| `scripts/external.py` | coding agents running outside Greenlight's tmux, by worktree (passive coexistence) |
| `scripts/dash.py`, `scripts/chat.py` | the dashboard and Chief's chat backend. See [how a refresh reaches the app](docs/dashboard.md) |
| `scripts/dashboard_rows.py`, `scripts/dashboard_stream.py`, `scripts/dashboard_thumbs.py` | workspace display rules, stream revisions and screenshot previews |
| `scripts/parking.py` | brings a parked workspace that needs you back to the floor: takes `(parked)` out of its goal, unless you parked it with that same need |
| `scripts/peers.py` | other hosts' workspaces (config `peers`): their boards over ssh for Chief's board, where a workspace lives, and an allowlisted command run there (#292) |
| `scripts/chief_perms.py`, `scripts/chief_read.py` | what the chat's Chief may do without asking in safe mode, what a denied call becomes (Approve & run, Always allow, blocked), and the Always-allow rules (#292) |
| `scripts/sync.sh` | copies the checkout to a remote host that has no checkout of its own |
| `scripts/dev.py` | dev copies: the app per worktree, live on your Mac |
| `scripts/ios.py` | native Swift iOS workbench: per-worktree cloned Simulators, isolated `DerivedData`, compact `xcodebuild`/`xcresult` output, UI driving, visual evidence packs, multiplatform scaffolding, and `devicectl` device deploys (`greenlight.py ios …`) |
| `scripts/macos_app.py` | native Swift macOS desktop workbench: per-worktree isolated bundle IDs & `GREENLIGHT_APP_HOME`, background launches (`open -n -g`), Xcode & SwiftPM builds/tests, entitlements safety audit, Gatekeeper/codesign verification, non-focus-stealing window screenshots, and Tier-2 Tart/Lume VM tests (`greenlight.py macos …`) |
| `scripts/web_env.py` | web & full-stack workbench: deterministic per-worktree ports and `COMPOSE_PROJECT_NAME`, `.env.greenlight`, dev servers in Basement panes with healthchecks, and Playwright light/dark × desktop/mobile screenshots with console, page-error and network-failure evidence packs (`greenlight.py web …`; driver `scripts/web_snap.cjs`) |
| `scripts/ios_bridge.py` | Linux ↔ Mac SSH bridge for `ios.py` and `macos_app.py`: syncs a Linux worktree to your Mac, runs Xcode/Simulator/macOS commands there, and pulls back screenshots and evidence |
| `app/` | the macOS menubar app (Swift + `dashboard.html`, `terminal.html`) |
| `ios/` | the iPhone app (SwiftUI, built with XcodeGen from `ios/project.yml`): pair with a host and answer its questions. `make test-ios` tests it in a simulator against a throwaway host; see [docs/iphone.md](docs/iphone.md) |
| `app/Sources/HostRouting.swift`, `app/Sources/DashboardWork.swift` | per-host stream state, background page and suggestion queues |
| `app/diff.js` | the Diff workbench both pages share; `scripts/web_build.py generate` inlines it (and `app/web/shared/*.js`) into them after an edit (`check` runs in `make lint`) |
| `lifecycles/`, `prompts/` | bundled defaults (including `lifecycles/ios.md`, `lifecycles/macos.md` and `lifecycles/web.md`); yours in `~/.greenlight/` override them |
| `examples/` | a sample lifecycle |
| `brand/` | names, colors, icons |
| `tests/` | Python and Playwright tests |

## Dev copies

Working on the app itself: every worktree of this repo gets its own `~/Applications/greenlight-<workspace>.app`, kept live as the worktree changes. Nothing to run or relaunch after the one install:

```bash
# on the Mac, once. <host>: where the worktrees are (an ssh host, or "local"); <repo>: a checkout of this repo there
ssh <host> cat <repo>/scripts/dev.py | python3 - install <host> <repo>
```

- **Pages** (`dashboard.html`, `terminal.html`, their scripts) reload in the running copy about half a second after a save.
- **Swift** and `build.sh` changes rebuild the copy (unoptimized, ~15s) and relaunch it if it was open. A build that fails leaves the copy running as it was.
- A copy **opens by itself once**, the first time its branch changes the app. After that it's yours to open and quit. Delete the worktree and its copy goes too.
- A copy is its own app (bundle id `dev.greenlight.app.<workspace>`): its settings start as a copy of Greenlight's, it runs the **worktree's Python** against the real `~/.greenlight`, it has its own terminal tabs, and it posts no banners (Greenlight already does).
- `python3 scripts/dev.py log --wait`, in a worktree: what the Mac made of the sources as they are now, compiler errors included. That's how an agent on a Linux host checks its Swift.
- **Firewalls** (Little Snitch): a copy's ssh rides one tunnel's socket, so the only process that connects is launchd's `/usr/bin/ssh`, once, whatever the workspace and however often it's rebuilt. Not covered: a copy's shell on a host other than the one Greenlight runs on, and what you run in a Local pane.
- A branch from before dev copies gets none until it merges `main` (its `build.sh` would build over Greenlight.app).

`python3 ~/.greenlight-dev/dev.py status` shows the agents and each copy, `… uninstall` removes all of it, and `~/.greenlight-dev/log` is the log.

## Tests

Every PR runs Python checks. [GitHub Actions](.github/workflows/tests.yml) also selects browser, desktop and iPhone checks by changed path.
Each iPhone matrix waits for Python and uses at most two hosted Macs at a time. A new revision cancels the old PR run.
The required `ci-gate` checks the selected jobs. Local verification still needs every shard before reusing a full UI suite.

**After merge**, Linux and desktop checks run on each main push. A newer push replaces pending desktop jobs.
Set the repository variable `CI_SCHEDULE_MAC=true` to batch desktop checks on the latest main every three hours.
Intermediate commits can go untested in this mode. Periodic sweeps skip a repeat only when the latest desktop attempt
for that exact commit passed Swift and all three UI shards. Reruns and the daily sweep always run the desktop checks.
The 05:17 UTC sweep includes desktop and all five simulator shards.
Swift tests exercise real audio outputs and aggregate devices when available. Notification tests need a push token on the test Mac.

**Measure throughput** with `uv run --no-project python scripts/ci_bench.py --hours 6` from a checkout with `gh` signed in.
Use `--end 2026-12-30T16:50:00Z` to fix the UTC window. This reads one jobs page per attempt plus PR metadata and can
use hundreds of API requests. It includes runs created up to 12 hours before the window. Older runs and other workflows
can occupy slots outside this estimate. Unresolved PRs and truncated merge history are flagged. The first-gate counts
separate cancellations from successes and failures. A cancelled run with a newer PR revision is a supersession candidate.

`runner_minutes` splits Mac time by hosted, self-hosted and unknown runner labels. `five_slot_utilization` counts
only hosted `xcode-27` minutes and is null when any Mac time cannot be classified. `retry_minutes_by_job` shows
where reruns spent Mac time. A failed-shard retry that reuses a successful iPhone build adds no build minutes.

**Evaluate proposed shards** in each PR’s workflow summary. All applicable suites still run.
Compare `replay.complete_shadow` and `replay.missed_failures` across nonoverlapping windows.
Historical diff estimates do not count toward the suggested 100 complete shadow runs per platform.
Investigate missed failures before changing which checks run. Unmapped paths retain the full platform.
Run local UI tests when editing scripts the app calls.

Run `make perf` for synthetic timings, operation counts and memory checks. See the [performance scorecard](docs/performance.md) for fixtures, results and measurement limits. `make perf-gate` fails when a change makes the key ones do more work, and `make fuzz-smoke` runs concurrent writers against the shared state files. CI runs both on pull requests and holds the Swift tests to a coverage floor (`make coverage-swift`).

See [workspace parity checks](docs/HARNESS_PARITY.md) for the offline harness matrix and opt-in local, SSH and connector smoke tests.

`make test` runs all of these plus a Swift typecheck; `make help` lists the other targets (build, report, sync, dev-status).

```bash
make lint      # ruff, static safety checks, tokens, icons, JS lint, shellcheck
make test-py   # all Python script and pytest suites
make test-js   # Playwright Chromium UI & security tests
make typecheck # Python mypy ratchet + Swift typecheck
make check-fast    # fast inner-loop checks: diff-scoped lint/mypy + affected Python and page tests
make test-affected # incremental Python and page tests affected by changes since main (pass BASE=<ref> to override)
python3 scripts/run_py_tests.py --changed  # only the test files your diff changes or is named after, 4 minutes at most
```

## Contributing & license

Greenlight is early and moves fast. See [CONTRIBUTING.md](CONTRIBUTING.md), and report security problems privately per [SECURITY.md](SECURITY.md). MIT licensed, see [LICENSE](LICENSE).
