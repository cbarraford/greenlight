---
name: greenlight-pane
description: Control Greenlight Basement terminal panes directly from a coding agent. Split side-panes for dev servers or test runners, run commands with --wait, capture scrollback, wait on sibling panes, and report live OSC 7501 status.
---

# Basement Pane Control (`greenlight.py pane`)

When running inside a Greenlight Basement pane, your shell has `GREENLIGHT_SESSION` and `GREENLIGHT_TMUX_SOCKET` set. Use `greenlight.py pane` (always pass `--json` **before** `--` when parsing output) to run dev servers, watchers, or tests visibly beside you instead of hiding them in background subshells.

## Common Commands

```sh
gl_pane() { python3 "${GREENLIGHT_CODE:-$HOME/.claude/skills/greenlight}/scripts/greenlight.py" pane "$@"; }

# List all panes in the current workspace (marks your own session with current=true)
gl_pane ls --workspace "$PWD" --json

# Open a visible split pane beside you running a dev server
gl_pane split --direction right --json -- npm run dev

# Run a test suite in a split pane and wait for it to finish (returns exit_code + output)
gl_pane run --direction down --wait --timeout 180 --json -- make test

# Send input to a sibling pane
gl_pane send <session_or_pane_id> --text "rs" --enter --json

# Press keys in a sibling pane (tmux key names)
gl_pane key <session_or_pane_id> Down Enter --json

# Read unwrapped scrollback from a sibling pane
gl_pane capture <session_or_pane_id> --lines 300 --unwrap --json

# Wait for a sibling pane to finish or match a log line
gl_pane wait <session_or_pane_id> --for pattern --pattern "listening on" --timeout 30 --json

# Report explicit OSC 7501 status to the Basement sidebar and notifications
gl_pane status --state working --app claude
gl_pane status --state blocked --kind question --app claude --msg "Need API key to continue"
gl_pane status --state done --app claude --msg "Tests passing"
```

## Chief only

`pane app …` (list, show, open, split, close and rename tabs on the user's screen) and `pane on HOST …` (terminals on another host) go through the Mac app and work only inside a Chief reply. From any other agent they fail.

## Guidelines

- Prefer `split` / `run` over hidden `&` background processes for dev servers and test runners so the user can inspect logs live.
- Always put `--json`, `--wait`, `--direction`, and `--timeout` **before** `--` so they are not passed to the spawned command.
- Use `capture --unwrap` when reading wrapped stack traces or long URLs.
