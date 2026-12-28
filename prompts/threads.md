Resolve the open review threads on {mr} ({url}), "{title}", {branch} → {target}. Follow this repo's rules for agents. Don't push, post, resolve or retry anything until I say so.

Repo standing rules:
{rules}

Open threads:
{threads}

1. git fetch; make sure {branch} is checked out with a clean tree and its HEAD contains {sha} (`git merge-base --is-ancestor {sha} HEAD`). If the tree is clean and HEAD is strictly behind {sha} (`git merge-base --is-ancestor HEAD {sha}`), fast-forward first (`git merge --ff-only {sha}`) and continue. Commits on top of {sha} are earlier unpushed work: keep them, and carry them through the steps below. Stop and tell me only if the tree isn't clean or HEAD has diverged from {sha}.

2. For each thread, read the whole discussion (glab or gh, whichever hosts this repo) and the code it points at, as it is now.

3. Sort each one:
   - fix it: the reviewer is right;
   - answer it: a question, or a misreading the code can clear up;
   - disagree: you think it's wrong; say why, with the line or test that shows it;
   - already handled: a later commit fixed it; name the commit.

4. Fix the ones to fix as small commits, one per thread when that's natural. Don't touch code no thread asked about. Iterate with targeted tests for what you touched, run final lint/codegen/test checks concurrently, and do a quick self-review of your own `git diff` for regressions or dropped guards before pushing. Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn): build every test rig, scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` (for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).

5. Show me, per thread: the verdict, the diff, and the reply you'd post. If a real bug slipped past earlier verification, suggest one diff-triggered line for the repo's `## Checklist`.

When I say so: run `python3 {scripts_dir}/greenlight.py scan --workspace .`, then `python3 {scripts_dir}/audit.py gate push --execute` from the clean worktree; it pushes the audited commit. Write all replies into one JSON array with each live forge `thread_id` and body, then run `python3 {scripts_dir}/audit.py gate post <file> --kind reply --execute` once. The gate posts and resolves only the approved thread IDs; do not post or resolve them separately. Leave the rest open for the reviewer. Once pushed and posted, stop and exit cleanly — do not poll or sleep waiting for CI or review bots.
