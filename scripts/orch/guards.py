"""Safety, merge, staleness, concurrency, quota, and drift guards for the orchestrator.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Runtime
dependencies and monkeypatchable hooks are injected via parameters or the
caller-supplied `orch` facade.
"""
from __future__ import annotations

import time
from typing import Any

from .context import FORK, MERGE


def active_agents(live: dict[str, Any]) -> list[dict[str, Any]]:
    """Return agents in a live worktree snapshot that are currently working or waiting."""
    return [a for a in live.get("agents") or [] if a.get("state") in ("working", "waiting")]


def same_push_reply(scanned: dict[str, Any], agent: dict[str, Any], seen: dict[str, Any]) -> bool:
    """Only the same idle Codex turn may yield to its publish worker."""
    return bool(
        agent.get("state") in ("waiting", "done")
        and agent.get("agentType") == "codex"
        and agent.get("createdAt")
        and agent["createdAt"] == scanned.get("created")
        and not agent.get("asking")
        and not agent.get("external")
        and seen.get("state") == "waiting_for_user"
        and seen.get("idle_prompt")
        and not seen.get("ask")
        and seen.get("reply") == scanned["said"]
    )


def _pane_clears_active(
    a: dict[str, Any],
    r: dict[str, Any],
    scanned: dict[str, Any],
    terminals: Any,
    *,
    publishing: bool,
    rate_limit_handoff: bool,
    screen_fn: Any,
    sure_threshold: float,
) -> bool:
    pane = a.get("paneKey")
    if not pane or a.get("shells"):
        return False
    probe = r | {"agent": {"state": a["state"], "type": a.get("agentType") or a.get("type"), "pane_key": pane}}
    try:
        seen = screen_fn(probe, {r["id"]: terminals})
    except Exception:  # noqa: BLE001
        return False
    if not seen or seen.get("prob", 0) < sure_threshold:
        return False
    if publishing and pane == scanned.get("pane_key"):
        return same_push_reply(scanned, a, seen)
    expected = "rate_limited" if rate_limit_handoff and pane == scanned.get("pane_key") else "finished"
    if seen.get("state") == expected and (expected == "rate_limited" or seen.get("idle_prompt")):
        return True
    return bool(pane != scanned.get("pane_key") and seen.get("state") == "rate_limited")


def active_agent_blocks(
    live: dict[str, Any],
    r: dict[str, Any],
    *,
    rate_limit_handoff: bool = False,
    terminals_fn: Any,
    screen_fn: Any,
    sure_threshold: float,
) -> bool:
    """Return True if a live agent on the workspace blocks a new dispatch."""
    active = active_agents(live)
    scanned = r.get("agent") or {}
    if not rate_limit_handoff and scanned.get("state") != "done":
        return bool(active)
    publishing = bool(r.get("_publish_reply") and not rate_limit_handoff)
    if publishing:
        matches = [a for a in live.get("agents") or [] if a.get("paneKey") == scanned.get("pane_key")]
        if len(matches) != 1:
            return True
        if matches[0] not in active:
            active.append(matches[0])
    if not active:
        return False
    try:
        terminals = terminals_fn(r)
    except Exception:  # noqa: BLE001
        return True
    return any(
        not _pane_clears_active(
            a,
            r,
            scanned,
            terminals,
            publishing=publishing,
            rate_limit_handoff=rate_limit_handoff,
            screen_fn=screen_fn,
            sure_threshold=sure_threshold,
        )
        for a in active
    )


def merge_agent_blocks(
    live: dict[str, Any],
    r: dict[str, Any],
    *,
    allow_verified_ready: bool = False,
    terminals_fn: Any,
    screen_fn: Any,
    pass_verdict_fn: Any,
    sure_threshold: float,
) -> bool:
    """Return True if an active agent blocks a merge or mark-ready forge action."""
    active = active_agents(live)
    if not active:
        return False
    if any(a.get("state") == "waiting" for a in active) or any(a.get("shells") for a in active):
        return True
    pane = (r.get("agent") or {}).get("pane_key")
    if not pane or any(a.get("paneKey") != pane for a in active):
        return True
    try:
        terminals = terminals_fn(r)
        seen = screen_fn(r, {r["id"]: terminals})
    except Exception:  # noqa: BLE001
        return True
    if not seen:
        return True
    if allow_verified_ready and pass_verdict_fn(r):
        return bool(seen.get("prob", 0) >= sure_threshold and seen.get("state") in ("waiting_for_user", "unsent_draft"))
    return not (seen.get("prob", 0) >= sure_threshold and seen.get("state") == "finished" and seen.get("idle_prompt"))


def branch_changed(r: dict[str, Any], live: dict[str, Any]) -> bool:
    """True when a live worktree's branch differs from the scanned row's branch."""
    return "branch" in live and (live.get("branch") or "").removeprefix("refs/heads/") != r.get("branch")


def link_changed(r: dict[str, Any], live: dict[str, Any], *, linked_number_fn: Any) -> bool:
    """True when a live worktree's linked PR/MR number changed since the scan."""
    field = "linkedPR" if r.get("forge") == "github" else "linkedGitLabMR"
    return bool(linked_number_fn(live.get(field)) != r.get("linked_mr"))


def workspace_changed(r: dict[str, Any], live: dict[str, Any] | None, *, linked_number_fn: Any) -> bool:
    """True when a workspace vanished or its branch, link, or comment changed since the scan."""
    return bool(
        live is None
        or branch_changed(r, live)
        or link_changed(r, live, linked_number_fn=linked_number_fn)
        or (live.get("comment") or "").strip() != (r.get("comment") or "").strip()
    )


def drift_confirmed_in_inbox(drift: dict[str, Any] | None, records: list[dict[str, Any]]) -> bool:
    """True when the user confirmed the drift ping in the decision journal."""
    pk = (drift or {}).get("ping_key")
    if not pk:
        return False
    ts = (drift or {}).get("ts", 0)
    ans = next((d for d in reversed(records) if d.get("key") == pk and (d.get("answered") or 0) >= ts), None)
    return bool(ans and ans.get("choice") == 0)


def steward_drift_action(
    card: dict[str, Any],
    sha: str,
    target: str,
    drift: dict[str, Any] | None,
    *,
    is_stale_confirmed: bool = False,
) -> dict[str, Any] | None:
    """Decide whether steward target/head drift pauses or requires a drift ping."""
    if is_stale_confirmed:
        return {"do": "skip", "why": "waiting for scan to catch up after drift confirmation"}
    if card.get("steward"):
        if card.get("steward_target") and target and target != card["steward_target"]:
            if drift and drift.get("kind") == "target_changed" and drift.get("target") == target:
                return {"do": "skip", "why": "paused on unconfirmed target_changed"}
            return {
                "do": "drift",
                "kind": "target_changed",
                "old_value": card["steward_target"],
                "new_value": target,
                "sha": sha,
                "target": target,
            }
        if card.get("steward_head") and sha and sha != card["steward_head"] and not card.get("steward_expecting_from_sha"):
            if drift and drift.get("kind") == "head_changed" and drift.get("sha") == sha:
                return {"do": "skip", "why": "paused on unconfirmed head_changed"}
            return {
                "do": "drift",
                "kind": "head_changed",
                "old_value": card["steward_head"],
                "new_value": sha,
                "sha": sha,
                "target": target,
            }
    return {"do": "skip", "why": f"paused on unconfirmed {drift.get('kind', 'drift')}"} if drift else None


def review_paused(r: dict[str, Any]) -> bool:
    """True when a row's current lifecycle state pauses automated re-review."""
    nxt = r.get("next") or {}
    return bool(
        nxt.get("owner") in ("parked", "dependency", "me", "working", "done", "author")
        or nxt.get("step") in ("parked", "plan")
        or r.get("_watchdog")
    )


def interrupted_rereview_guard(
    r: dict[str, Any],
    card: dict[str, Any],
    sha: str,
    target: str,
    records: list[dict[str, Any]],
    *,
    sig_val: str,
    fork_answer_fn: Any,
) -> dict[str, Any] | None:
    """Hold re-review while an interrupted-launch @stuck fork awaits the user's answer."""
    if not any(
        d.get("sig") == f"rereview@{sha}" and d.get("agent") == "launch interrupted"
        for d in card.get("dispatches") or []
    ):
        return None
    fork_v = (card.get("forks") or {}).get(sig_val) or {}
    if not (fork_v.get("done") and fork_v.get("choice") == FORK[-1]):
        return None
    ans = fork_answer_fn(fork_v, records)
    if not ans or ans.get("answer_via") in ("auto", "deadline"):
        return {"do": "skip", "why": "interrupted re-review launch needs the user's answer"}
    if ans.get("choice") != 0:
        return {"do": "skip", "why": "the user left the interrupted re-review launch parked"}
    return {"do": "rereview", "sha": sha, "target": target, "clear_interrupted": sig_val}


def is_merge_command(cmd: list[str], *, audit_script: str) -> tuple[bool, bool, bool]:
    """Return `(checked_merge, merging, readying)` flags for a forge command."""
    checked_merge = len(cmd) > 2 and cmd[1] == audit_script and cmd[2] == "checked-merge"
    merging = checked_merge or cmd[1:3] in MERGE
    readying = "ready" in cmd or "--ready" in cmd
    return checked_merge, merging, readying


def check_matching_peers(
    matching: list[dict[str, Any]],
    by_id: dict[str, Any],
    *,
    merging: bool,
    readying: bool,
    goal_msg: str,
    check_holds: bool = False,
    allow_ready_id: str | None = None,
    workspace_changed_fn: Any,
    merge_agent_blocks_fn: Any,
    held_fn: Any,
    stay_draft_fn: Any,
) -> str | None:
    """Verify all previously known linked peers are still clean before merging/readying."""
    for peer in matching:
        fresh = by_id.get(peer["id"])
        if workspace_changed_fn(peer, fresh):
            return goal_msg
        if merge_agent_blocks_fn(fresh, peer, allow_verified_ready=bool(allow_ready_id and peer["id"] == allow_ready_id)):
            return "an agent started on a linked workspace"
        comment = (fresh or {}).get("comment") or ""
        if check_holds and merging and held_fn(peer, comment):
            return "a linked workspace says hold now"
        if check_holds and readying and stay_draft_fn(peer, comment):
            return "a linked workspace says keep draft"
    return None


def out_of_quota_text(capped: list[tuple[Any, Any, Any]], *, label_fn: Any, until_text_fn: Any) -> str:
    """Format the wait line for candidates held by a known quota reset."""
    return "out of quota: " + ", ".join(f"{label_fn((a, m))} {until_text_fn(u)}" for a, m, u in capped)


def quota_hold(
    r: dict[str, Any],
    order: list[Any],
    *,
    split_capped_fn: Any,
    emit_quota_fn: Any,
    wake_fn: Any,
    label_fn: Any,
    until_text_fn: Any,
    now: float | None = None,
) -> str | None:
    """Return a wait reason when every candidate is out of quota until a known reset."""
    ready, capped = split_capped_fn(order)
    if not order or ready:
        return None
    emit_quota_fn([(a, m, "cap") for a, m, _ in capped], r["next"].get("step"), did="defer")
    ts = time.time() if now is None else now
    if resets := [until for _, _, until in capped if until and until > ts]:
        wake_fn(r, min(resets) + 1)
    return out_of_quota_text(capped, label_fn=label_fn, until_text_fn=until_text_fn) + ": waits for the first reset"


def throttle_hold(
    r: dict[str, Any],
    order: list[Any],
    *,
    quota_throttle_pct: Any,
    split_throttled_fn: Any,
    emit_quota_fn: Any,
    label_fn: Any,
) -> str | None:
    """Return a wait reason when every candidate is over its quota_throttle_pct headroom."""
    if not quota_throttle_pct or not order:
        return None
    ready, held_back = split_throttled_fn(order, quota_throttle_pct, r["next"].get("step"), did=None)
    if ready:
        return None
    emit_quota_fn(held_back, r["next"].get("step"), did="defer")
    joined = ", ".join(f"{label_fn((a, m))} over its {w} threshold" for a, m, w in held_back)
    return f"quota throttle: {joined}: background dispatch waits, leaving the headroom to you"


__all__ = [
    "active_agent_blocks",
    "active_agents",
    "branch_changed",
    "check_matching_peers",
    "drift_confirmed_in_inbox",
    "interrupted_rereview_guard",
    "is_merge_command",
    "link_changed",
    "merge_agent_blocks",
    "out_of_quota_text",
    "quota_hold",
    "review_paused",
    "same_push_reply",
    "steward_drift_action",
    "throttle_hold",
    "workspace_changed",
]
