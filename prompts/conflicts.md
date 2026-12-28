Fix the merge conflicts on {mr} ({url}), {branch} → {target}. Follow this repo's rules for agents. Don't push, post, resolve or retry anything until I say so.

Repo standing rules:
{rules}

1. git fetch; make sure {branch} is checked out with a clean tree and its HEAD contains {sha} (`git merge-base --is-ancestor {sha} HEAD`). If the tree is clean and HEAD is strictly behind {sha} (`git merge-base --is-ancestor HEAD {sha}`), fast-forward first (`git merge --ff-only {sha}`) and continue. Commits on top of {sha} are earlier unpushed work: keep them, and carry them through the steps below. Stop and tell me only if the tree isn't clean or HEAD has diverged from {sha}.

2. Merge origin/{target}. Rebase onto it instead if this repo's rules say so, it keeps a linear history, or the branch is in a stack.

3. For each conflict, read both sides and the {target} commits that touched it (git log origin/{target} -- <file>). Keep both intents. If they can't both hold, ask me with the AskUserQuestion tool (agy: ask_question; in plain text, ending your last message on the question, if you have neither) and follow my answer; don't pick one.

4. Generated files and lockfiles: regenerate them, don't hand-merge (for iOS repos with `project.yml` or `Project.swift`, regenerate `.xcodeproj` with `ios.py bootstrap --force` instead of hand-merging `project.pbxproj`).

5. Build, run the targeted tests for what the conflicts touched (in parallel with lint/checks when independent), and self-review your conflict resolution diff before pushing. Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn): build every test rig, scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` (for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).

6. Show me each resolution: the file, what each side wanted, what you kept.

When I say so: run `python3 {scripts_dir}/greenlight.py scan --workspace .`, then `python3 {scripts_dir}/audit.py gate push --execute` from the clean worktree (after a rebase, add `--force-with-lease`). The gate pushes the audited commit; do not run a separate git push. If someone pushed to {branch} since {sha}, stop and tell me instead. Once pushed, stop and exit cleanly — do not poll or sleep waiting for CI or review bots.
