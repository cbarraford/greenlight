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
import projects

# Not here, so held: merge-held and any merge step, signoff, promotion, demotion, trust, trust-prompt, and a kind nobody listed.
PHONE_KINDS = frozenset({
    "agent-stalled", "agent-stuck", "agent-waiting", "asked", "auth-outage", "automation-failed", "bughunt-summary", "check-in", "ci-outage",
    "cleanup", "delete-workspace", "forge-outage", "keep-draft", "milestone", "review-request", "review-verdict", "rereview",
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
# What "merge" is about when it's work on a branch: its conflicts, or bringing main in. Not "merge main PR 12" or "merge main-fix"
_MAIN = r"(?:in\s+|from\s+)?(?:the\s+)?(?:latest\s+)?(?:origin/)?(?:main|master)"
_BRANCH = r"(?:\s+(?:branch|one)(?:['’]s)?)?"
_PR = r"(?:(?:the|this|that|my|your)\s+)?(?:(?:(?:pr|mr)s?|(?:pull|merge)\s+requests?)\b(?:\s+[#!]?\d+\b|(?!\s+[#!]?\d))|[#!]\d+\b)"
_ABOUT = r"(?!(?:['’]s)?[ \t]+(?:title|description|body|checks?|comments?|tests?)\b)"  # "then the PR title needs…" orders no merge. Only for words typed: a question stays held
_ALSO = r"(?:" + _BRANCH + r"(?:\s*,\s*|\s+)(?:(?:and|then|plus|also|&)\s+)+|\s+one\s*,\s*)"  # "main and PR 7", "the main one, PR 7"
_WORK = (r"(?:conflicts?|markers?|base|" + _MAIN + r")\b(?![-/]\w|" + _ALSO + _PR + "|" + _BRANCH
         + r"\s+(?:pr|mr|pull|request|[#!]?\d|(?:in)?to\s+(?:the\s+)?(?:prod|release|staging|live|stable)))")
MERGE_BOTH = re.compile(r"\bmerge\s+" + _MAIN + r"\b" + _ALSO + "(?=" + _PR + _ABOUT + ")", re.I)
# An order to land something, in words typed on the phone: "merge PR 5", "land it", "push it to main". Not "merge main", "the merge", "merge conflicts" or a name like "merge-fix"
MAC_TOLD = re.compile(
    MAC_SAY.pattern
    + r"|(?<!\bthe )(?<!\ba )\bmerge\b(?!-(?!(?:when|once|if|after|until|as|on|upon|to|into|and|now|all|it|them|this|that|the|pr|mr|train|queue\s+(?:for|on)|\d+)\b)\w|\s*(?:commits?|queue(?!\s+(?:for|on)\b)|requests?)\b|\s*" + _WORK + r"|\s+(?:the\s+)?two\s+(?:helper|function|file|class|test|method|module|section|list)(?:e?s)\b(?![\'’]))"
    + r"|\b(?:land|ship|squash|approve)\s+(?:it|this|that|them|(?:the|these|those|your)\s+(?:pr|mr|branch|pull|changes?)|pr|mr|[#!]?\d+)\b"
    + r"|\bpush\b[^.;\n]*\b(?:main|master)\b"
    # "the merge queue" is a thing; putting a PR in it lands it
    + r"|(?:\b(?:enable|turn\s+on)|^\W*(?:please\s+)?use)\s+the\s+merge[\s-](?:queue|train)\s+(?:for|on)\s+(?:it\b|this\b(?!\s+\w)|" + _PR + _ABOUT + ")"
    + r"|\b(?:add|put)\s+(?:it|" + _PR + r")\s+(?:to|in|into|on|onto)\s+(?:the\s+)?merge[\s-](?:queue|train)\b",
    re.I,
)
# What a question may ask that is decided on the Mac: a merge, a sign-off, a promotion, trust or money (MAC_ACT), or a yes that outlives this one question (LASTING)
MAC_ACT = re.compile(r"\bmerg(?:e|es|ing)\b|\bsign(?:s|ing)?(?:\s+\S+){0,3}?[\s-]*off\b|\bpromot\w*|\btrust\w*|\b(?:bill(?:ed|ing)|invoices?|credits?|extra usage|upgrad(?:e|es|ing)|"
                     r"pay(?:s|ing|ments?)?|purchas(?:e|es|ing)|buy(?:s|ing)?|spend(?:s|ing)?|(?:add|more) funds|subscri(?:be|ptions?)|charg(?:e|es|ing))\b|"
                     r"[$€£]\s?\d|\d\s?(?:usd|eur|gbp|dollars|euros)\b", re.I)
LASTING = re.compile(r"\b(?:don['’]t|do not|never) (?:ask|show|prompt)|\balways\b|\ballow all\b|\ball edits\b|\bbypass\b|\bauto[ -]?(?:accept|mode)\b|"
                     r"\b(?:for|during) (?:this|the|the rest of (?:this|the)) session\b", re.I)
ASKS = re.compile(r"\?|\b(?:confirm|approve|approval|(?:say|type|reply|answer)\s+(?:with\s+)?[\"'“‘`]?(?:yes|ok|so|go|the word)|(?:want|like) me to|"
                  r"reply and|let me know(?! if (?:(?:any|some)thing|it (?:breaks|fails))\b)|the word|waiting (?:for|on) you|your (?:ok|okay|call|go-ahead))\b", re.I)
# The same in what an agent says rather than asks, where "always" and "approval" are ordinary words too
LANDS = re.compile(MAC_ACT.pattern + r"|\b(?:don['’]t|do not|never) ask|\ballow all\b|\ball edits\b|\bbypass\b|"
                   r"\balways\s+(?:\w+\s+)?(?:allow|accept|approve|let|permit|run|use|skip|say|do|apply|push)\b|\b(?:land|ship|squash|approve)\b|"
                   r"\bpush\b[^.\n]*\b(?:main|master)\b|\b(?:your|for) approval\b", re.I)
NOT_LANDING = re.compile(r"\bmerg(?:e|ing)\s+" + _WORK, re.I)
ASKED_BACK = re.compile(r"\bdid[ \t]+(?:you|we|they|i)[ \t]+merge[ \t]+[\w#]+(?:[ \t]+[#!]?\d+)?\?", re.I)  # only about what was done, not what to do
# A question that only means something with what was said before it: "Proceed?", "Should I go ahead with it now?", "Can you confirm this?".
# It is short, or ends with nothing but these words. Not "Should I start on the docs?"
_BARE = (r"i|we|you|me|us|it|that|this|these|those|them|everything|all|so|now|then|please|just|to|for|with|by|on|your|want|like|have|get|give|be|is|are|"
         r"go|going|go-ahead|ahead|forward|proceed|continue|start|begin|carry|move|do\s+(?:it|that|this|so)|confirm|agree|yes|ok|okay|good|fine|right|alright|a|any|from|objections?|concerns?|plan|"
         r"happy|ready|sound|look|seem|work")
GO_ON = re.compile(r"^(?:\S+\s+){0,2}\S+\?$|\b(?:go ahead|go for it|proceed|continue|start|begin|do (?:it|that|this|so))(?:\s+(?:now|then|please|with (?:it|that|this)))*\s*\?$", re.I)
SAY_SO = re.compile(r"\b(?:should|shall|can|could|may|will|would|do|does|is|are|any|sounds?|looks?)(?:,?\s+(?:" + _BARE + r")\b(?!-))+\s*\?$", re.I)
# Those words can end a question that names what it wants to hear too, and a yes isn't it: "What title do you want?". Only these: "Which one do
# you want?" or "Where should it go?" may offer a merge
OPEN = re.compile(r"(?:so\s+)?(?:(?:what|which)\s+(?:titles?|names?|colou?rs?|words?|wording|labels?|texts?|icons?|fonts?|sizes?|files?|folders?|tests?)\s+(?:should|shall|would|can|could|do|does)"
                  r"|how\s+do\s+you\s+want\s+(?:it|this|that|them)\s+to\s+look)\b"
                  r"(?!.*(?:[,;:—–]|\s-|\b(?:if|say|think|and|or|so|now)\b))", re.I)
# A sentence that waits for a yes without a question mark: "Say go and I'll merge it"
WAITS = re.compile(r"\?|\b(?:say|reply|type|tell me|let me know|confirm|want me|shall|should I|if you|once you|when you|ready (?:to|for)|I(?:['’]ll| will| can)|"
                   r"your (?:go|ok|okay|approval|call|yes|word)|go-ahead|waiting)\b", re.I)
ON_MAC = "This one is answered on your Mac."
NEEDS_CHIEF = "Chief acts on this answer, and Chief can't take this one from the phone. Answer it on your Mac."
MAX_TEXT = 4000
# Include even a missing answer_gen so queued pre-upgrade replies must be reviewed once.
SEEN_FIELDS = (
    "id", "question", "options", "shown", "acts", "key", "kind", "fs_generation",
    "workspaces", "loop_snapshot", "user_reopened", "answer_gen", *decisions.FIELDS,
)


def told(text: str) -> bool:
    """Whether words tell an agent to land something. risky_say reads a clause at a time, so "merge main and PR 7" is put as "merge PR 7"."""
    return asks.risky_say(MERGE_BOTH.sub("merge ", text), pattern=MAC_TOLD)


def _is_merge_step(rec: dict[str, Any]) -> bool:
    if str(rec.get("step") or "").strip().lower() == "merge":
        return True
    return any(isinstance(w, dict) and str(w.get("step") or "").strip().lower() == "merge" for w in rec.get("workspaces") or ())


def seen(rec: dict[str, Any]) -> str:
    """What the phone showed: the words, the answers and what each does, and the commit, goal and step they're about."""
    raw = json.dumps({f: rec.get(f) for f in SEEN_FIELDS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def words_held(question: str, waiting: bool = True) -> str | None:
    """Why this can't be answered in words from the phone, where a bare "yes" would be the Mac's yes: the last sentences that ask, each with
    the one before it, and what its last paragraph waits to hear, count, not all it reported. What waits for you asks in its last sentence,
    however it's put; a finished agent's may only report."""
    question = NOT_LANDING.sub("work", question.strip())
    said = [x for x in re.split(r"(?<=[.!?])\s+|\n+", question) if x.strip()]
    ends = [i for i, x in enumerate(said) if ASKS.search(x) or waiting and i == len(said) - 1][-3:]
    asked = " ".join(x for i in ends for x in said[max(0, i - 1):i + 1])
    return ON_MAC if MAC_ACT.search(asked) or LASTING.search(asked) or _waits_to_land(question) else None


def _waits_to_land(question: str) -> bool:
    """Whether a "go on" would land something, by the last questions, or by what the last paragraph waits to hear without asking."""
    asked = " ".join(re.findall(r"[^.!?\n]*\?", question)[-3:])
    paras = re.split(r"\n\s*\n", ASKED_BACK.sub("work?", question))

    def said(part: str) -> list[str]:
        return [x.strip(" *_`\"'()•-") for x in re.split(r"(?<=[.!?])[*_`\"')]*\s+|\n", part)]
    waits = [x for x in said(paras[-1]) if WAITS.search(x)]
    if any(GO_ON.search(x) or SAY_SO.search(x) and not OPEN.match(x) for part in paras[-2:] for x in said(part)):
        waits += paras[-3:]  # "Next: merge it. Proceed?"
    return any(LANDS.search(s) for s in (asked, *waits))


def _chief_held(rec: dict[str, Any]) -> str | None:
    """Why Chief may not act on an answer to this question, or None: it reads the question too."""
    return NEEDS_CHIEF if words_held(rec["question"]) else None


def held(rec: dict[str, Any], answer: str | None, *, for_chief: bool = False) -> str | None:
    """Why the phone may not give this answer, or None. Asked of every answer, whatever the app offered. None: your own words.
    for_chief: no tick will carry it out, whatever the orchestrator's switch says now."""
    if rec.get("kind") not in PHONE_KINDS or _is_merge_step(rec):
        return ON_MAC
    if answer is None:  # a yes in words is the same yes
        offered = rec.get("shown") or rec.get("options") or ()
        return _chief_held(rec) or next((why for o in offered if (why := held(rec, str(o)))), None)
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
    if any(MAC_LABEL.search(" ".join(label.split())) for label in labels):
        return ON_MAC
    if any(told(text) for text in (*labels, (act or {}).get("say") or "")):
        return ON_MAC
    if not for_chief and decisions.by_tick(picked) and microtick.orchestrator_enabled():
        return None
    if not labels and (why := held(rec, None)):
        return why
    return ON_MAC if told(answer) else _chief_held(rec)


def _projects(rec: dict[str, Any]) -> list[str]:
    """Distinct project names this question belongs to, in order (empty for host-wide or legacy records)."""
    out: list[str] = []
    for item in (rec, *(w for w in (rec.get("workspaces") or ()) if isinstance(w, dict))):
        p = str(item.get("repo") or item.get("project") or "").strip() or projects.project_for_path(item.get("path"))
        if p and p not in out:
            out.append(p)
    return out


def view(rec: dict[str, Any]) -> dict[str, Any]:
    """One question as the phone shows it."""
    acts = rec.get("acts") or []
    labels = rec.get("shown") or rec.get("options") or []
    guess: dict[str, Any] = rec.get("proposal") or {}  # Chief's own, from autonomy.py; only its tier 2 is sure enough to suggest
    projs = _projects(rec)
    return {
        "id": rec["id"], "seen": seen(rec), "kind": rec.get("kind"), "question": rec["question"], "asked": rec["ts"],
        "workspace": rec.get("workspace"), "worktree_id": rec.get("worktree_id"), "goal": rec.get("goal"), "step": rec.get("step"), "mr": rec.get("mr"),
        "project": projs[0] if len(projs) == 1 else None,
        **({"projects": projs} if len(projs) > 1 else {}),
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
        elif r.get("device") == device and r.get("answer_seen", shown) != shown:
            return {"did": "stale", "why": "that question changed or was reopened before it was answered"}
        return r, text
    return decisions.land(find, "inbox", device, shown=shown, relay=lambda r, a: held(r, a, for_chief=True))  # "inbox": the push gate and full send act on an answer you gave, and only on that; land() tells the other screens
