# A day with Greenlight

Nine modeled workdays on [`0de4e0b9`](https://github.com/cbarraford/greenlight/commit/0de4e0b977a4ec3b254c86de01a533a7113cad44), from first open through interruption, re-entry, and handoff. The [workflow audit](workflow-audit.md) covers capability and correctness. This pass asks how quickly a developer can get back to the right place, tell what Greenlight is doing, and take the next action.

Each schedule describes what the developer wants to do. The **First change** after each schedule is a proposal. The [evidence and limits](#evidence-and-limits) separate measured results from those scenarios.

**Start with switching and resuming work.** In both Chromium and WebKit, a request for a known local workspace waited about five seconds because another host was still loading. Selecting a second workspace during the wait worked immediately, then the old request took focus back. A warm terminal bridge was already fast in the diagnostic sample. Making host waits local to the requested workspace and respecting the latest navigation would remove a delay developers can hit repeatedly in one day.

## 1. iOS developer · SwiftUI and Xcode

- **09:00 — Pick up yesterday’s feature.** Open its Xcode checkout and the iPhone simulator. Use another worktree for a regression. Greenlight already gives each worktree its own simulator and DerivedData. App Preview shows the selected defaults, while the CLI takes the explicit scheme and device.
- **10:30 — Iterate on the empty state.** Change the view, build and run, change appearance, and capture the result. The developer needs to see which scheme, device, and app the drawer is about to use. They also need to distinguish an app that is running from a build or capture still in progress.
- **12:45 — Pause for a crash report.** Open the bug from the queue and start the other simulator. On return, restore the feature’s existing simulator and route where possible. Avoid booting a new session when a usable one already exists.
- **15:00 — Ask another agent to verify.** Pass the changed screen, test plan, and light/dark captures with the head they came from. The verifier can pick up the test context without reconstructing it from a chat transcript.
- **17:15 — Leave one run active.** Stop the regression simulator and keep the feature ready for tomorrow. The workspace should show which simulator is still running and which captures need refreshing.

**First change.** Put the effective scheme, device, and build state in App Preview. Remember the last explicit target per workspace and show whether Run will reuse a running app or build again. Resolve the app product before making the action easier to repeat. [App Preview](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/dash.py#L1494) · [iOS commands](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/ios.py#L1901)

## 2. macOS app developer · SwiftUI/AppKit and a test Mac

- **08:45 — Start beside the stable build.** Open a feature worktree and run its isolated app with its own identity and preferences. Keep working in the editor while the test app opens in the background.
- **10:15 — Check a menu and a keyboard shortcut.** Run the quick local checks first. Send the native interaction to the configured test Mac. Greenlight has separate Apple launch and try-out paths. The active host and whether the check is queued or running matter more here than a generic spinner.
- **12:30 — Switch to a release fix.** Open the other worktree while the first run continues. When the test Mac finishes, the notification should open the run and its result. The current editor or terminal focus should stay put until the developer chooses to switch.
- **15:30 — Compare evidence.** Open the actual window capture and test log beside the diff. Label the result with the app identity, test host, and revision so the developer can tell whether the release fix was exercised.
- **17:00 — Stop only the test build.** Close the isolated app, keep the stable one running, and leave the failed test and log accessible for tomorrow.

**First change.** In App Preview, show the last run, its host, and its log immediately. Add a progress line for build, launch, queued verification, or capture. Keep Stop scoped to the identified app or run. [macOS run](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/macos_app.py#L546) · [try-out execution](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/tryout.py#L893)

## 3. Frontend developer · Vite or Next.js, with parallel UI branches

- **09:00 — Open two previews.** Resume the feature server and start a second worktree for a design fix. Greenlight already knows per-worktree ports and can open some detected services through SSH. A developer should be able to choose the right preview by workspace and route from the palette.
- **10:00 — Edit in the browser loop.** Return to the same route after each edit and use the dev server’s hot reload. Run the full screenshot matrix when verifying the change. The two actions should be easy to distinguish in the workspace UI.
- **12:30 — Review another branch.** Switch to its terminal and open its preview without losing the feature URL. The UI forwards to the same local port. If it’s busy, the developer needs a way to choose another port and see the resulting URL.
- **15:30 — Capture the changed states.** Run the mobile/desktop and light/dark checks in the background. Surface the first failing route and provide a link to the log and screenshots so the developer can repeat that route first.
- **17:00 — Close the finished preview.** Stop the design-fix service from its workspace and explicitly keep the feature preview if it will be used tomorrow.

**First change.** Add **Open preview** and **Verify routes** to the existing workspace actions, backed by the web workbench. Show the last route and reuse a proven healthy server. Fix evidence ownership before surfacing a green result. [Web startup and readiness](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/web_env.py#L568) · [browser capture](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/web_env.py#L802) · [verification issue #535](https://github.com/cbarraford/greenlight/issues/535)

## 4. Backend developer · Go, Compose, and a local database

- **08:45 — Bring up the working stack.** Check whether the API, database, and worker from yesterday are up. Greenlight can start the Compose project in its own worktree, but the Basement’s process-based port discovery missed the actual Compose endpoint in the audit.
- **10:30 — Run the migration and targeted tests.** Use the workspace database and run the affected package’s test. Show the target and endpoint beside the named command. A bad connection should link directly to the service log or test output.
- **13:00 — Break off to reproduce a CI failure.** Start a second worktree with its own project name and ports. Keep the first test running. When the second checkout is ready, go directly to the failed check rather than opening the board, finding its card, and searching general output.
- **15:45 — Re-run the failing check.** Show what actually ran at the new head, with cached, skipped, and missing prerequisites visible. Send the result and relevant log excerpt to the agent fixing CI.
- **17:30 — Free resources.** Stop the reproduction stack, leave the feature database running if selected, and see the final status for each.

**First change.** Show managed Compose endpoints and named checks together in the existing workspace card. An action opens the service or runs the selected check, and its latest result links back to the original pane. [Workspace info](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/dash.py#L1307) · [Local Checks](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/local_gates.py#L536)

## 5. Full-stack maintainer · pnpm monorepo and stacked PRs

- **09:00 — Reopen the right package.** Enter the child workspace at the last app folder and attach to its running agent. A new tab or split already inherits the active pane’s folder. Keep that context when jumping in from Center or opening an editor after the terminal was closed.
- **10:15 — Make a change that touches shared code.** Run the app and its API checks through named profiles. Show why checks were selected for the shared change and show any that require another host.
- **12:45 — Switch to the parent change.** Review the schema and answer its reviewer, then go back to the child’s exact diff file and place. Use the actual PR target for branch comparison, with a visible base label.
- **15:45 — Land the parent and watch the child.** Greenlight already tracks stack order and retarget/rebase. Show the next dependency inline, who owns the rebase, and which previously green checks need rerunning on the new head.
- **17:15 — Hand off the remaining child.** Leave the relevant package, current comparison base, failed gate, and next action accessible without searching chat.

**First change.** Remember package folder and active destination on re-entry. Combine that with the actual PR comparison base and a visible parent link. Use the same project run profiles from the palette, workbench, and try-out. [Terminal re-entry](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/app/terminal.html#L3002) · [branch comparison](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/dash.py#L1767) · [workspace profiles issue #536](https://github.com/cbarraford/greenlight/issues/536)

## 6. Data scientist · Notebooks and a remote compute box

- **08:30 — Resume an experiment.** Open the previous worktree and the existing notebook session on the compute host. The registered Git checkout can appear in the Basement without a forge, but it currently has no tracked goal lifecycle in Center.
- **10:15 — Launch a comparison run.** Record the workspace, snapshot, selected environment, and a local link to metrics. The notebook or job runner owns compute. Greenlight can use its existing pane and host support to take the developer back to the right process.
- **12:30 — Lose the network briefly.** Show the last observed run state and when it was observed. Reconnect to the existing session when it comes back. An unreachable host needs to stay distinct from a failed experiment. Local navigation should remain available throughout.
- **15:30 — Compare two runs.** Open the two result links, add a short conclusion to the goal, and share a summary if requested. The file or dataset stays under the developer’s control.
- **17:30 — Leave the long run overnight.** Confirm it is still running on the remote host, with an explicit choice to detach or stop. Reopen it by workspace tomorrow, with results and the last question in place.

**First change.** Make local goals visible across hosts and add a small **Open last result** link. Clearly distinguish **Detach** and **Stop** for managed sessions. Closing a terminal pane currently preserves some agent sessions, while ordinary shell sessions can end. [Local-workspace scan](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/greenlight.py#L3834) · [pane close behavior](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/app/terminal.html#L1435)

## 7. Platform or release engineer · Terraform and a multi-repo release

- **08:30 — Read the release state.** Open the campaign and find which environment and upstream repo block each member. Keep staging and production context visible when cycling through workspace decisions.
- **10:00 — Validate and create a plan.** Run a trusted named action on the intended runner. Show which target it is planning against, its status, and the summary when done. Greenlight’s existing local gates and sign-off stages cover pieces of this flow.
- **12:15 — Pick up a separate infrastructure alert.** Switch to the incident workspace and leave the plan running. On return, open the saved plan and see whether the source revision or target environment changed.
- **15:00 — Approve in dependency order.** Review the plan, then use the existing explicit sign-off for the appropriate revision and target. Keep planning and apply as separate actions with independent state.
- **17:00 — Leave a handoff.** Record what landed, which plans are still valid, and who owns the remaining sign-offs. The next person should get directly to the blocking plan.

**First change.** Show the environment and exact plan result on the existing action and sign-off surfaces. Keep ordinary plan requests responsive while the tool runs elsewhere. [Lifecycle steps and sign-offs](../lifecycles/default.md) · [campaign dependencies](../scripts/campaigns.py)

## 8. Open-source maintainer · GitHub forks and an existing editor

- **09:15 — Triage and adopt a review.** Scan the queue, open a fork PR, and see the PR’s target and head before adopting. If another tool already has an active checkout, offer to open that editor or terminal. Greenlight already detects supported external agents and keeps off their worktrees.
- **10:00 — Read and draft.** Open the relevant file in the target-scoped diff. Use Greenlight’s line notes for agent feedback and keep human review drafts available until the maintainer chooses to send them to the appropriate recipient.
- **12:00 — Pause to handle a regression.** Switch to a different repository. Return to the previous review at the same file and position, with viewed files and unsent notes recoverable.
- **15:30 — A contributor pushes a new head.** Show which files changed since the last reading and flag drafts on changed lines. Encourage checking that anchor before sending anything.
- **17:15 — Hand off remaining reviews.** Leave the current owner and next action visible, while the existing checkout or editor remains available to resume.

**First change.** Give the review a reliable return point and label note destinations explicitly. Reuse the current diff and draft state, and key durable position by workspace, head, and base. [Diff workbench tests](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/tests/test_workbench.cjs#L81) · [external session detection](../scripts/external.py)

## 9. Team lead · GitLab queue and several agents

- **08:45 — Scan what needs a person.** Open the Decision Queue and focus on the current project. Greenlight already groups questions, drift, approvals, and merge decisions. Leave room for a quick explanation of the consequence beside each action.
- **10:30 — Dispatch routine work.** Hand suitable work to Full send and keep the normal human gates on high-risk work. Show acknowledgment and the next owner immediately. Chief’s explanation can arrive as a follow-up.
- **12:30 — Answer two independent agents.** Resolve one and keep the other selected. If a reply fails, preserve the draft and move focus only when the user chooses to advance or the acknowledged item is gone.
- **15:15 — Review a blocked batch.** Follow a CI failure, a reviewer request, and a dependency hold without reloading the whole board. When switching to a workspace, carry the exact decision and give a return path to the queue.
- **17:30 — Decide what runs overnight.** Review parked, snoozed, waiting, and delegated work. Leave a short handoff showing what still needs a human tomorrow and what advances on its own.

**First change.** Keep the Decision Queue’s item, draft, and project filter across a workspace round trip. Offer a short board readout from known state first, with asynchronous Chief analysis when requested. Keep explicit approval prompts for consequential actions. [Queue tests](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/tests/test_queue.cjs#L75) · [Full send rules](../SKILL.md#full-send)

## What to build first

| Order | Change | Test of done |
| --- | --- | --- |
| 1 | **Fix delayed handoffs.** Gate an open on the requested host’s known routing and session state. Ignore an older navigation once the user makes a newer one. Reuse the current palette, recent tabs, and floor handoff. | With an unrelated host delayed for 8 seconds, a known local workspace begins opening without that wait. Selecting another workspace wins even after both replies arrive. Missing or stale target data still gets a safe, visible recovery path. |
| 2 | **Show the next action before enriching the page.** The page shell already opens from the snapshot and requests facts before model layout. Keep current workflow actions and state usable during refresh. Use a deterministic action where the lifecycle and permissions already determine it. Show Chief’s generated prompt or analysis when it arrives. | A 10-second delayed facts or model response leaves local navigation usable. The UI identifies the pending host or action immediately. Removing a stale approval or changing its target invalidates the old action. |
| 3 | **Make one run easy to start, resume, and inspect.** Build on the existing workspace card, palette, run profiles, panes, and evidence producers. Show the effective target, the job phase, and the latest result in the same place. Extend the web and Apple adapters first. | Do one local web and one remote Apple run. Switch away and back. Re-entry shows the same run, and the finished result opens directly. Repeated clicks attach to the in-flight run. Stop reaches only that run. |
| 4 | **Keep an active workspace familiar all day.** Save the last useful destination per workspace, including the relevant terminal, app route, review position, or decision. Add local lifecycle and repo-scoped profiles through #536. | Complete the interrupted day cuts for a no-origin workspace, a nested pnpm app, and a stacked review. Each resumes from the prior context with the correct host and revision. |
| 5 | **Reduce background board work after profiling.** Trace full merge, serialization, and WebView update separately. A heartbeat already short-circuits rendering in the page. Swift still republishes the snapshot on a heartbeat. Measure whether a smaller freshness update reduces native main-thread work, and measure the render cost of a real row change before optimizing it. | Replay a 120-workspace two-host board while typing and switching focus. Track time to acknowledge an input and to publish changed state. An idle heartbeat should avoid rebuilding the board and must still update freshness and usage. |

Proposed responsiveness targets are a local acknowledgment within 100 ms at p95, useful cached context within 500 ms, and a progress or offline state within 1 second when a dependency is slow. Measure action-to-acknowledgment separately from action-to-usable and action-to-complete. For Xcode, CI, and model calls, track phase time and time between updates. Use elapsed time, action kind, counts, and result enums in diagnostics. [Greenlight design principles](../brand/DESIGN.md#principles)

## Evidence and limits

- **Confirmed navigation bug.** The terminal fixture supplied two known local workspaces and marked another host pending. A Center-to-Basement open for the first workspace waited. A later Basement selection of the second took focus immediately. The first request reached the app bridge at **5.02 s in Chromium and 5.03 s in WebKit** and took focus back. These timings stop at the bridge request. [Terminal handoff and five-second fallback](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/app/terminal.html#L3021)
- **Board rendering.** The list view opened the workspace page shell in **15 ms or less** in both engines with 120 synthetic workspaces. A changed-row snapshot at that size took **21 ms median in Chromium and 71 ms in WebKit**, with a 104 ms WebKit maximum across nine samples. Identical revisions took at most 1 ms. These are synchronous page measurements including a layout read, with a stubbed app bridge. They exclude native serialization, paint, network, and model calls. [Web performance harness](../tests/test_web_perf.cjs)
- **Installed diagnostic sample.** In a 24-hour sample, `dash.trees` app RPC exits were **9.30 s p95** across 42 calls. The warm terminal bridge was **64 ms p95** across 13 spans. The median backend quick page reply was **0.47 s** across nine replies, while nine page requests that designed a layout took **13.29 s median**. Cached suggestions took **0.67 s median** across 43 calls, and 17 calls that asked a model took **7.71 s median**. These are different spans from one installation. They point to where to profile and do not add up to one user-facing latency. [Diagnostic fields](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/AGENTS.md#L35)
- **A real preview loop.** An isolated local HTTP service in tmux took **1.93 s** to start, **0.17 s** to reuse through Start, **4.71 s** to verify across four Chromium screenshots, and **0.15 s** to stop. This is a single small fixture. It supports separating Open from Verify, and leaves real frontend startup and build performance to app-specific tests. [Web workbench](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/scripts/web_env.py#L568)
- **Checks run for this pass.** 126 targeted Python tests passed. The performance, queue, and keyboard suites passed 33 tests in each browser engine. Three additional Chromium tests confirmed that the hover-card action waits for an uncached suggestion, stays usable with a current cached suggestion, and declines to send a stale one. Lint and diff checks passed. The day narratives are modeled and use prior workflow results where useful. This pass did not include interviews, live forge changes, native GUI latency recording, or notebook/GPU runs. [Hover action tests](https://github.com/cbarraford/greenlight/blob/0de4e0b977a4ec3b254c86de01a533a7113cad44/tests/test_dashboard.cjs#L103)
