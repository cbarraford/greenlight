Fix the failed pipeline on {mr} ({url}), {branch} at {sha}: {pipeline_url}. Follow this repo's rules for agents. Don't push, post, resolve or retry anything until I say so.

Repo standing rules:
{rules}

Failed jobs:
{failed_jobs}

What greenlight already knows about these failures (signature, infra vs test, verified flakes, outages across branches; "none" when it hasn't classified them):
{ci_notes}

1. git fetch; make sure {branch} is checked out with a clean tree and its HEAD contains {sha} (`git merge-base --is-ancestor {sha} HEAD`). If the tree is clean and HEAD is strictly behind {sha} (`git merge-base --is-ancestor HEAD {sha}`), fast-forward first (`git merge --ff-only {sha}`) and continue. Commits on top of {sha} are earlier unpushed work: keep them, and carry them through the steps below. Stop and tell me only if the tree isn't clean or HEAD has diverged from {sha}.

2. Read each failed job's log (glab ci trace, or gh run view --log-failed). Find the first real error, not the last line.

3. Say which it is:
   - real: this change broke it;
   - flaky or infra: a timeout, a runner, a network pull; say what in the log shows it;
   - already broken on {target}: check the latest {target} pipeline.

4. Real: reproduce it locally with the job's own targeted command, then fix the cause. Don't skip or loosen tests, widen timeouts, or hide it behind a retry. Run final lint/test checks concurrently and review your own `git diff` locally for regressions before pushing. Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn): build every test rig, scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` (for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).

5. Show me the cause in one line, the diff, and what you ran to prove it passes. If this failure exposed a class of bug that local verification missed, suggest one diff-triggered line for the repo's `## Checklist`.

When I say so: run `python3 {scripts_dir}/greenlight.py scan --workspace .`, then `python3 {scripts_dir}/audit.py gate push --execute` from the clean worktree. The gate pushes the audited commit; do not run a separate git push. Retry a flaky job only when I say so. If {target} is broken too, say so and stop. Once pushed, stop and exit cleanly — do not poll or sleep waiting for the new pipeline.
