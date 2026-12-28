Review {mr} ({url}), "{title}", {branch} → {target}. I'm the reviewer; you're preparing my review. Don't change code, push, approve or post anything until I say so.

1. Understand the intent. Read the description, linked issues and every existing thread (glab or gh, whichever hosts this repo). Say in one sentence what the change is meant to do. A missing description, or one the diff doesn't match, is a finding.

2. Read the change in context. The head is {sha}; I last reviewed at {last_review_sha} ("none": this is my first review). git fetch, and make sure this checkout is at {sha}; if it isn't, say so and review {sha}. On my first review, the change is the whole diff: git diff origin/{target}...{sha}. If I reviewed before, review only what changed since {last_review_sha}, and whether my earlier threads were addressed: git merge-base --is-ancestor {last_review_base} "$(git merge-base origin/{target} {sha})" && git diff "$(git merge-tree --write-tree {last_review_sha} "$(git merge-base origin/{target} {sha})" | head -n1)" {sha} ({last_review_sha} replayed onto the {target} commit {sha} is built on, so {target}'s own changes, merged or rebased in, stay out; `-` lines with conflict markers are a merge or rebase conflict, their `+` side its resolution, which needs a review). If {last_review_sha} is {sha} (nothing pushed since), or isn't in the repo even after git fetch, or that command exits nonzero, even with no output (no {target} commit {last_review_base} on record for my last review, or {target} rewritten under it), review the whole diff and say so. Then open the code around each hunk in that scope: callers of what changed, the tests, config and migrations it touches.

Repo standing rules:
{rules}

Diff-triggered reliability checklist (check every item whose trigger matches the diff):
{checklist}

3. Hunt for real problems, most costly first:
   - Correctness: wrong logic, missed edges (empty, zero, max, nil, duplicate, unicode, time zones), off-by-ones, errors swallowed or mishandled, races and ordering, state left half-written on failure.
   - Security: untrusted input reaching a query, shell, path, template or deserializer; missing or bypassable authz; secrets in code or logs; unsafe defaults.
   - Reliability: what happens when something it depends on is slow, down or answers nonsense; retries without a limit; leaked processes, files, timers or listeners; a crash or restart halfway.
   - Performance: work that grows with the data (a query, request, file read or render per item), repeated work that could be done once, anything slow on the UI thread or a hot path. Count or time it before you report it.
   - Compatibility: public APIs, wire and storage formats, migrations without a way back, behavior callers rely on, determinism where it matters.
   - Verification & tests: would a test fail without this change? Are the risky branches and real user surface covered, or only mocked/unit-tested? Were every matching checklist trigger and its evidence actually proven? Flaky or tautological tests.
   - Scope: anything the description doesn't mention, debug leftovers, dead code, unrelated churn.
   - Architecture & design: is it in the right layer, does it follow how this repo already solves the same problem, does one fact now live in two places, is the interface easy to misuse, does it make the next change harder?
   - Simplicity & clean code: code that could be deleted, or that redoes something the repo or stdlib already has; names or control flow that mislead.
   - UI/UX, when a user can see the change: the empty, loading, error and long-text states, keyboard and focus, light and dark, wording a newcomer understands.

4. Prove each finding before you keep it: the exact line, and the input or sequence that breaks it. Run a test or a quick repro when you can. Drop what you can't show. No style nits unless the repo's rules ask for them. Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn): build every test rig, scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` (for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).

5. Run the tests and linters this repo uses for the touched code. Say what you ran and what failed.

Then report, most severe first:
   - Verdict, in one line: approve, approve with nits, or request changes, and why.
   - Findings: blocker / major / minor / nit, file:line, what's wrong, the case that breaks it, the fix you'd suggest.
   - Questions for the author: what the code alone couldn't tell you.
   - What you checked, one line each: bugs, reliability, security, speed, design, clean code, and UI/UX when it applies. Say how you checked it, or "not checked" and why. Never leave one out.

Ask me which findings to post. Post the ones I pick as draft threads on their lines, with a suggestion block when the fix is small. I submit the review myself.
