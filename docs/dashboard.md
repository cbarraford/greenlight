# How a refresh reaches the app

Center and the Basement sidebar need the same view of the live workspaces. They
can show different rows. Center follows the workspaces with goals, while the
sidebar includes main checkouts and can show an agent's live state separately
from a question held by the scan.

## One refresh

1. `dash._frame(True)` creates a `DisplayFrame` and requests a native display
   listing. `ade_basement` reads branches from Git's NUL-delimited worktree list
   once per repository. Unrecognized output, stale paths and nonstandard
   checkouts fall back to the individual Git queries. The listing carries the
   observed tmux panes so session ownership and pane states use the same input.
   A pane at a verified checkout reuses that listing. Other working directories
   still go through Git to discover nested and unsaved repositories.
2. `snapshot` and `trees_payload` share the scan, default branches, repository
   lookups, lifecycle checklists, settings and file reads. Each gets private
   copies of mutable scan rows. `dashboard_rows` applies the agent overlays,
   placement and advice. A detail lookup keeps the fleet for resolving names
   and nested directories and builds only rows matching the requested name.
3. `ws_state.CardSnapshot` shares card contents and missing-file results for this
   refresh. Each view assigns keys across its own rows and decodes private
   copies. A bounded directory listing avoids probing every possible key in a
   large batch. An unreadable or oversized directory falls back to direct
   lookups. The next frame checks again, including after a miss.
4. `dashboard_thumbs` resolves previews under the verification directory,
   limits file size and caches up to 128 encodings. A file replacement or a
   change of label, type or content changes the preview identity. Only the
   identity contributes to the board revision.

## Checkouts that aren't workspaces

A harness that runs a swarm can give each worker its own Git worktree. These
are temporary, belong to the harness and have no goal, so no listing includes
them: not Center, the sidebar, the scan, dispatch or cleanup.
`ade_basement.agent_worktree` recognizes them by the folder the harness uses:

- Claude Code: `<repo>/.claude/worktrees/`
- Antigravity (`agy`), for `/swarm` workers and subagents:
  `worktrees/<conversation id>/` in its data folder (`AGY_HOME`, by default
  `~/.gemini/antigravity-cli`), and in older versions
  `brain/<conversation id>/.system_generated/worktrees/`

A folder or branch name alone never hides a checkout. The workspace that
started the swarm stays listed, and its agent's state covers the workers.
There is no toggle: `git worktree list` in the repository shows the hidden
ones. Removing them is the harness's job, so Greenlight's cleanup never does;
`agy` keeps some until their conversation is deleted. If an open PR's branch
is checked out in one, `adopt` says where when it can't make a workspace for
that PR.

## Delivery and recovery

Each host has its own stream. `dashboard_stream` sends an initial full snapshot,
then a delta for a changed board or sidebar, or a heartbeat for clocks, usage,
host metrics and pane events. A board revision includes a stream identifier so
a restart cannot look like the previous process's first revision.

`DashStreamState` in `HostRouting.swift` checks the sequence and base before
applying a delta. The sender and receiver track the 200 most recently used
preview sets in row order. The sender can omit bytes for a set already available
at that point in the frame. A sequence gap or missing preview requests a full
resync. A rejected frame leaves the last valid snapshot and preview cache intact.

At launch the app gives the combined stream one second to supply each host's
first listing. A missing listing falls back to a separate fetch. Explicit
workspace actions still request current state immediately.

| When | What the app does |
| --- | --- |
| A page becomes ready | Replay the full current board and active page builds. |
| The board changes | Update workspace routing, watch state, activity and background work candidates. |
| Only the sidebar changes | Apply the sidebar update and send compact metadata to Center. |
| A heartbeat arrives | Advance clocks, meters and pending actions. Recheck queue capacity and retry times. |
| A question or local edit arrives | Rebuild the affected board view. Keep the previous authoritative rows so an optimistic edit cannot confirm itself. |

The list keeps a keyboard target for every matching workspace. Above 80 rows it
builds detailed contents near the viewport, on focus and immediately for rows
that require attention. Filtering can reuse rows from the current snapshot.
The search index is invalidated when the rows or their question overlays change.
The toolbar and drop target share one Full send selection per render. When
nothing is running, the target appears only during a drag and the list skips
the layout check for space below the last row.

The sidebar footer and the empty workspace list use the same scan status. An
empty list with a failed scan offers Retry. An older snapshot cannot clear a
failed retry. A newer scan or a newer scan failure replaces it, including on
an update that keeps the same workspace revision.

An open tab remembers if a listing has included its workspace. A partial
listing can confirm a path, but only a complete listing can close an idle
tab whose workspace disappeared. A sibling opened during an outage shares
that history. Once the workspace is absent and its last tab closes, a new
session at the same path starts with no history. The saved layout keeps
the listing flag separate from what this run knows about an agent session.

## Actions and approvals

The fast listing can omit per-checkout forge identity. Keep it on the display
path. A scan, dispatch or action uses a fresh listing with effective Git
configuration. `greenlight` evaluates the lifecycle and merge policy.
`orchestrate` rechecks workspace identity, linked peers and live forge state
before acting. Trust, permission and approval decisions stay with those paths.

## Chief's board context

Chief reserves a turn before preparing its board and files. A window's list
of allowed workspaces controls which cards can enter the conversation.
Short boards go through whole. On a long board, `chat.focus` keeps the first
six rows, then prioritizes workspace names in the message, relevant cards,
matching request numbers and mentions in other rows. It presents the selected
rows in their original order. A user who chooses the whole board bypasses
this filtering.

`board_note` tracks the rows the session has seen. It reports changes to
previously shown workspaces even when they drop out of the current selection.
A head change gets its own notice even when the display text stays the same.
A change in window scope resets the remembered board and card context.

Each provider attempt has its own result. `chat._commit_turn` checks ownership
before saving the result. This keeps slow provider calls outside the
conversation lock and prevents late replies from writing into a replacement
conversation.

See the [performance scorecard](performance.md) for measurements. Regression
tests cover the shared reads in `test_dash_scale.py`, wire format in
`test_dashboard_stream.py` and `PerfTests.swift`, and list behavior in
`test_list_perf.cjs` and `test_web_perf.cjs`.
