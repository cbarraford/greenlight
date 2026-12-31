"""Pure planning, routing, builder attribution, and wait-state logic for the orchestrator.

Stdlib-only and zero subprocess I/O: all runtime lookups (harness canonicalization,
commit trailer lookup, guardrails candidates, fullsend policy) are injected as
arguments so planning can be unit-tested deterministically without touching disk
or spawning processes.
"""
from __future__ import annotations

import re
import time
from typing import Any

from .context import FORK, STARTED_KIND_RE, STARTED_RE, TRAILER_VENDORS


def builder_next(r: dict[str, Any]) -> dict[str, Any]:
    """Strip the verifier's `next.agent` pick when turning a row into a builder fix/push turn."""
    return {k: v for k, v in (r.get("next") or {}).items() if k != "agent"}


def as_push_turn(r: dict[str, Any], n: int) -> dict[str, Any]:
    """Turn a row into the builder's push turn for `n` unpushed local commits."""
    mr = r.get("mr") or {}
    v = {"phase": "fix", "push": n}
    plural = "s" if n != 1 else ""
    pronoun = "them" if n != 1 else "it"
    nxt = {
        **builder_next(r),
        "action": (
            f"Push {n} local commit{plural} via the gate (no verifier ran): "
            f"the PR head {(mr.get('sha') or '')[:12]} doesn't have {pronoun}"
        ),
    }
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}


def as_builder_fix(r: dict[str, Any], res: dict[str, Any], *, failure_text: str) -> dict[str, Any]:
    """Turn a failed deterministic local gate into a builder-fix turn at zero verifier cost."""
    mr = r.get("mr") or {}
    v = {
        "phase": "fix",
        "defects": [failure_text],
        "evidence": "deterministic local gate before the fresh verifier; no verifier ran",
    }
    nxt = {**builder_next(r), "action": f"Fix the failing local gate `{res['failed']['name']}` (no verifier ran)"}
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}


def failed_tryout_gates(gates: list[Any]) -> list[dict[str, Any]]:
    import verify_grade  # noqa: PLC0415
    return [g for g in gates if isinstance(g, dict) and not g.get("ok") and not verify_grade.infrastructure_reason(g)
            and (g.get("test_failed") or (not g.get("budget_clipped") and g.get("rc") != 124))]


def as_tryout_builder_fix(r: dict[str, Any], bundle: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Convert a failed deterministic tryout pre-bake into a builder-fix turn."""
    mr = r.get("mr") or {}
    failed = failed_tryout_gates(bundle.get("gates") or [])
    names = [str(g.get("name") or "gate") for g in failed] or ["tryout"]
    defects = [f"hard gate `{g.get('name')}` failed: {g.get('detail') or 'failed'}" for g in failed] or list(
        bundle.get("defects") or ()
    )
    v = {
        "phase": "fix",
        "defects": defects[:10],
        "grade": {"failed_gates": names, "reason": f"hard gate failed: {', '.join(names[:4])}"},
        "evidence": str(
            bundle.get("bundle_path") or "deterministic tryout pre-bake before the fresh verifier; no verifier ran"
        ),
    }
    nxt = {**builder_next(r), "action": f"Fix failing tryout gate `{names[0]}` (no verifier ran)"}
    return {**r, "mr": {**mr, "verify": v}, "next": nxt}, names


def fresh_verifier(r: dict[str, Any]) -> bool:
    """True when the row is a fresh verifier's turn (not the builder fixing a verdict)."""
    mr = r["mr"] if isinstance(r.get("mr"), dict) else {}
    v = mr["verify"] if isinstance(mr.get("verify"), dict) else {}
    return (r.get("next") or {}).get("step") == "verified" and v.get("phase") != "fix"


def as_fresh_verifier(r: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of `r` shaped as a fresh verifier turn."""
    mr = r["mr"] if isinstance(r.get("mr"), dict) else {}
    v = mr["verify"] if isinstance(mr.get("verify"), dict) else {}
    nxt = r["next"] if isinstance(r.get("next"), dict) else {}
    return {
        **r,
        "next": {**nxt, "step": "verified"},
        "mr": {**mr, "verify": {**v, "phase": "verify"}},
    }


def dispatch_role(r: dict[str, Any]) -> str:
    """Classify a dispatch role on the card: `verify`, `push`, or `build`."""
    if fresh_verifier(r):
        return "verify"
    mr = r["mr"] if isinstance(r.get("mr"), dict) else {}
    if isinstance(v := mr.get("verify"), dict) and v.get("push"):
        return "push"
    return "build"


def verifier_entry(e: dict[str, Any], *, build_kinds: Any = ()) -> bool:
    """True when a card dispatch/activity entry represents a fresh verifier run."""
    if e.get("role"):
        return bool(e["role"] == "verify")
    m = STARTED_KIND_RE.match(str(e.get("summary") or ""))
    launched = m[1] if m else e.get("kind")
    if launched == "verify" or launched in build_kinds:
        return bool(launched == "verify")
    return bool(e.get("step") == "verified" and not str(e.get("sig") or "").startswith(("verified-fix", "verified-push", "publish@")))


def build_entry(e: dict[str, Any], *, build_kinds: Any = ()) -> bool:
    """True when a card dispatch/activity entry built the MR."""
    if e.get("role"):
        return bool(e["role"] == "build")
    if str(e.get("sig") or "").startswith(("verified-push", "publish@")):
        return False
    return not verifier_entry(e, build_kinds=build_kinds)


def as_listed(agent: Any, agents: Any, *, canonical_fn: Any) -> Any:
    """Return `agent` spelled as in `agents`, matching via `canonical_fn`."""
    if agent in agents:
        return agent
    c = canonical_fn(agent)
    return next((a for a in agents if canonical_fn(a) == c), c)


def commit_builder_from_trailers(
    trailers: tuple[int, list[str]] | None,
    agents: Any,
    *,
    configured_agents: Any,
    canonical_fn: Any,
) -> tuple[str | None, int]:
    """Resolve `(agent, commit_ts)` from a commit's Co-Authored-By trailer names."""
    ts, names = trailers or (0, [])
    configured = {canonical_fn(a) for a in (configured_agents or ())}
    for name in names:
        m = re.match(r"[A-Za-z]+", name)
        word = m[0].lower() if m else ""
        canon = canonical_fn(word)
        vendor_hits = TRAILER_VENDORS.get(canon, (canon,))
        listed = [as_listed(h, agents, canonical_fn=canonical_fn) for h in vendor_hits]
        listed = sorted((a for a in listed if a in agents), key=lambda a: canonical_fn(a) not in configured)
        if listed:
            return listed[0], ts
    return None, 0


def newest_build(
    entries: list[dict[str, Any]],
    agents: Any,
    *,
    launches: bool = False,
    canonical_fn: Any,
    build_kinds: Any = (),
) -> tuple[dict[str, Any] | None, str | None]:
    """Find the newest build entry (newest-first list) or an unnamed-agent stop marker."""
    for e in entries:
        m = STARTED_RE.match(str(e.get("summary") or "")) if launches and e.get("kind") == "attempt" else None
        agent = e.get("agent") or (m[1] if m else None)
        agent = as_listed(agent, agents, canonical_fn=canonical_fn)
        if agent == "agent" and (not launches or m):
            return e, agent
        if (
            (not launches or m or e.get("kind") in ("dispatch", "rereview"))
            and agent in agents
            and build_entry(e, build_kinds=build_kinds)
        ):
            return e, agent
    return None, None


def last_builder(
    r: dict[str, Any],
    card: dict[str, Any],
    agents: Any,
    *,
    canonical_fn: Any,
    commit_builder_fn: Any,
    build_kinds: Any = (),
) -> str | None:
    """Identify the agent that last built this MR from card history, commit trailers, and row agent."""
    d, da = newest_build(card.get("dispatches") or [], agents, canonical_fn=canonical_fn, build_kinds=build_kinds)
    e, ea = newest_build(
        card.get("activity") or [],
        agents,
        launches=True,
        canonical_fn=canonical_fn,
        build_kinds=build_kinds,
    )
    newest, hit = (e, ea) if e and (not d or int(e.get("ts") or 0) > int(d.get("ts") or 0)) else (d, da)
    committer, committed = commit_builder_fn(r, agents)
    if committer and committed > int((newest or {}).get("ts") or 0):
        return str(committer)
    if hit and hit != "agent":
        return str(hit)
    own = as_listed((r.get("agent") or {}).get("type"), agents, canonical_fn=canonical_fn)
    return str(own) if own in agents else None


def builder_last(
    r: dict[str, Any],
    card: dict[str, Any],
    agents: list[str],
    *,
    canonical_fn: Any,
    last_builder_fn: Any,
) -> list[str]:
    """Order `agents` with the last builder moved to the end on a fresh verifier turn."""
    b = canonical_fn(last_builder_fn(r, card, agents)) if fresh_verifier(r) else None
    return sorted(agents, key=lambda a: b is not None and canonical_fn(a) == b)


def rate_limit_handoff(r: dict[str, Any]) -> str | None:
    """Return the scan's out-of-tokens handoff target (`next.agent`), or None."""
    nxt = r.get("next") or {}
    return nxt.get("agent") if nxt.get("agent") and "out of tokens" in (nxt.get("action") or "") else None


def fullsend_route_seq(
    r: dict[str, Any],
    seq: list[tuple[Any, Any]],
    first: Any,
    *,
    fs_pair: tuple[Any, Any],
    canonical_fn: Any,
) -> list[tuple[Any, Any]]:
    """Apply Full send's model preference on non-verifier steps."""
    if first:
        return seq
    handoff = rate_limit_handoff(r)
    if not handoff:
        return [fs_pair, *seq]
    handoff_c, fs_c = canonical_fn(handoff), canonical_fn(fs_pair[0])
    if handoff_c == fs_c:
        return [fs_pair, *(fs_pair if canonical_fn(p[0]) == fs_c and p[1] is None else p for p in seq)]
    head = [p for p in seq if canonical_fn(p[0]) == handoff_c]
    return [*head, fs_pair, *(p for p in seq if p not in head)]


def dispatch_cap(
    rows: list[dict[str, Any]],
    cards: dict[str, Any],
    *,
    opts: dict[str, Any],
    room_fn: Any,
) -> tuple[int, str]:
    """Return `(launches_allowed, skip_reason)` respecting both `max_dispatch` and `max_concurrent_agents`."""
    tick = int(opts["max_dispatch"])
    max_conc = opts.get("max_concurrent_agents")
    free, live = room_fn(rows, cards, max_conc)
    if free is not None and free < tick:
        return int(free), f"dispatch cap: {live} live agent(s), max_concurrent_agents {max_conc}"
    return tick, f"dispatch cap ({tick}) reached this tick"


def plan_pending_interrupted(
    card: dict[str, Any],
    pending: dict[str, Any],
    *,
    sig_val: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Plan handling of an in-flight/interrupted launch record."""
    ts = time.time() if now is None else now
    if ts - pending.get("ts", 0) < 120:
        return {
            "do": "skip",
            "why": "launch may still be starting; waiting for the next scan",
            "recheck_at": pending["ts"] + 120,
        }
    why = "a previous launch was interrupted before its result was recorded"
    prior_question = card.get("forks", {}).get(sig_val) or {}
    if prior_question.get("choice") != FORK[-1] or prior_question.get("done"):
        prior_question = {}
    verdict: dict[str, Any] = {
        "choice": FORK[-1],
        "provider": "rule",
        "confidence": None,
        "human_only": True,
        "ts": prior_question.get("ts") or int(ts),
        "why": why,
    }
    if prior_question.get("ping_key"):
        verdict["ping_key"] = prior_question["ping_key"]
    return {"do": "fork", "sig": sig_val, "why": why, "pending_sig": pending["sig"], "verdict": verdict}


_SIBLING_WAIT_RE = re.compile(
    r"^(?:Waiting on sibling · |deferred: )?stacked on (.+?)(?: \(([#!]\d+)\))?, which an agent "
)


def waiting_on_sibling(text: str | None) -> dict[str, str] | None:
    """Extract structured `{"kind": "sibling", "name": ..., "ref"?: ...}` from a sibling deferral line."""
    if not isinstance(text, str) or not text:
        return None
    m = _SIBLING_WAIT_RE.match(text)
    if not m:
        return None
    out: dict[str, str] = {"kind": "sibling", "name": m.group(1)}
    if m.group(2):
        out["ref"] = m.group(2)
    return out


def wait_state(
    r: dict[str, Any],
    a: dict[str, Any],
    *,
    publication_wait: tuple[str, str] | None = None,
    agent_waits: bool = False,
) -> tuple[str, str]:
    """Compute `(state, status_line)` for a full-send workspace plan entry."""
    nxt, mr = r["next"], r.get("mr") or {}
    if nxt["owner"] in ("parked", "done"):
        return str(nxt["owner"]), ""
    if publication_wait:
        return publication_wait
    if r.get("_deferred") and a.get("why") == r["_deferred"]:
        return "sibling", "Waiting on sibling · " + str(r["_deferred"]).removeprefix("deferred: ")
    if a.get("ask_review") or (
        str(a.get("why")).startswith("diff re-review")
        and a.get("why") != "diff re-review waits for the workspace to resume"
    ):
        return "audit", "Audit blocked · " + str(a.get("why") or "Review the findings")
    if a.get("do") == "rereview" and nxt["owner"] != "ci":
        return "audit", "Checking published changes · Awaiting the audit"
    if a.get("do") == "ci_hold":
        return "ci", "CI outage · " + str(a["why"])
    if (r.get("agent") or {}).get("state") == "working" and not r.get("_watchdog"):
        return "working", ""
    return _wait_state_tail(r, a, nxt, mr, agent_waits=agent_waits)


def _wait_state_tail(
    r: dict[str, Any],
    a: dict[str, Any],
    nxt: dict[str, Any],
    mr: dict[str, Any],
    *,
    agent_waits: bool,
) -> tuple[str, str]:
    if (
        a.get("state") == "human"
        or nxt["owner"] in ("me", "reviewers")
        or agent_waits
        or a.get("do") == "drift"
        or (a.get("verdict") or {}).get("choice") == FORK[-1]
    ):
        return "human", "Decision required · " + str(a.get("why") or nxt["action"])
    if r.get("_mr_inconclusive") or r.get("_stale_forge") or r.get("_card_error"):
        return "other", str(a.get("why", ""))
    if nxt["owner"] == "ci":
        return ("ci", "Waiting on CI · " + str(nxt["action"])) if nxt["step"] == "ci_green" else ("other", str(nxt["action"]))
    if nxt["step"] == "no_conflicts" and mr.get("conflicts"):
        return "conflicts", "Merge conflicts · Resolve against the target branch"
    if nxt["step"] == "verified":
        return "verify", "Waiting for verification · " + str(nxt["action"])
    return "other", ""


def stuck_key(r: dict[str, Any], sig_val: str) -> str:
    """Return the `@stuck:<card>:<sig>` ping key for a workspace."""
    return f"@stuck:{r['card']}:{sig_val}"


__all__ = [
    "as_builder_fix",
    "as_fresh_verifier",
    "as_listed",
    "as_push_turn",
    "as_tryout_builder_fix",
    "build_entry",
    "builder_last",
    "builder_next",
    "commit_builder_from_trailers",
    "dispatch_cap",
    "dispatch_role",
    "fresh_verifier",
    "fullsend_route_seq",
    "last_builder",
    "newest_build",
    "plan_pending_interrupted",
    "rate_limit_handoff",
    "stuck_key",
    "verifier_entry",
    "wait_state",
    "waiting_on_sibling",
]
