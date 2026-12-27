#!/usr/bin/env python3
"""What a paired phone may see and answer (phone_api.py serves it): the open questions, and one answer bound to the question shown.

The Mac app quotes a question to answer it; a phone names it by id and sends back `seen`, a hash of what was on its screen, so an
answer given to a question that changed since is refused, not applied to the new one. Both end in decisions.land().

What stays on the Mac is decided here, never by the app: PHONE_KINDS and PHONE_ACTS are allowlists, so a new sort of question or
action is refused until someone adds it."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import asks
import decisions
import microtick

# Not here, so held: merge-held and any merge step, signoff, promotion, demotion, fleet-review, trust, trust-prompt, and a kind nobody listed.
PHONE_KINDS = frozenset({
    "agent-stalled", "agent-stuck", "agent-waiting", "asked", "auth-outage", "automation-failed", "bughunt-summary", "check-in", "ci-outage",
    "cleanup", "delete-workspace", "forge-outage", "keep-draft", "milestone", "review-request", "review-verdict", "rereview",
    "task-due", "task-stalled", "verified", "watch",
})
PHONE_ACTS = frozenset({"tell", "fix", "verify", "fresh", "park", "leave", "narrow", "hint"})  # not accept: a verifier's verdict is accepted on the Mac
MAC_LABEL = re.compile(r"\b(?:merg\w*|sign\w*[\s-]*off|approv\w*|accept\w*|promot\w*|trust\w*|allow\w*)\b", re.I)
MAC_SAY = re.compile(
    asks.RISKY_SAY_RE.pattern
    + r"|\b(?:merge|approve)\s+(?:it|(?:this|the|its)\s+(?:pr|mr|pull|merge))\b|\bchecked-merge\b|\bsign(?:s|ed)?[\s-]*off\b"
    + r"|\b(?:gh\s+pr\s+review|glab\s+mr\s+approve)\b",
    re.I,
)
ON_MAC = "This one is answered on your Mac."
NEEDS_CHIEF = "Chief acts on this answer, and Chief isn't on the phone yet. Answer it on your Mac."
MAX_TEXT = 4000
SEEN_FIELDS = (
    "id", "question", "options", "shown", "acts", "key", "kind", "fs_generation",
    "workspaces", "loop_snapshot", "user_reopened", *decisions.FIELDS,
)


def _is_merge_step(rec: dict[str, Any]) -> bool:
    if str(rec.get("step") or "").strip().lower() == "merge":
        return True
    return any(isinstance(w, dict) and str(w.get("step") or "").strip().lower() == "merge" for w in rec.get("workspaces") or ())


def seen(rec: dict[str, Any]) -> str:
    """What the phone showed: the words, the answers and what each does, and the commit, goal and step they're about."""
    raw = json.dumps({f: rec.get(f) for f in SEEN_FIELDS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def held(rec: dict[str, Any], answer: str | None) -> str | None:
    """Why the phone may not give this answer, or None. Asked of every answer, whatever the app offered."""
    if rec.get("kind") not in PHONE_KINDS or _is_merge_step(rec):
        return ON_MAC
    if answer is None:
        return NEEDS_CHIEF
    picked = decisions._pick(dict(rec, picked=None), answer)
    act = decisions.chosen(picked)
    if act and not (act["id"] in PHONE_ACTS or re.fullmatch(r"o\d+", act["id"])):
        return ON_MAC
    native = rec.get("options") or ()
    shown = rec.get("shown") or ()
    i = picked["choice"] if act else decisions.choice(native, answer)
    labels: list[str] = []
    if act:
        labels.append(answer)
        if act.get("label"):
            labels.append(str(act["label"]))
        if (p := picked.get("picked")) is not None and p < len(shown):
            labels.append(str(shown[p]))
    if i is not None and i < len(native):  # asks.py may reword the caller's own option
        labels.append(str(native[i]))
    if any(MAC_LABEL.search(" ".join(label.split())) for label in labels) or (act and asks.risky_say(act.get("say") or "", pattern=MAC_SAY)):
        return ON_MAC
    if not decisions.by_tick(picked) or not microtick.orchestrator_enabled():
        return NEEDS_CHIEF
    return None


def view(rec: dict[str, Any]) -> dict[str, Any]:
    """One question as the phone shows it."""
    acts = rec.get("acts") or []
    labels = rec.get("shown") or rec.get("options") or []
    guess: dict[str, Any] = rec.get("proposal") or {}  # Chief's own, from autonomy.py; only its tier 2 is sure enough to suggest
    return {
        "id": rec["id"], "seen": seen(rec), "kind": rec.get("kind"), "question": rec["question"], "asked": rec["ts"],
        "workspace": rec.get("workspace"), "worktree_id": rec.get("worktree_id"), "goal": rec.get("goal"), "step": rec.get("step"), "mr": rec.get("mr"),
        "options": [{"label": label, "does": acts[i].get("does") or "" if i < len(acts) else "", "held": held(rec, label)} for i, label in enumerate(labels)],
        "suggest": {k: guess.get(k) for k in ("choice", "agree", "count")} if guess.get("tier") == 2 and guess.get("choice") in labels else None,
        "typed_held": held(rec, None),  # why it can't be answered in your own words, or null
    }


def open_records() -> list[dict[str, Any]]:
    """Every open question's record, the oldest first."""
    return [r for r in decisions.load() if r.get("via") == "ping" and decisions.is_open(r)]


def questions() -> list[dict[str, Any]]:
    """Every open question, the oldest first."""
    return [view(r) for r in open_records()]


def answer(rec_id: str, shown: str, text: str, device: str) -> dict[str, Any]:
    """Record a phone's answer. {"did": "tick", "said"}: recorded, and carried out by the next tick; "stale" / "gone": too late;
    "changed": not the question it showed, so nothing was recorded; "held": the Mac's to answer. The same answer again from the
    same phone gets the same result and runs once."""
    def find(recs: list[dict[str, Any]]) -> Any:
        r = next((r for r in recs if r.get("id") == rec_id and r.get("via") == "ping"), None)
        if r is None:
            return {"did": "gone", "why": "that question is no longer there"}
        if r.get("kind") not in PHONE_KINDS or _is_merge_step(r):
            return {"did": "held", "why": ON_MAC}
        if decisions.is_open(r):
            if seen(r) != shown:
                return {"did": "changed", "why": "the question changed since you saw it"}
            if why := held(r, text):
                return {"did": "held", "why": why}
        return r, text
    res = decisions.land(find, "inbox", device, tick_only=True, held_why=NEEDS_CHIEF)  # "inbox": the push gate and full send act on an answer you gave, and only on that
    if res["did"] == "tick":  # on a retry too: the first try may have died before this line, and a second one changes nothing
        import greenlight  # noqa: PLC0415
        greenlight.outbox({"resolve_record": rec_id, "reason": "answered on your phone"})
    return res
