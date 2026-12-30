"""Pure orchestration decision, fork-resolution, retry-budget, and cooldown policy.

Stdlib-only and zero I/O: extracted from `scripts/orchestrate.py` so every fork,
cooldown, retry-limit, confidence-dial, hold-answer, and stall-retry decision
can be exercised deterministically with explicit inputs and an injectable `Clock`.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from gl_core.capabilities import Clock, DigestFn, current_time

from .context import FORK, MAX_AUTO_ATTEMPTS, REJUDGE_EVERY, REJUDGE_TRIES


def is_num(val: Any) -> bool:
    """True for an `int` or `float` that isn't a `bool`."""
    return isinstance(val, (int, float)) and not isinstance(val, bool)


# ---- Confidence & dial release policy ----------------------------------------


def triage_rig_min(
    thresh: float,
    *,
    default_min: float,
    rig_min: float,
) -> float:
    """Effective rig-only confidence bar for full-send triage.

    Balanced (0.75) keeps `rig_min` (0.5); Cautious (> 0.75) raises it to match;
    lower thresholds lower it down to 0.0 in YOLO mode.
    """
    if thresh > default_min:
        return thresh
    return min(rig_min, thresh)


def released_by_dial(
    cached: dict[str, Any] | None,
    answered: Any,
    generation: Any,
    *,
    stale: bool,
    min_confidence: float,
    valid_confidence_fn: Callable[[Any], float | None],
) -> bool:
    """True when lowering the Full send confidence dial clears a cached confidence-only fork hold.

    Excludes pre-handoff verdicts (`stale=True` must re-judge on the Full send model first).
    """
    if (
        not generation
        or not cached
        or answered
        or cached.get("human_only")
        or cached.get("awaiting_nonagent")
        or cached.get("choice") != FORK[-1]
        or stale
    ):
        return False
    picked = cached.get("picked")
    conf = valid_confidence_fn(cached.get("confidence"))
    provider = str(cached.get("provider") or "local")
    if (
        picked not in (FORK[0], FORK[1])
        or conf is None
        or provider in ("rule", "user", "auto", "deadline")
        or provider.startswith(("local", "decide error"))
    ):
        return False
    return conf >= min_confidence


# ---- Situation, push-fork & CI fingerprinting --------------------------------


def push_pr_sha(dispatch: dict[str, Any]) -> str:
    """Extract the PR head SHA suffix from a dispatch's `sig` string."""
    _, _, at = str(dispatch.get("sig") or "").partition("@")
    return at.split(":", 1)[1] if ":" in at else at


def same_sha(a: str | None, b: str | None) -> bool:
    """True when two non-empty git SHAs match by prefix."""
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


def legacy_push_only_dispatches(card: dict[str, Any], key: str) -> bool:
    """True when `key` is a `verified@<sha>` key whose recorded dispatches are all legacy `role='push'`."""
    if not key.startswith("verified@"):
        return False
    prior = [d for d in card.get("dispatches") or [] if d.get("sig") == key]
    return bool(prior) and all(d.get("role") == "push" for d in prior)


def is_push_only_fork(card: dict[str, Any], key: str) -> bool:
    """True when `card['forks'][key]` is a push-caused fork stored at `verified@<sha>`."""
    forks = card.get("forks") or {}
    v = forks.get(key)
    if not (key.startswith("verified@") and isinstance(v, dict)):
        return False
    if v.get("push_fork"):
        return True
    return legacy_push_only_dispatches(card, key) and not v.get("for_verify")


def legacy_push_fork_key(card: dict[str, Any], sig_val: str, pr_sha: str = "") -> str | None:
    """When `sig_val` is a `verified-push@` turn and `card` holds a push-only fork at `verified@<pr>`, return that key."""
    if not (sig_val.startswith("verified-push@") and pr_sha):
        return None
    legacy = f"verified@{pr_sha}"
    return legacy if is_push_only_fork(card, legacy) else None


def carries_over(verdict: Any) -> bool:
    """A verdict that is still about its question: unanswered, or a Full send re-judge no launch has taken yet."""
    return isinstance(verdict, dict) and (
        verdict.get("choice") == FORK[-1] or bool(verdict.get("rejudged") and not verdict.get("done"))
    )


def same_situation(dispatch: dict[str, Any], sig_val: str, pr_sha: str = "") -> bool:
    """Whether dispatch `dispatch` represents situation `sig_val`, separating push-only turns from fresh verifiers."""
    if sig_val.startswith("verified-push@"):
        if dispatch.get("sig") == sig_val:
            return True
        return bool(pr_sha and dispatch.get("role") == "push" and dispatch.get("sig") == f"verified@{pr_sha}")
    if dispatch.get("sig") != sig_val:
        return False
    return not (sig_val.startswith("verified@") and dispatch.get("role") == "push")


def ci_jobs_digest(row: dict[str, Any], *, digest_fn: DigestFn) -> str:
    """Digest identifying which failed CI run a row shows, or `''` when no failed jobs are listed."""
    keys = sorted(
        str(j.get("id") or j.get("url") or j.get("name"))
        for j in (row.get("mr") or {}).get("failed_jobs") or []
        if isinstance(j, dict)
    )
    return digest_fn(" ".join(keys)) if keys else ""


def ci_mark(row: dict[str, Any], *, digest_fn: DigestFn) -> dict[str, str]:
    """The CI run tag for a `ci_green` dispatch or fork verdict, else `{}`."""
    if (row.get("next") or {}).get("step") == "ci_green" and (c := ci_jobs_digest(row, digest_fn=digest_fn)):
        return {"ci": c}
    return {}


def conflict_turn(row: dict[str, Any]) -> bool:
    """True when `row` is an author's non-cascade `no_conflicts` turn with live conflict metadata."""
    nxt = row.get("next") or {}
    mr = row.get("mr") or {}
    return bool(
        nxt.get("step") == "no_conflicts"
        and not nxt.get("cascade")
        and mr.get("role") == "author"
        and mr.get("conflicts") is True
        and mr.get("sha")
        and mr.get("target_branch")
    )


def is_dirty_hold(recovery: Any) -> bool:
    """True when a local-recovery plan represents a plain dirty-worktree hold (not an undo hold)."""
    hold = recovery.get("hold") if isinstance(recovery, dict) else None
    return bool(
        recovery
        and recovery.get("local_hold")
        and isinstance(hold, dict)
        and hold.get("status") == "dirty"
        and not hold.get("undo_of")
    )


def handoff_pane_key(row: dict[str, Any]) -> str:
    """The exhausted pane's key for a scan-driven out-of-tokens handoff, or `''`."""
    if hp := row.get("_handoff_pane"):
        return str(hp)
    nxt = row.get("next") or {}
    if not (nxt.get("agent") and "out of tokens" in (nxt.get("action") or "")):
        return ""
    ag = row.get("agent") or {}
    return str(ag.get("pane_key") or ag.get("terminal") or "")


# ---- Decision-journal fork resolution & attempt budgets ----------------------


def fork_record(verdict: dict[str, Any], records: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the most recent decision record matching `verdict`'s ping key or undo key."""
    keys = {verdict.get("ping_key")} if verdict.get("ping_key") else set()
    if verdict.get("auto_id"):
        keys.add(f"@undo:{verdict['auto_id']}")
    return next(
        (
            d for d in reversed(records)
            if isinstance(d, dict) and (d.get("key") in keys or keys.intersection(d.get("loop_keys", ())))
        ),
        None,
    )


def fork_answer(verdict: dict[str, Any], records: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the active, non-undone, timestamp-valid answer for `verdict`, or `None`."""
    rec = fork_record(verdict, records)
    if (
        not rec
        or rec.get("undone")
        or rec.get("did") in ("undone", "stale", "failed", "late")
        or (rec.get("answer_via") == "deadline" and rec.get("did") not in ("done", "over"))
    ):
        return None
    answered = rec.get("answered")
    return rec if is_num(answered) and answered >= verdict.get("ts", 0) else None


def ci_superseded(
    row: dict[str, Any],
    verdict: dict[str, Any] | None,
    *,
    is_human: bool,
    digest_fn: DigestFn,
) -> bool:
    """True when an automatic fork verdict's CI run has been superseded by a new failed run."""
    if not verdict or not verdict.get("ci") or is_human:
        return False
    c = ci_jobs_digest(row, digest_fn=digest_fn)
    return bool(c and c != verdict["ci"])


def attempt_key(
    row: dict[str, Any],
    sig_val: str,
    assignment: str,
    generation: Any,
    *,
    digest_fn: DigestFn,
) -> str:
    """Stable key for Full send recovery attempt counting on one situation."""
    mr = row.get("mr") or {}
    evidence: Any = (
        (mr.get("threads_fingerprint"), mr.get("threads"))
        if sig_val.startswith("threads@")
        else (mr.get("verify") or {}).get("ts")
        if sig_val.startswith("verified-fix@")
        else None
    )
    return digest_fn(json.dumps([assignment, generation, sig_val, evidence]))


def count_attempts(
    row: dict[str, Any],
    card: dict[str, Any],
    sig_val: str,
    assignment: str,
    generation: Any,
    *,
    digest_fn: DigestFn,
) -> int:
    """Return the recorded Full send retry count for `(row, sig_val, assignment, generation)`."""
    if not generation:
        return 0
    rec = card.get("fs_recovery") or {}
    if rec.get("key") != attempt_key(row, sig_val, assignment, generation, digest_fn=digest_fn):
        return 0
    ci = ci_mark(row, digest_fn=digest_fn).get("ci")
    if ci and rec.get("ci") and ci != rec["ci"]:
        return 0
    return int(rec["attempts"])


def retry_limit(
    row: dict[str, Any],
    sig_val: str,
    cached: dict[str, Any] | None,
    answered: dict[str, Any] | None,
    attempts: int,
    repeated: dict[str, Any] | None = None,
    *,
    max_auto_attempts: int = MAX_AUTO_ATTEMPTS,
    clock: Clock | None = None,
    digest_fn: DigestFn,
) -> dict[str, Any] | None:
    """Build a human-only pause verdict once automatic retry budget or conflict repeats are exhausted."""
    if not repeated and attempts < max_auto_attempts:
        return None
    if cached and (cached["choice"] == FORK[-1] or not cached.get("done")):
        if answered and answered.get("answer_via") not in ("auto", "deadline"):
            return None
        if cached.get("human_only") and not answered and cached["choice"] == FORK[-1]:
            return None
    why = f"{attempts} attempts at {sig_val} left the same failure. Automatic retries are paused until new evidence arrives"
    if repeated:
        why = (
            "Conflict recovery tried a policy-checked integration without publishing. The PR and target are unchanged. "
            "Inspect the unresolved edits or authorize one retry with new instructions"
        )
    return {
        "choice": FORK[-1],
        "provider": "rule",
        "why": why,
        "human_only": True,
        "ts": int(current_time(clock)),
        **ci_mark(row, digest_fn=digest_fn),
        **({"conflict_target": repeated["onto"]} if repeated else {}),
    }


# ---- Full-send re-judge & cooldown policy ------------------------------------


def stale_for_full_send(
    cached: dict[str, Any] | None,
    answered: Any,
    member: dict[str, Any] | None,
) -> bool:
    """True when an unanswered pre-handoff or retry-model fork verdict should be re-judged on Full send."""
    if (
        not cached
        or cached.get("choice") != FORK[-1]
        or answered
        or cached.get("provider") == "rule"
        or cached.get("awaiting_nonagent")
        or cached.get("rejudged")
    ):
        return False
    if not member:
        return False
    return bool(cached.get("retry_model") or (cached.get("ts") or 0) < (member.get("since") or 0))


def rejudged(
    stale: dict[str, Any],
    verdict: dict[str, Any],
    ans: dict[str, Any],
    *,
    ping_open: bool,
) -> dict[str, Any] | None:
    """Merge a Full send re-judge result with `stale`, or return `None` when the model failed to answer."""
    if str(ans.get("provider") or "local").startswith(("local", "decide error")):
        return None
    out = verdict | {"rejudged": True, "ts": stale.get("ts") or verdict["ts"]}
    pk = stale.get("ping_key")
    if pk and (out["choice"] != FORK[-1] or ping_open):
        out |= {"ping_key": pk, "done": out["choice"] == FORK[-1]}
    return out


def given_back(
    stale: dict[str, Any],
    fails: int,
    *,
    ping_open: bool,
    rejudge_tries: int = REJUDGE_TRIES,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Update a stale verdict after a failed re-judge; after `rejudge_tries`, hand the question back to the user."""
    v = stale | {"rejudge_fails": fails, "rejudge_at": int(current_time(clock)), "rejudged": fails >= rejudge_tries}
    if fails >= rejudge_tries and not ping_open:
        v = {k: x for k, x in v.items() if k != "ping_key"} | {"done": False}
    return v


def rejudge_cooldown(
    stale: dict[str, Any] | None,
    *,
    rejudge_every: int = REJUDGE_EVERY,
    clock: Clock | None = None,
) -> dict[str, Any] | None:
    """Return a skip action while a failed full-send re-judge is still inside its cooldown window."""
    if stale and stale.get("rejudge_at") and current_time(clock) - stale["rejudge_at"] < rejudge_every:
        return {
            "do": "skip",
            "why": "the full-send model didn't answer; it's asked again in a few minutes",
            "recheck_at": stale["rejudge_at"] + rejudge_every,
        }
    return None


# ---- Priority-block, hold-answer, stall-retry & backfill policy --------------


def backfill_goal(row: dict[str, Any], *, ref_str: str) -> str | None:
    """Synthesize a workspace goal for an open MR row that has none, preserving prior workspace notes."""
    mr = row.get("mr") or {}
    if row.get("goal") or not mr.get("iid") or mr.get("state") != "opened":
        return None
    goal = f"{'Merge' if mr.get('role') == 'author' else 'Review'} {ref_str}: {mr.get('title') or ''}".strip()
    old = row.get("comment") or ""
    return goal + (f"\n\nPrevious workspace note: {old}" if old else "")


def classify_hold_answer(
    ans: dict[str, Any] | None,
    hold: dict[str, Any],
    *,
    chosen_id: str | None,
    is_acting: bool,
    is_own: bool,
    is_member: bool,
    yolo_on: bool,
) -> str | None:
    """Classify a re-review hold answer as `'release'`, `'wait'`, `'paused'`, or `None`."""
    if not ans or (ans.get("id") or ans["answered"]) == hold.get("consumed"):
        return None
    did = ans.get("did")
    if did and did not in ("done", "over"):
        return None
    if ans.get("answer_via") in ("auto", "deadline"):
        if chosen_id == "o0" and yolo_on:
            return "release"
        if not is_acting and not (chosen_id == "fresh" and yolo_on):
            return None
        return "wait" if not did and is_member else "release"
    if ans.get("choice") is not None:
        return "release" if ans["choice"] == 0 else "paused"
    if is_own:
        return "release" if did or not is_member else "wait"
    return "paused"


def stall_dispatch_matches(
    row: dict[str, Any],
    card: dict[str, Any],
    generation: Any,
    *,
    sig_val: str,
    assignment: str,
    attempts: int,
    max_auto_attempts: int = MAX_AUTO_ATTEMPTS,
) -> bool:
    """True when the latest dispatch is this exact situation, with retry budget left and no conflict turn to protect."""
    if not generation or not row.get("card") or not card.get("dispatches"):
        return False
    d = card["dispatches"][0]
    if (d.get("sig"), d.get("generation"), d.get("assignment")) != (sig_val, generation, assignment):
        return False
    return not conflict_turn(row) and attempts < max_auto_attempts


def priority_blocked_base(row: dict[str, Any], card: dict[str, Any], generation: Any) -> bool:
    """Pure wait/staleness/drift/closed check for whether a stack base has nothing active to protect."""
    mr = row.get("mr") or {}
    nxt = row["next"]
    wait = card.get("full_send_wait") or {}
    if wait.get("generation", generation) != generation:
        wait = {}
    why = str(wait.get("why") or "")
    audit_wait = (
        wait.get("state") == "audit"
        and not why.startswith("Checking published changes")
        and not why.endswith("diff re-review waits for the workspace to resume")
        and not (
            mr.get("sha")
            and card.get("steward_reviewed_sha") == mr.get("sha")
            and not card.get("rereview_hold")
            and not why.startswith("Publication ")
        )
    )
    cached_wait = wait.get("state") in ("human", "approval") or audit_wait or why.startswith("Decision required")
    if nxt["owner"] != "working" and cached_wait and (wait.get("sha"), wait.get("step")) == (mr.get("sha"), nxt["step"]):
        return True
    return bool(
        row.get("_fs_generation", generation) != generation
        or row.get("_stale_forge")
        or row.get("_mr_inconclusive")
        or row.get("_card_error")
        or row.get("_watchdog")
        or card.get("steward_drift")
        or mr.get("state") in ("merged", "closed")
    )
