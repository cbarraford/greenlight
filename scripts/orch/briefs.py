"""Brief and prompt construction for orchestrator dispatches and summary formatting.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Runtime
dependencies are passed in via parameters or a facade object.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from .context import FIX_KIND

BRIEF = """/goal {goal}

Workspace {name} ({project}). Follow the lifecycle in {lifecycle} end to end: carry the goal through every agent step in it{custom_hint}.
Next step: {step}: {action}
MR: {url}{extra}

Rules for this task:
{rules}{repo_rules}"""

# what a Full send worker still stops for (the brief, a handed-on question and the Stop hook all name the same list)
FULL_SEND_STOPS = (
    "something irreversible, something that costs money, a security or data-loss finding, what the lifecycle says to "
    "ask me (a review round past its limit), or when a wrong guess would waste the whole task"
)

FULL_SEND_RULE = (
    "- Full send is on. Don't ask questions: pick the most sensible default, keep going, and list each choice under "
    '"Decisions I made" in the PR description (in your last message if you can\'t edit it). Stop only for '
    f"{FULL_SEND_STOPS}: then ask me with the AskUserQuestion tool (agy: ask_question; 2-4 options, your "
    "recommendation first) and act on my answer; only an agent with neither tool asks in plain text, ending its last "
    "message on the question. Greenlight dispatches the next lifecycle step (starting a verifier, the next review "
    "round, the step's label), so finish yours and end your turn;"
)

# YOLO mode (scripts/yolo.py): nobody answers at all
YOLO_RULE = (
    "- Full send is on in YOLO mode: nobody will answer a question, so never ask one. Take the option that gets this PR "
    'merged soonest and list it under "Decisions I made" in the PR description (in your last message if you can\'t edit '
    "it). Fix in this PR only what it caused, what the goal fails without, or a security or data-loss risk. Another bug "
    'someone could really hit goes under "Follow-ups" there, not into the code; leave out nits, refactors and ideas. If going on '
    "would publish a secret, lose work or spend money, stop and say so in your last message. Greenlight dispatches the "
    "next lifecycle step (starting a verifier, the next review round, the step's label), so finish yours and end your turn;"
)

YOLO_VERIFIER_RULE = (
    "\nYOLO mode: you, not the builder, decide what this PR must fix. Record as a defect only what this PR caused, what its "
    "goal fails without, or a security or data-loss risk. Any other bug someone could really hit, and what still holds of the "
    "description's own Follow-ups, goes on the repo's Follow-ups issue with "
    '`python3 {script} later --workspace <this checkout> "<one line each>"`. Leave out nits, refactors and ideas, and don\'t fail the PR for any of it.'
)

LOST_STEP_QUESTION = (
    f" Full send is on: ask it again only for {FULL_SEND_STOPS}. Otherwise don't ask it again: pick the most sensible "
    "default, say which you picked, do only your own brief's part and end your turn; Greenlight dispatches the next "
    "lifecycle step."
)

TEST_RIG_SAFETY_RULE = (
    "Test-rig safety (mandatory, and pass this exact rule verbatim to any subagent you spawn): build every test rig, "
    "scratch repo, or temp worktree inside a fresh `mktemp -d` directory, and never run `rm -rf` on a variable-built "
    "path unless `set -u` (`set -o nounset`) is active and every variable in the path uses `${VAR:?}` "
    '(for example `set -euo pipefail; rm -rf "${TMPDIR_RIG:?}/sub"`).'
)


def with_test_rig_safety(text: str) -> str:
    """Append `TEST_RIG_SAFETY_RULE` once if `text` does not already carry the full canonical rule."""
    if not text or TEST_RIG_SAFETY_RULE in text:
        return text
    return f"{text.rstrip()}\n\n{TEST_RIG_SAFETY_RULE}"


NO_PUSH_LINES: tuple[tuple[str, str], ...] = (
    (
        "Don't push, post, resolve or retry anything until I say so.",
        "The note above says what you may push, post or resolve; nothing else until I say so.",
    ),
    (
        "When I say so: run",
        "Skip any step below the note above rules out (it wins over this paragraph): run",
    ),
)


def brief_rules(doc: dict[str, Any], full_send: bool = False, yolo: bool = False) -> str:
    """Build default brief rules from the repo's actual lifecycle stages."""
    keys = {s["key"] for s in doc.get("stages") or []}
    lines: list[str] = []
    if not keys or "threads" in keys:
        lines += [
            "- verify each review claim with a refuting subagent before acting on it;",
            "- fix it with a test, or reply inline with evidence, then batch all replies and resolutions in one "
            "`audit.py gate post <file> --kind reply --execute` call (always leave a comment);",
        ]
    if not keys or "ci_green" in keys:
        lines.append(
            "- iterate with targeted tests, then run final lint/codegen/test suites concurrently before pushing to get CI green;"
        )
    if not keys or "ready" in keys:
        lines.append("- keep drafts as drafts;")
    lines += [
        YOLO_RULE if full_send and yolo else FULL_SEND_RULE if full_send else
        "- if only I can answer something and you can't go on without it, ask me with the AskUserQuestion tool "
        "(agy: ask_question; 2-4 options, your recommendation first) and act on my answer; only an agent with "
        "neither tool asks in plain text, ending its last message on the question; don't guess;",
        "- review your own full `git diff` locally for regressions, dropped guards, or edge cases before running "
        "`audit.py gate push --execute`;",
        "- stay ephemeral: once your verified batch is pushed and replies are posted, stop and exit cleanly — "
        "never sit in `sleep`/`watch`/`poll` loops waiting for CI or review bots (Greenlight dispatches a fresh "
        "worker when new events arrive).",
        f"- {TEST_RIG_SAFETY_RULE}",
    ]
    return "\n".join(lines)


def lifecycle_ref(doc: dict[str, Any]) -> str:
    """The lifecycle file a brief names, noting any base-followed sections."""
    ref = str(doc.get("file") or "(no MR: free-form goal)")
    if parts := doc.get("follows_base"):
        names = [{"stages": "steps", "local_checks": "local checks"}.get(k, k) for k in parts]
        joined = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
        ref += f" (take its {joined} from {doc['base']['file']} instead: my copy follows that base there)"
    return ref


def custom_hint(doc: dict[str, Any], *, builtin_steps: Any) -> str:
    """List custom agent-owned lifecycle stages for the brief header."""
    custom = [
        s["key"]
        for s in doc.get("stages") or []
        if s["key"] not in builtin_steps and s.get("done") != "signoff" and (s.get("owner") or "agent") == "agent"
    ]
    if not custom:
        return ""
    return ", including " + ", ".join(f"`{k}`" for k in custom)


def pin_push(text: str, generation: str) -> str:
    """Pin `gate push --execute` calls in a brief to a specific full-send generation."""
    if not generation:
        return text
    return text.replace(
        "gate push --execute",
        "gate push --execute --full-send-generation " + shlex.quote(generation),
    )


def conflict_prompt(
    text: str,
    *,
    generation: str,
    target: str,
    sha: str,
    fullsend_script: Path,
    base_remote: str = "origin",
) -> str:
    """Rewrite a member's conflict-fix prompt to use `fullsend.py integrate`."""
    command = (
        f"python3 {shlex.quote(str(fullsend_script))} integrate "
        f"--full-send-generation {shlex.quote(generation)} --head {shlex.quote(sha)}"
    )
    text = text.replace("OK to git push --force-with-lease", "Use the audited push gate")
    for remote in dict.fromkeys((base_remote or "origin", "origin")):
        text = text.replace(
            f"Merge {remote}/{target}. Rebase onto it instead if this repo's rules say so, it keeps a linear history, or the branch is in a stack.",
            f"Run `{command}`.",
        )
    text = text.replace("gate push --execute --force-with-lease", "gate push --execute")
    br = base_remote or "origin"
    fetch_note = f"after running `git fetch --multiple origin {shlex.quote(br)}`" if br != "origin" else "after fetching"
    refetch_note = f"run `git fetch --multiple origin {shlex.quote(br)}`" if br != "origin" else "fetch"
    return (
        text
        + f"\nFor the integration step use only `{command}`, {fetch_note}. If it says the source or target changed, run "
        f"`python3 {shlex.quote(str(fullsend_script.with_name('greenlight.py')))} scan --workspace .`, {refetch_note} and run it once more. "
        "It merges the target when allowed, otherwise uses the managed rebase or stops. Respect stricter repository rules. "
        "On a merge conflict preserve both histories, resolve and commit the merge normally. Push it without force flags. "
        "Only for a managed rebase use fullsend.py rebase --continue, then add --force-with-lease --recorded-rebase "
        "to the push gate. Stop on a policy, audit or lease failure. Never discard local work or skip commits."
    )


def tryout_prebake_context(r: dict[str, Any]) -> str:
    """Pre-baked deterministic tryout evidence attached to a fresh verifier's brief."""
    pre = r.get("_tryout_prebake")
    if not isinstance(pre, dict):
        return ""
    sha = str(pre.get("sha") or (r.get("mr") or {}).get("sha") or "")[:12]
    lines = [f"Pre-baked try-out evidence (already executed for {sha or 'HEAD'}):"]
    if pre.get("bundle_path"):
        lines.append(f"- Bundle: {pre['bundle_path']}")
    lines.append(f"- Tier: {pre.get('tier') or 'auto'}, runner: {pre.get('runner') or 'local'}")
    gates = [g for g in (pre.get("gates") or ()) if isinstance(g, dict)]
    if gates:
        tags = []
        for g in gates:
            how = "reused CI" if g.get("reused_ci") else ("cached" if g.get("cached") else f"{g.get('secs', 0)}s")
            detail = str(g.get("detail") or "")
            passed = detail if detail.startswith("pass, ") else "pass"  # "pass, 2 left to CI": local_gates.outcome
            tags.append(f"{g.get('name')} ({passed if g.get('ok') else 'FAIL'}, {how})")
        lines.append(f"- Hard gates: {', '.join(tags)}")
    shots = [str(s) for s in (pre.get("screenshots") or ()) if s]
    if shots:
        lines.append(f"- Screenshots: {', '.join(shots[:10])}")
    unp = [str(u) for u in (pre.get("unproven") or ()) if u]
    if unp:
        lines.append(f"- Unproven gaps: {'; '.join(unp[:6])}")
    bp = pre.get("bundle_path") or "<bundle.json>"
    lines.append(
        "Skip re-running hard gates that already passed above; jump straight to driving the real user surface, "
        f"inspecting screenshots/edges, and recording the graded verdict with `--grade-file {bp}`."
    )
    return "\n".join(lines)


def verify_fix_extra(verify: dict[str, Any], *, push_rule: str = "") -> str:
    """Format verification defects, grade details, and builder fix instructions."""
    if verify.get("phase") != "fix":
        return ""
    extra = ""
    raw_g = verify.get("grade")
    g = raw_g if isinstance(raw_g, dict) else {}
    if isinstance(g.get("average"), int | float):
        extra += f"\nVerification grade: {g['average']:.2f}/5 ({g.get('reason') or 'below bar'})"
    for fg in (g.get("failed_gates") or [])[:10]:
        extra += f"\nFailed hard gate: {fg}"
    for bf in (g.get("below_floor") or [])[:5]:
        if isinstance(bf, dict) and bf.get("dim"):
            note = ((verify.get("scores") or {}).get(bf["dim"]) or {}).get("note") or ""
            extra += f"\nRubric dimension below floor: {bf['dim']}={bf.get('score')}/5" + (f" ({note})" if note else "")
    extra += "".join(f"\nVerification defect: {d}" for d in (verify.get("defects") or [])[:10])
    extra += "".join(f"\nCould not prove: {u}" for u in (verify.get("unproven") or [])[:10])
    if verify.get("evidence"):
        extra += f"\nVerification evidence: {verify['evidence']}"
    if verify.get("push"):
        extra += (
            f"\nPush those commits as they are; change no code.{push_rule} The gate refuses untracked files: "
            "move scratch files out of the worktree; if one looks like part of the change, leave it, stop and "
            "report it. Then stop: a fresh verifier checks the new head. Don't record a verdict yourself."
        )
    else:
        extra += "\nPush a fix as a new commit; a fresh verifier checks it. Don't record a verdict yourself."
    return extra


def publish_brief(
    r: dict[str, Any],
    *,
    head_sha: str,
    generation: str,
    audit_script: Path,
    lost_question: str = "",
) -> str:
    """Build the full-send publish brief: check, review once, fix and push in one turn. A rewritten branch goes out before any fix:
    your "Push it" and a rewrite receipt cover that exact commit, and the gate refuses them for one on top."""
    push = f"python3 {shlex.quote(str(audit_script))} gate push --execute"
    generation = " --full-send-generation " + shlex.quote(generation)
    fix = ("fix confirmed in-scope blocking defects with regression tests, in normal commits, then repeat only the checks "
           "those fixes affect. ")
    if r.get("_publish_rebase"):
        steps = (f"Then push {head_sha} in this same turn, before you add any commit: refresh the workspace scan and use only "
                 f"`{push} --force-with-lease --recorded-rebase{generation}`. If a failing check refuses it, fix that and push again "
                 f"the same way. Once it's out, {fix}Refresh the scan and push those with only `{push}{generation}`. ")
    else:
        steps = (f"Then {fix}Push in this same turn, on the head you end up with: refresh the workspace scan and use only "
                 f"`{push}{generation}`. ")
    return (
        f"/goal Full send authorizes publishing {head_sha}, and normal commits you add on top of it in this turn, "
        "without asking for push approval. "
        f"Confirm a clean checkout, unchanged PR head {r['mr']['sha']} and no hold. Never amend or rebase. "
        "Run the repository checks and get one independent review of the changes no earlier round covered. Verify its findings. "
        + steps +
        "List other findings in your final report and don't start another review round. "
        "Stop without pushing only when someone else moved the PR head, on a hold, someone else's changes or a failure you can't "
        f"resolve. Report any refusal and stop. Do not merge.\n{TEST_RIG_SAFETY_RULE}" + lost_question
    )


def apply_fullsend_push_note(text: str, *, fullsend_script: Path) -> str:
    """Append full-send push authorization and rewrite force-with-lease flags."""
    text += (
        "\nFull send authorizes audited pushes to this PR without asking for push approval. "
        f"If rebasing, use the installed `python3 {shlex.quote(str(fullsend_script))} rebase` "
        "and the same command with --continue after resolving each conflict. Never skip commits. "
        "Use --force-with-lease --recorded-rebase together only after a rebase recorded by Greenlight or Git. "
        "For a normal push omit both. Stop if the audit or lease check fails."
    )
    return re.sub(r"gate push --execute --force-with-lease(?! --recorded-rebase)", r"\g<0> --recorded-rebase", text)


def format_show(out: dict[str, Any], *, state_dir: Path, owners: list[str]) -> str:
    """Format the human-readable CLI summary of a tick/plan output dict."""
    owner_items = sorted(
        (out.get("owners") or {}).items(),
        key=lambda kv: owners.index(kv[0]) if kv[0] in owners else 99,
    )
    lines = [
        f"report: file://{state_dir / 'report.html'}",
        "owners: " + ", ".join(f"{k} {v}" for k, v in owner_items),
    ]
    if out.get("error"):
        lines.append(f"ERROR: {out['error']}")
    if out.get("skipped"):
        lines.append(f"skipped: {out['skipped']}")
    ph = out.get("phases", {})
    lines.extend(
        f"{k} failed: {ph[k]['out'][-200:]}"
        for k in ("adopt", "intake", "scan", "intake_sync", "cleanup")
        if k in ph and not ph[k]["ok"]
        and not (out.get("limited") and "API rate limit" in ph[k]["out"])  # `skipped` says why, and until when
    )
    created = [ln for ln in (ph.get("adopt", {}).get("out") or "").splitlines() if ln.startswith("- ✓")]
    lines += [f"adopted {ln[4:]}" for ln in created]
    lines += [f"intake created {ln[4:]}" for ln in (ph.get("intake", {}).get("out") or "").splitlines() if ln.startswith("- ✓")]
    lines += ph.get("fs_bases", {}).get("joined", [])
    lines += ph.get("watchdog", {}).get("done", [])
    lines += ph.get("act", {}).get("done", [])
    lines += ph.get("tasks", {}).get("done", [])
    lines += [f"deleted {ln[4:]}" for ln in (ph.get("cleanup", {}).get("out") or "").splitlines() if ln.startswith("- ✓")]
    moved = ph.get("cards", {}).get("moved", [])
    new = [m for m in moved if ": (new) → " in m]
    lines += [f"moved {m}" for m in moved if m not in new][:20] + [f"{len(new)} new state card(s)"] * bool(new)
    return "\n".join(lines)


__all__ = [
    "BRIEF",
    "FIX_KIND",
    "FULL_SEND_RULE",
    "LOST_STEP_QUESTION",
    "TEST_RIG_SAFETY_RULE",
    "YOLO_RULE",
    "YOLO_VERIFIER_RULE",
    "NO_PUSH_LINES",
    "apply_fullsend_push_note",
    "brief_rules",
    "conflict_prompt",
    "custom_hint",
    "format_show",
    "lifecycle_ref",
    "pin_push",
    "publish_brief",
    "tryout_prebake_context",
    "verify_fix_extra",
    "with_test_rig_safety",
]
