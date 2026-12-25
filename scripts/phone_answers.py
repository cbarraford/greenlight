#!/usr/bin/env python3
"""What a paired phone may see and answer (phone_api.py serves it): the open questions, and one answer bound to the question shown.

The Mac app quotes a question to answer it; a phone names it by id and sends back `seen`, a hash of what was on its screen, so an
answer given to a question that changed since is refused, not applied to the new one. Both end in decisions.land().

What stays on the Mac is decided here, never by the app: PHONE_KINDS and PHONE_ACTS are allowlists, so a new sort of question or
action is refused until someone adds it."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
from typing import Any

import asks
import decisions
import diag
import microtick

# Not here, so held: merge-held and any merge step, signoff, promotion, demotion, fleet-review, trust, trust-prompt, and a kind nobody listed.
PHONE_KINDS = frozenset({
    "agent-stalled", "agent-stuck", "agent-waiting", "asked", "auth-outage", "automation-failed", "bughunt-summary", "check-in", "ci-outage",
    "cleanup", "delete-workspace", "forge-outage", "goal", "keep-draft", "milestone", "review-request", "review-verdict", "rereview",
    "task-due", "task-stalled", "verified", "watch",
})
PHONE_ACTS = frozenset({"tell", "fix", "verify", "fresh", "park", "leave", "narrow", "hint"})  # not accept: a verifier's verdict is accepted on the Mac
MAC_LABEL = re.compile(r"\b(?:merg\w*|sign\w*(?:\s+\S+){0,3}?[\s-]*off|approv\w*|accept\w*|promot\w*|trust\w*|allow\w*)\b", re.I)
MAC_SAY = re.compile(
    asks.RISKY_SAY_RE.pattern
    + r"|\b(?:merge|approve)\s+(?:it|(?:this|the|its)\s+(?:pr|mr|pull|merge))\b|\bchecked-merge\b|\bsign(?:s|ed)?(?:\s+\S+){0,3}?[\s-]*off\b"
    + r"|\b(?:gh\s+pr\s+review|glab\s+mr\s+approve)\b",
    re.I,
)
LAND_IT = (r"|\b(?:land|ship|squash|approve)\s+(?:it|this|that|them|the\s+(?:pr|mr|branch|pull)|pr|mr|[#!]?\d+)\b"
           r"|\bpush\b[^.;\n]*\b(?:main|master)\b")
# An order to land something, in words typed on the phone: "merge PR 5", "land it", "push it to main". Not "merge main", "the merge" or "merge conflicts"
MAC_TOLD = re.compile(
    MAC_SAY.pattern
    + r"|(?<!\bthe )(?<!\ba )\bmerge\b(?!\s*(?:conflicts?|markers?|commits?|queue|base|requests?|(?:in\s+|from\s+)?(?:the\s+)?(?:latest\s+)?(?:origin/)?(?:main|master))\b)"
    + LAND_IT,
    re.I,
)
# What a question may ask that is decided on the Mac: a merge, a sign-off, a promotion, trust or money (MAC_ACT), or a yes that outlives this one question (LASTING)
MAC_ACT = re.compile(r"\bmerg(?:e|es|ing)\b(?!\s+conflicts?\b(?!-))|\bsign(?:s|ing)?(?:\s+\S+){0,3}?[\s-]*off\b|\bpromot\w*|\btrust\w*|\b(?:bill(?:ed|ing)|invoices?|credits?|extra usage|upgrad(?:e|es|ing)|"
                     r"pay(?:s|ing|ments?)?|purchas(?:e|es|ing)|buy(?:s|ing)?|spend(?:s|ing)?|(?:add|more) funds|subscri(?:be|ptions?)|charg(?:e|es|ing))\b|"
                     r"[$€£]\s?\d|\d\s?(?:usd|eur|gbp|dollars|euros)\b", re.I)
LASTING = re.compile(r"\b(?:don['’]t|do not|never) (?:ask|show|prompt)|\balways\b|\ballow all\b|\ball edits\b|\bbypass\b|\bauto[ -]?(?:accept|mode)\b|"
                     r"\b(?:for|during) (?:this|the|the rest of (?:this|the)) session\b", re.I)
ASKS = re.compile(r"\?|\b(?:confirm|approve|approval|(?:say|type|reply|answer)\s+(?:with\s+)?[\"'“‘`]?(?:yes|ok|the word)|want me to|"
                  r"waiting for you|your (?:ok|okay|call|go-ahead))\b", re.I)
# The same, as our own questions put it
MAC_ASK = re.compile(r"\bmerg(?:e|es|ing)\b(?!\s+conflicts?\b(?!-))|\bsign(?:s|ing)?(?:\s+\S+){0,3}?[ -]?off\b|\bpromot\w*|\btrust\w*|\b(?:don['’]t|do not|never) ask|\balways\b|"
                     r"\ballow all\b|\ball edits\b|\bbypass\b|\b(?:billing|credits|extra usage|upgrade)\b", re.I)
LANDS = re.compile(MAC_ASK.pattern + r"|\b(?:land|ship|squash)\b|\bpush\b[^.\n]*\b(?:main|master)\b|\bapprov(?:e|al)\b", re.I)
# A sentence that waits for a yes without a question mark: "Say go and I'll merge it"
WAITS = re.compile(r"\?|\b(?:say|reply|type|tell me|let me know|confirm|want me|shall|should I|if you|once you|when you|ready (?:to|for)|I(?:['’]ll| will| can)|"
                   r"your (?:go|ok|okay|approval|call|yes|word)|go-ahead|waiting)\b", re.I)
ON_MAC = "This one is answered on your Mac."
SET_GOAL, MAX_GOAL = "set a goal", 500  # the choice that means "type one", and how much of it a workspace keeps (dash_rpc.trees.tree_goal)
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


def words_held(question: str, waiting: bool = True) -> str | None:
    """Why this can't be answered in words from the phone, where a bare "yes" would be the Mac's yes: the last sentences that ask, each
    with the one before it, count, not all it reported. What waits for you asks in its last sentence, however it's put; a finished
    agent's may only report. Its last questions count too, and what its last paragraph waits to hear."""
    said = [x for x in re.split(r"(?<=[.!?])\s+|\n+", question) if x.strip()]
    ends = [i for i, x in enumerate(said) if ASKS.search(x) or waiting and i == len(said) - 1][-3:]
    asked = " ".join(x for i in ends for x in said[max(0, i - 1):i + 1])
    asked += " " + " ".join(re.findall(r"[^.!?\n]*\?", question)[-3:])
    last = re.split(r"\n\s*\n", question.strip())[-1]
    waits = [s for s in re.split(r"(?<=[.!?])\s+|\n", last) if WAITS.search(s)]
    return ON_MAC if any(r.search(asked) for r in (MAC_ACT, LASTING, MAC_ASK)) or any(LANDS.search(s) for s in waits[-3:]) else None


def _goal_held(answer: str | None) -> str | None:
    """The same for "what's this workspace for?". Our own question, so only the goal is read: a workspace can be called merge-queue."""
    if answer is not None and answer.strip().casefold() == SET_GOAL:
        return "Type what it should get done."
    if len(answer or "") > MAX_GOAL:
        return f"A goal can be up to {MAX_GOAL} characters."
    return ON_MAC if answer and asks.risky_say(answer, pattern=MAC_TOLD) else None  # an agent works toward it


def _leaves(rec: dict[str, Any], answer: str) -> bool:
    return answer.strip().casefold() in {str(o).casefold() for o in rec.get("options") or ()}


def _set_goal(rec: dict[str, Any], goal: str) -> dict[str, Any] | None:
    """Give its workspace the goal, as the Mac app does. Not recorded unless it's set: then what stopped it is the result."""
    from dash_rpc import source, trees  # noqa: PLC0415
    wid = rec.get("worktree_id") or rec.get("key")
    rows: list[dict[str, Any]] = []
    with contextlib.suppress(OSError, ValueError):  # no scan saved yet
        rows = (source._load_last_json(copy_data=False) or {}).get("rows") or []
    path = next((str(r["path"]) for r in rows if r.get("id") == wid and r.get("path")), str(wid))
    try:
        was = " ".join(str(trees.tree(path)[1].get("comment") or "").split())
        if was and was != " ".join(goal.split()):  # the same one: the first try died before it was recorded
            return {"did": "changed", "why": "it was given a goal since you saw this"}
        trees.tree_goal(path, goal)
    except LookupError:
        return {"did": "gone", "why": "that workspace is no longer there"}
    except Exception as e:  # noqa: BLE001 - whatever its worktree tool raised: say so, and the question stays open
        diag.event("phone", op="goal", ok=False, err=type(e).__name__)
        return {"did": "failed", "why": "The goal couldn't be set. Try again."}
    return None


def held(rec: dict[str, Any], answer: str | None) -> str | None:
    """Why the phone may not give this answer, or None. Asked of every answer, whatever the app offered. None: your own words."""
    if rec.get("kind") not in PHONE_KINDS or _is_merge_step(rec):
        return ON_MAC
    if rec.get("kind") == "goal":
        return _goal_held(answer)
    if answer is None:  # a yes in words is the same yes
        offered = rec.get("shown") or rec.get("options") or ()
        return words_held(rec["question"]) or next((why for o in offered if (why := held(rec, str(o)))), None)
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
    elif answer in (*shown, *native):
        labels.append(answer)
    if i is not None and i < len(native):  # asks.py may reword the caller's own option
        labels.append(str(native[i]))
    if any(MAC_LABEL.search(" ".join(label.split())) for label in labels) or (act and asks.risky_say(act.get("say") or "", pattern=MAC_SAY)):
        return ON_MAC
    if decisions.by_tick(picked) and microtick.orchestrator_enabled():
        return None
    if not labels and (why := held(rec, None)):
        return why
    return ON_MAC if asks.risky_say(answer, pattern=MAC_SAY if labels else MAC_TOLD) else words_held(rec["question"])  # Chief acts on it: it reads the question too


def view(rec: dict[str, Any]) -> dict[str, Any]:
    """One question as the phone shows it."""
    acts = rec.get("acts") or []
    labels = rec.get("shown") or rec.get("options") or []
    if rec.get("kind") == "goal":
        labels = [x for x in labels if x.casefold() != SET_GOAL]  # typing one is how you do that
    guess: dict[str, Any] = rec.get("proposal") or {}  # Chief's own, from autonomy.py; only its tier 2 is sure enough to suggest
    return {
        "id": rec["id"], "seen": seen(rec), "kind": rec.get("kind"), "question": rec["question"], "asked": rec["ts"],
        "workspace": rec.get("workspace"), "project": rec.get("repo"), "worktree_id": rec.get("worktree_id"), "goal": rec.get("goal"), "step": rec.get("step"), "mr": rec.get("mr"),
        "options": [{"label": label, "does": acts[i].get("does") or "" if i < len(acts) else "", "held": held(rec, label)} for i, label in enumerate(labels)],
        "suggest": {k: guess.get(k) for k in ("choice", "agree", "count")} if guess.get("tier") == 2 and guess.get("choice") in labels else None,
        "typed_held": held(rec, None),  # why it can't be answered in your own words, or null
    }


def questions() -> list[dict[str, Any]]:
    """Every open question, the oldest first."""
    return [view(r) for r in decisions.load() if r.get("via") == "ping" and decisions.is_open(r)]


def answer(rec_id: str, shown: str, text: str, device: str) -> dict[str, Any]:
    """Record a phone's answer. {"did": "tick", "said"}: recorded, and carried out by the next tick; "chief": recorded, and Chief acts
    on it next, in the phone's conversation (phone_chief.relay); "stale" / "gone": too late;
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
            if r.get("kind") == "goal" and not _leaves(r, text) and (stopped := _set_goal(r, text)):
                return stopped
        goal[0] = r.get("kind") == "goal"
        return r, text
    goal = [False]
    res = decisions.land(find, "inbox", device, relay=True)  # "inbox": the push gate and full send act on an answer you gave, and only on that
    if goal[0] and res["did"] == "chief":  # it's done already: nothing for Chief to do
        res = {"did": "tick", "id": res["id"], "said": "Left as it is." if _leaves({"options": ["leave it"]}, text) else "Goal set.", "agent": False}
    if res["did"] in ("tick", "chief"):  # on a retry too: the first try may have died before this line, and a second one changes nothing
        import greenlight  # noqa: PLC0415
        greenlight.outbox({"resolve_record": rec_id, "reason": "answered on your phone"})
    return res
