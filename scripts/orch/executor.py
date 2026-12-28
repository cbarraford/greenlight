"""Execution helpers for dispatch candidate selection, fallback handoff, and post-merge cleanup.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Runtime
adapters are injected by the caller (`scripts/orchestrate.py` facade or tests).
"""
from __future__ import annotations

import re
from typing import Any

from .context import BUSY_LAUNCH_RE
from .guards import out_of_quota_text


def launch_rejected(err: str, *, fallback_reason_fn: Any) -> bool:
    """Positive evidence of a refused launch. A timeout, EOF or transport error may have started an agent."""
    if err.startswith((
        "rejected: could not prepare the brief (",
        "rejected: could not recheck workspace before quota fallback:",
    )):
        return True
    failure = err.removeprefix("orca agent launch: ")
    if BUSY_LAUNCH_RE.search(failure):
        return True
    if re.search(r"timed? ?out|timeout|\bEOF\b|connection (?:reset|lost)", failure, re.I):
        return False
    return bool(
        fallback_reason_fn(failure)
        or re.search(
            r"rejected|invalid agent|unknown agent|not configured|unsupported agent|"
            r"no such agent|worktree not found|permission denied",
            failure,
            re.I,
        )
    )


def dispatch_candidates(
    r: dict[str, Any],
    order: list[tuple[Any, Any]],
    *,
    is_local: bool,
    quota_throttle_pct: Any,
    split_capped_fn: Any,
    emit_quota_fn: Any,
    eligible_fn: Any,
    split_throttled_fn: Any,
    label_fn: Any,
    sub_label_fn: Any,
    until_text_fn: Any,
    none_ready_fn: Any,
) -> tuple[list[tuple[Any, Any]], str]:
    """Filter candidate `(agent, model)` pairs through quota cap, eligibility, and throttle gates."""
    if not order:
        return [], "rejected: all configured agents are exhausted"
    order, capped = split_capped_fn(order)
    step = r["next"].get("step")
    emit_quota_fn([(a, m, "cap") for a, m, _ in capped], step)
    if not order:
        return [], "rejected: " + out_of_quota_text(capped, label_fn=label_fn, until_text_fn=until_text_fn)
    eligible, skips = eligible_fn([(a, m, None) for a, m in order], quota_checked=True, local=is_local)
    if not eligible:
        return [], "rejected: " + none_ready_fn(skips)
    order = [(a, m) for a, m, _ in eligible]
    order, held_back = split_throttled_fn(order, quota_throttle_pct, step)
    if not order:
        joined = ", ".join(f"{sub_label_fn(a)} over its {w} threshold" for a, _, w in held_back)
        return [], f"rejected: quota throttle: {joined}"
    return order, ""


def handoff_after_failure(
    r: dict[str, Any],
    order: list[tuple[Any, Any]],
    index: int,
    assignment: Any,
    failure: str,
    full_send: bool,
    *,
    split_sub_fn: Any,
    sub_key_fn: Any,
    sub_label_fn: Any,
    canonical_fn: Any,
    fallback_reason_fn: Any,
    record_limit_fn: Any,
    split_capped_fn: Any,
    emit_fallback_fn: Any,
    ws_update_fn: Any,
    label_fn: Any,
) -> tuple[dict[str, Any] | None, str]:
    """Record rate-limit/auth failure and either return a terminal error or hand off to the next candidate."""
    keyed, model = order[index]
    agent, sub = split_sub_fn(keyed)
    why = fallback_reason_fn(failure)
    if why == "rate_limit":
        record_limit_fn(sub_key_fn(canonical_fn(agent), sub), failure, model=model)
        order[index + 1 :], _ = split_capped_fn(order[index + 1 :])
    if index + 1 >= len(order) or (why not in ("rate_limit", "auth") and not full_send):
        reason = {"rate_limit": "usage limit reached", "auth": "rejected: login expired"}
        return None, reason.get(why or "", "rejected: agent launch refused")
    following = order[index + 1]
    emit_fallback_fn(agent, split_sub_fn(following[0])[0], following[1], why or "unavailable")
    note = "hit an auth error" if why == "auth" else "hit its usage limit" if why else "failed to launch"
    card = ws_update_fn(
        r["card"],
        if_situation=assignment,
        decision=f"greenlight: {sub_label_fn(keyed)} {note}; handed to {label_fn(following)}",
    )
    why_text = "failed authentication" if why == "auth" else note
    return (
        card,
        f"You take over from {sub_label_fn(keyed)}, which {why_text} before starting. The card below is what's known.",
    )


def _interrupt_one_merged_agent(
    r: dict[str, Any],
    *,
    force_attached: bool,
    is_local_fn: Any,
    ms_fn: Any,
    tmux_fn: Any,
    launched_session_re: Any,
    log_fn: Any,
) -> str | None:
    if not is_local_fn(r):
        return None
    mr = r.get("mr") or {}
    merged_now = bool(r.get("_merged_now"))
    if mr.get("state") != "merged" and not merged_now:
        return None
    ag = r.get("agent") or {}
    pane_key = ag.get("pane_key") or ""
    handle = pane_key.removeprefix("basement:") if pane_key.startswith("basement:") else ag.get("terminal")
    created = ag.get("created")
    merged_ms = ms_fn(mr.get("merged_at"))
    if ag.get("state") not in ("working", "waiting") or not handle:
        return None
    if not merged_now and (not created or not merged_ms or created >= merged_ms):
        return None
    try:
        info = tmux_fn("display-message", "-p", "-t", handle, "#{session_name}\t#{session_attached}").strip()
        sess, attached = (info.split("\t", 1) + [""])[:2]
        if not launched_session_re.fullmatch(sess) or (attached != "0" and not force_attached):
            return None
        tmux_fn("send-keys", "-t", handle, "Escape")
        if ag.get("state") == "working" and ag.get("type") == "agy":
            tmux_fn("send-keys", "-t", handle, "C-c")
        log_fn({"ws": r.get("name"), "mr": mr.get("ref"), "did": "interrupted pre-merge agent", "session": sess})
        return str(r.get("name") or sess)
    except Exception:  # noqa: BLE001 - best-effort interrupt never fails a tick
        return None


def stop_merged_agents(
    rows: list[dict[str, Any]],
    *,
    force_attached: bool = False,
    is_local_fn: Any,
    ms_fn: Any,
    tmux_fn: Any,
    launched_session_re: Any,
    log_fn: Any,
) -> list[str]:
    """Interrupt Greenlight-launched native agents started before their PR merged."""
    stopped: list[str] = []
    for r in rows:
        name = _interrupt_one_merged_agent(
            r,
            force_attached=force_attached,
            is_local_fn=is_local_fn,
            ms_fn=ms_fn,
            tmux_fn=tmux_fn,
            launched_session_re=launched_session_re,
            log_fn=log_fn,
        )
        if name is not None:
            stopped.append(name)
    return stopped


def _outdated_verifier(r: dict[str, Any], card: dict[str, Any], *, canonical_fn: Any) -> bool:
    """True when the row's running agent is the verifier Greenlight sent to a head that now conflicts: fixing the conflict
    makes a new head, so its verdict can't count. A builder is never one (it may hold unpushed work)."""
    mr, ag = r.get("mr") or {}, r.get("agent") or {}
    if r.get("_mr_inconclusive") or r.get("_stale_forge") or mr.get("conflicts") is not True:
        return False
    if (r.get("next") or {}).get("step") != "no_conflicts" or ag.get("state") != "working":
        return False
    d = next(iter(card.get("dispatches") or []), None) or {}
    if d.get("pending") or d.get("role") != "verify" or d.get("source") != "orchestrate":
        return False
    if not mr.get("sha") or d.get("sha") != mr["sha"] or canonical_fn(ag.get("type")) != canonical_fn(d.get("agent")):
        return False
    # the session that dispatch started, not one opened beside it or since: a launch settles within seconds
    return bool(ag.get("created")) and -60 <= ag["created"] / 1000 - (d.get("ts") or 0) <= 300


def stop_outdated_verifiers(
    rows: list[dict[str, Any]],
    cards: dict[str, Any],
    *,
    is_local_fn: Any,
    canonical_fn: Any,
    tmux_fn: Any,
    launched_session_re: Any,
    log_fn: Any,
) -> list[str]:
    """End verifier sessions a merge conflict made pointless, so the next scan can dispatch the conflict fix.

    Ends the session rather than pressing keys: agy waiting on a background command ignores Escape and C-c."""
    stopped: list[str] = []
    for r in rows:
        handle = str((r.get("agent") or {}).get("pane_key") or "")
        if not (is_local_fn(r) and handle.startswith("basement:")
                and _outdated_verifier(r, cards.get(str(r.get("card") or "")) or {}, canonical_fn=canonical_fn)):
            continue
        try:
            info = tmux_fn("display-message", "-p", "-t", handle.removeprefix("basement:"), "#{session_name}\t#{session_attached}").strip()
            sess, attached = (info.split("\t", 1) + [""])[:2]
            if not launched_session_re.fullmatch(sess) or attached != "0":
                continue
            tmux_fn("kill-session", "-t", f"={sess}")
        except Exception:  # noqa: BLE001, S112 - best effort: the next tick tries again
            continue
        log_fn({"ws": r.get("name"), "mr": (r.get("mr") or {}).get("ref"), "did": "ended outdated verifier", "session": sess})
        stopped.append(str(r.get("name") or sess))
    return stopped


__all__ = [
    "dispatch_candidates",
    "handoff_after_failure",
    "launch_rejected",
    "stop_merged_agents",
    "stop_outdated_verifiers",
]
