"""Pure lifecycle rule evaluator: goal intent parsing, step checks, and next-step resolution.

Stdlib-only and zero subprocess I/O: all forge/state/model/audit lookups are
injected via the `gl` provider so both `scripts/greenlight.py` monkeypatches
and direct pure unit tests work cleanly.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
import sys
from typing import Any

from .capabilities import (
    AuditMergeContext,
    CheckMergeContext,
    Clock,
    CustomStepContext,
    EvaluatorContext,
    FullSendMergeContext,
    GoalStepContext,
    IntentContext,
    MergeApprovalContext,
    MetadataContext,
    ParkedStepContext,
    StepResultContext,
    ThreadReader,
    VerifyReader,
    today_iso,
)
from .lifecycle import BUILTIN, flag_on, mr_merge_method, opt_val, split_merge

KEEP_DRAFT_RE = re.compile(r"(?<![\w-])(stay|keep|remain)s? (?:a |as )?draft(?![\w-])", re.I)
HOLD_RE = re.compile(r"(?<![\w-])(?:hold|do ?n[o'’]t merge)(?![\w-])", re.I)
AUTOMATION_RE = re.compile(r"\(automation\)", re.I)
REVISIT_RE = re.compile(r"revisit (\d{4}-\d\d-\d\d)", re.I)
AFTER_RE = re.compile(r"\(after [#!](\d+)\)|\bafter [#!](\d+) (?:merges|lands|is merged)\b|\bland [#!](\d+) first\b", re.I)
PARKED_RE = re.compile(r"\(parked\)", re.I)
_PAUSE_HEAD = (
    r"\b(?:pause[ds]?|park(?:ed|s)?|leave|set (?:this |it |the work )?aside|(?:do not|don['’]t) work on (?:this|it|the work))"
    r"(?:\s+(?:this|it|all|the|work|everything|here|for now))*\s+until\b"
)
PAUSE_ON_MR_RE = re.compile(
    _PAUSE_HEAD + r"(?:(?!\.\s)[^;\n])*?(?:[!#]|merge_requests/|pull/)(\d+)\b(?:(?!\.\s)[^;\n])*?\b(?:merg|land)", re.I
)
PLAIN_PAUSE_RE = re.compile(
    f"({_PAUSE_HEAD})"
    r"\s+(?:(?:the\s+)?(?:PR|MR|pull request|merge request)\s+)?(?:[!#]|\S*?(?:merge_requests|pull)/)(\d+)"
    r"""\s+(?:(?:is|has|has been|gets|got|was)\s+)?(?:merge[ds]?|land(?:s|ed)?)\b(?:([ \t]+and\b)|[.!]?)(?=\s|$|[,;:)\]}"'”’`])""",
    re.I,
)
INTENTS: dict[str, tuple[str, float]] = {
    "is_held": ("Does the goal tell the bot to hold off merging this PR/MR: hold, don't merge, wait for something "
                "or someone before merging, or ask first?", 0.6),
    "stay_draft": ("Does the goal say to keep the PR/MR as a draft, not mark it ready for review?", 0.6),
    "is_parked": ("Does the goal say to park this work: set it aside, pause it, put it on ice, don't work on it for now?", 0.85),
    "revisit": ("Does the goal say to leave this work alone until a particular later date?", 0.7),
}
MONTHS: list[str] = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DAYS: list[str] = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
ISSUE_GOAL_RE = re.compile(r"^Merge MR for #(\d+)")
GOAL_MET_RE = re.compile(r"^Goal met:", re.I)
PLAN_RE = re.compile(r"^Plan:")
STATUS_LINE_RE = re.compile(r"dispatched \d{4}-\d\d-\d\d")
OWNERS: list[str] = ["me", "greenlight", "agent", "working", "ci", "reviewers", "author", "dependency", "local", "parked", "done"]

_DEP_REF = r"(?:(?:the\s+)?(?:PR|MR|issue)s?\s+)?[!#](\d+)"
BUILDS_ON_WAIT_RE = re.compile(
    rf"(?:\b(?:builds?\s+on|depends?\s+on|blocked\s+(?:on|by))\s+(?P<refs>{_DEP_REF}(?:\s*(?:,|and|&)\s*{_DEP_REF})*)\s*[:;\-–—]?\s*)?"
    rf"\bwait(?:ing)?\s+(?:for|until)\s+(?P<wait>(?:both|all|\d+|{_DEP_REF})[^.;\n]*?\b(?:merg\w*|land\w*)\b(?:,?\s*then\s+rebase\b[^.;\n]*)?)[.!]?",
    re.I,
)
_DEP_REFS = rf"(?:both\s+)?{_DEP_REF}(?:\s*(?:,\s*(?:and\s+)?|\band\s+|&\s*){_DEP_REF})*"
_DEP_LANDS = rf"{_DEP_REFS}\s+(?:to\s+)?(?:(?:is|are|has|have|be|been|gets?|got)\s+)*(?:merge[ds]?|land(?:s|ed)?)\b"
_DEPENDS_RE = re.compile(  # "once !9 is green" or "waiting on !9 CI" may well be about its own MR: those need a merge or a landing
    rf"\b(?:builds?\s+on|depend(?:s|ing)?\s+on|blocked\s+(?:on|by)|stacked\s+on|on\s+top\s+of)\s+(?:{_DEP_LANDS}|{_DEP_REFS})"
    rf"|\b(?:after|once|until|wait(?:s|ing)?\s+(?:for|on))\s+{_DEP_LANDS}(?:\s+(?:and|&)\s+{_DEP_LANDS})*"
    rf"|\(after\s+{_DEP_REFS}\s*\)",
    re.I,
)
VERIFY_MAX_ROUNDS = 3


def unresolved(mr: dict[str, Any]) -> list[dict[str, Any]]:
    """Discussions with a resolvable, unresolved first note."""
    return [
        d for d in mr.get("_discussions", [])
        if d["notes"] and d["notes"][0].get("resolvable") and not d["notes"][0].get("resolved")
    ]


def awaiting_me(d: dict[str, Any], *, me: str) -> bool:
    """True when an unresolved thread's last word isn't `me`."""
    return bool(d["notes"][-1]["author"]["username"] != me)


def thread_line(d: dict[str, Any]) -> str:
    """`'author, file:line: "first line"'` for one discussion."""
    n = d["notes"][0]
    pos = n.get("position") or {}
    where = pos.get("new_path") or pos.get("old_path")
    where = where and f"{where}:{pos.get('new_line') or pos.get('old_line') or ''}".rstrip(":")
    text = next((line.strip() for line in (n.get("body") or "").splitlines() if line.strip()), "")
    text = text[:160] + "…" * (len(text) > 160)
    return ", ".join(filter(None, [n["author"].get("login") or n["author"]["username"], where])) + (f': "{text}"' if text else "")


def said(ws: dict[str, Any], mr: dict[str, Any], publish: bool = False) -> str:
    """User-written goal text minus the MR's copied title (failing safe on markers)."""
    title = (mr.get("title") or "").strip()
    raw_texts = (ws.get("comment", ""),) if ws.get("_goal_backfill") else (ws.get("goal", ""), ws.get("comment", ""))
    texts = list(dict.fromkeys(t for t in raw_texts if t))
    markers = "hold|parked|automation|do ?n[o'’]t merge" if publish else "hold|do ?n[o'’]t merge"
    if title and not re.search(rf"(?:\(|[—–-]\s*)\s*(?:{markers})\b", title, re.I):
        header = re.compile(
            rf"^((?:Merge|Review)\s+[#!]\d+:\s*){re.escape(title)}(?=[.!?]?(?:$|\n)|\s+\((?!until\b)|\s+[—–-]\s+)", re.I
        )
        texts = [header.sub(r"\1", t, count=1) for t in texts]
    return "\n".join(texts)


def publish_stop(ws: dict[str, Any], mr: dict[str, Any] | None = None) -> bool:
    """True when the goal holds, parks, or automates a push."""
    text = said(ws, mr if mr is not None else ws.get("mr") or {}, publish=True)
    return any(rx.search(text) for rx in (HOLD_RE, PARKED_RE, AUTOMATION_RE))


def _parse_month_day(m: re.Match[str], today: dt.date) -> dt.date | None:
    a, b = (m[1], m[2]) if m[1][:3] in MONTHS else (m[2], m[1])
    years: list[int] | range = [int(m[3])] if m[3] else range(today.year, today.year + 9)
    for year in years:
        try:
            d = dt.date(year, MONTHS.index(a[:3]) + 1, int(b))
        except ValueError:
            continue
        if m[3] or d >= today:
            return d
    return None


def _parse_offset(m: re.Match[str], today: dt.date) -> dt.date:
    n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(m[1]) or int(m[1])
    if m[2] == "month":
        year, month = today.year + (today.month - 1 + n) // 12, (today.month - 1 + n) % 12 + 1
        return dt.date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
    return today + dt.timedelta(days=n * {"day": 1, "week": 7}[m[2]])


def _parse_next_after(m: re.Match[str], today: dt.date) -> dt.date | None:
    base = when(m[2], today)
    if not base:
        return None
    d = dt.date.fromisoformat(base)
    return d + dt.timedelta(days=(DAYS.index(m[1]) - d.weekday()) % 7 or 7)


def _parse_weekday(m: re.Match[str], today: dt.date) -> dt.date:
    ahead = (DAYS.index(m[1]) - today.weekday()) % 7 or 7
    return today + dt.timedelta(days=ahead)


def when(text: str, today: dt.date | None = None) -> str | None:
    """The first date mentioned in a goal, as YYYY-MM-DD, or None."""
    t, ref_day = text.lower(), today or dt.date.today()
    found: list[tuple[int, str | None]] = []

    def add(pattern: str, parse: Any) -> None:
        for m in re.finditer(pattern, t):
            try:
                d = parse(m)
                found.append((m.start(), d.isoformat() if d else None))
            except ValueError:
                found.append((m.start(), None))

    mon = "|".join(MONTHS)
    absolute = rf"(?:\d{{4}}-\d\d-\d\d|(?:{mon})[a-z]*\.? \d{{1,2}}(?:st|nd|rd|th)?(?:,? \d{{4}})?|\d{{1,2}}(?:st|nd|rd|th)? (?:{mon})[a-z]*(?:,? \d{{4}})?)"
    add(r"\b(\d{4})-(\d\d)-(\d\d)\b", lambda m: dt.date(int(m[1]), int(m[2]), int(m[3])))
    add(rf"\bnext ({'|'.join(DAYS)}) after (?:the )?({absolute})", lambda m: _parse_next_after(m, ref_day))
    add(rf"\b({mon})[a-z]*\.? (\d{{1,2}})(?:st|nd|rd|th)?\b(?:,? (\d{{4}}))?", lambda m: _parse_month_day(m, ref_day))
    add(rf"\b(\d{{1,2}})(?:st|nd|rd|th)? ({mon})[a-z]*\b(?:,? (\d{{4}}))?", lambda m: _parse_month_day(m, ref_day))
    add(r"\btomorrow\b", lambda _m: ref_day + dt.timedelta(days=1))
    add(r"\bin (\d{1,3}|a|one|two|three) (day|week|month)s?\b", lambda m: _parse_offset(m, ref_day))
    add(r"\bnext week\b", lambda _m: ref_day + dt.timedelta(days=7 - ref_day.weekday()))
    add(rf"\b(?:next|on|until|till|after) ({'|'.join(DAYS)})\b", lambda m: _parse_weekday(m, ref_day))
    chosen = min(found, key=lambda item: item[0], default=(len(t), None))[1]
    if chosen and re.match(r"^\s*(?:until\s+)?after\s+", t):
        return (dt.date.fromisoformat(chosen) + dt.timedelta(days=1)).isoformat()
    return chosen


def goal_clauses(text: str) -> list[str]:
    """Split separate instructions, keeping month abbreviations such as `Dec. 3` together."""
    return re.split(
        r"[;\n]|(?<=[!?])\s+|(?<=\.)\s+(?!\d)|"
        r",\s+(?=(?:and|but|come back|revisit|return to|resume|pick (?:this )?up)\b)|"
        r"\band\s+(?=(?:revisit|check|review)\b)",
        text,
        flags=re.I,
    )


def work_resumes_on(text: str, *, when_fn: Any = when) -> str | None:
    """A date that explicitly ends a work pause, rather than a deadline or status check."""
    mon = "|".join(MONTHS)
    date_head = rf"(?:\d{{4}}-\d\d-\d\d|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{mon})|(?:{mon})[a-z]*\.?\s+\d|tomorrow|next\s+\w+|in\s+(?:\d+|a|one|two|three)\s+(?:day|week|month)|{'|'.join(DAYS)})"
    conditional_pause = False
    for part in goal_clauses(text):
        if m := re.search(r"\b(?:pause|park|hold|leave|set (?:this |it |the work )?aside|(?:do not|don['’]t) work on (?:this|it|the work))\b[^.;\n]*?\buntil\b", part, re.I):
            if re.search(r"\bmerg(?:e|ing)\b", m.group(), re.I):
                continue
            tail = part[m.end():].strip()
            if re.match(rf"^(?:(?:on|after)\s+)?{date_head}", tail, re.I) and (d := when_fn("until " + tail)):
                return d
            conditional_pause = True
        if m := re.search(r"\b(?:resume(?: work)?|restart(?: work)?|come back(?: to (?:it|this|work))?|return to (?:it|this|work)|revisit(?: (?:it|this|work))?)\b", part, re.I):
            status_check = re.search(r"\b(?:to (?:check|review)(?: (?:its|the|our))? (?:status|progress)|for (?:a )?status (?:check|update)|status (?:check|update))\b", part, re.I)
            if conditional_pause or status_check:
                continue
            tail = part[m.end():].strip()
            if re.match(rf"^(?:on|by|after)\s+{date_head}|^{date_head}", tail, re.I) and (d := when_fn(tail)):
                return d
    return None


def paused_on_mr(text: str | None) -> int | None:
    """The MR number a goal pauses work on (`pause until !12 merges`), or None."""
    m = PAUSE_ON_MR_RE.search(text or "")
    return int(m[1]) if m else None


def own_mr_ref(text: str | None) -> int | None:
    """The first `!N` a GitLab workspace's comment names as its own MR, skipping the ones it only waits for: `(after !5)`."""
    for clause in (_DEPENDS_RE, PAUSE_ON_MR_RE, AFTER_RE):  # whole lists first: the other two stop at one ref
        text = clause.sub(" ", text or "")
    m = re.search(r"!(\d+)", text or "")
    return int(m[1]) if m else None


def without_pause(text: str | None, n: int) -> str:
    """Remove plain `pause until !n merges` instructions once `!n` has resolved."""
    src = text or ""

    def cut(m: re.Match[str]) -> str:
        if int(m[2]) != n:
            return m[0]
        verb = r"(?:ship|merge|push|deploy)\s+"
        simple = r"run the tests|resume work"
        next_step = rf"(?:then|{simple}|{verb}(?:it|this|to\s+[\w/.-]+))\b"
        end = rf"(?=\s*(?:[!?,;]|$|\.(?:\s*$|\s+{next_step})))"
        action = rf"\s+(?:then\s+)?(?:{verb}(?:it|this|to\s+[\w/.-]+{end})|{simple})\b"
        if m[3] and not re.match(action, src[m.end():], re.I):
            return m[1]
        return " "

    out = PLAIN_PAUSE_RE.sub(cut, src)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def strip_resolved_builds_on(ws: dict[str, Any], mr: dict[str, Any] | None, text: str, *, ref_resolved_fn: Any) -> str:
    """Remove resolved dependency-wait clauses once all referenced PRs/MRs/issues are closed/merged."""
    if not text or PARKED_RE.search(text) or (mr and mr.get("state") in ("merged", "closed")):
        return text
    forge, project = ws.get("forge"), ws.get("project")
    if not project:
        return text

    def _cut(m: re.Match[str]) -> str:
        refs = [(sig, int(n)) for sig, n in re.findall(r"([!#])(\d+)", m.group(0))]
        if not refs:
            return m.group(0)
        return " " if all(ref_resolved_fn(forge, project, sig, n) for sig, n in refs) else m.group(0)

    out = BUILDS_ON_WAIT_RE.sub(_cut, text)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def mr_pause(ws: dict[str, Any], mr: dict[str, Any] | None, text: str, *, mr_state_fn: Any) -> tuple[int, Any] | None:
    """`(n, state)` when the goal pauses work until MR `n` merges, else None."""
    if PARKED_RE.search(text) or (mr and mr.get("state") in ("merged", "closed")) or not (n := paused_on_mr(text)):
        return None
    return n, (mr_state_fn(ws.get("forge"), ws["project"], n) or {}).get("state")


def _strip_resolved_pauses(ws: dict[str, Any], mr: dict[str, Any] | None, text: str, *, mr_state_fn: Any) -> tuple[str, tuple[int, Any] | None]:
    pause = mr_pause(ws, mr, text, mr_state_fn=mr_state_fn)
    while pause and pause[1] in ("merged", "closed"):
        rest = without_pause(text, pause[0])
        if rest == text:
            break
        text = rest
        if not (other := paused_on_mr(text)) or other == pause[0]:
            break
        pause = mr_pause(ws, mr, text, mr_state_fn=mr_state_fn)
    return text, pause


def _extract_model_revisit_date(text: str, *, when_fn: Any) -> str | None:
    parts = goal_clauses(text)
    cues = [re.search(r"\b(?:revisit|come back|return to|resume|pick (?:this )?up|until)\b", part, re.I) for part in parts]
    dated = []
    for part, cue in zip(parts, cues):
        if not cue:
            continue
        suffix = part[cue.end():]
        d = when_fn(suffix) or when_fn(part[cue.start():])
        if not d and not re.search(r"\b(?:later|after|in|next|on|until|by)\b", suffix, re.I):
            d = when_fn(part[:cue.start()])
        dated.append(d)
    return next((d for d in dated if d), None) or (when_fn(text) if not any(cues) and len(parts) == 1 else None)


def _confirm_model_stop(
    text: str,
    k: str,
    asked_q: dict[str, Any],
    pause: tuple[int, Any] | None,
    *,
    decide_mod: Any,
) -> bool:
    key, question, threshold = f"{k}_confirm", asked_q, INTENTS[k][1]
    if k == "is_parked" and pause and pause[1] in ("merged", "closed"):
        key, threshold = "independent_park", 1 - threshold
        question = {
            **question,
            "question": "A dependency has resolved. Does the remaining goal independently "
                        "ask to stop work, for example pending approval or another condition?",
        }
    again = decide_mod.batch(text, {key: question}).get(key)
    return not (again and again["provider"] != "local" and again["prob"] < threshold)


def _apply_model_intents(
    text: str,
    out: dict[str, Any],
    pause: tuple[int, Any] | None,
    *,
    decide_mod: Any,
    when_fn: Any,
) -> None:
    asked = {
        k: {"type": "bool", "question": q, "context": "The goal a user wrote for a coding workspace; a PR/MR title in it is a name, not an instruction."}
        for k, (q, _) in INTENTS.items()
        if not out.get("revisit_date" if k == "revisit" else k)
    }
    got = decide_mod.batch(text, asked) if asked else {}
    for k, a in got.items():
        if a["provider"] == "local" or a["prob"] < INTENTS[k][1]:
            continue
        if k == "revisit":
            out["revisit_date"] = _extract_model_revisit_date(text, when_fn=when_fn)
        elif k not in ("is_held", "is_parked") or _confirm_model_stop(text, k, asked[k], pause, decide_mod=decide_mod):
            out[k] = True


def intents(ws: dict[str, Any], mr: dict[str, Any] | None = None, *, gl: IntentContext) -> dict[str, Any]:
    """Parse goal intents (`is_held`, `stay_draft`, `is_parked`, `revisit_date`, optional `paused_on`)."""
    if "_intents" in ws:
        return ws["_intents"]
    text = said(ws, mr or {})
    text, pause = _strip_resolved_pauses(ws, mr, text, mr_state_fn=gl.mr_state)
    text = strip_resolved_builds_on(ws, mr, text, ref_resolved_fn=gl._ref_resolved)
    revisit_m = REVISIT_RE.search(text)
    out: dict[str, Any] = {
        "is_held": bool(HOLD_RE.search(text)),
        "stay_draft": bool(KEEP_DRAFT_RE.search(text)),
        "is_parked": bool(PARKED_RE.search(text)),
        "revisit_date": revisit_m[1] if revisit_m else None,
    }
    decide_mod = gl._mod("decide")
    model_on = decide_mod.configured() != "local"
    prior = ws.get("_revisit") or {}
    if model_on and not out["revisit_date"] and prior.get("text") == text:
        out["revisit_date"] = prior.get("date")
    if not model_on:
        ws.pop("_revisit", None)
    if text.strip() and model_on:
        _apply_model_intents(text, out, pause, decide_mod=decide_mod, when_fn=gl.when)
    if model_on and not out["revisit_date"]:
        out["revisit_date"] = work_resumes_on(text, when_fn=gl.when)
    resumes_work = bool(out["revisit_date"] and work_resumes_on(text, when_fn=gl.when) == out["revisit_date"])
    if prior.get("text") == text and prior.get("date") == out["revisit_date"]:
        resumes_work = bool(prior.get("resumes_work", resumes_work))
    if resumes_work and not PARKED_RE.search(text) and not re.search(r"\bindefinitely\b|until (?:I|you) unpark", text, re.I):
        out["is_parked"] = False
    if pause:
        out["paused_on"] = pause
    ws["_intents"] = out
    if out["revisit_date"]:
        ws["_revisit"] = {"text": text, "date": out["revisit_date"], "resumes_work": resumes_work}
    return out


def full_send_may_merge(ws: dict[str, Any], mr: dict[str, Any], proj: str, checks: list[str], *, gl: FullSendMergeContext) -> bool:
    """True when Full Send is allowed to take the merge on behalf of the user."""
    if not checks or not gl._full_send_is_member(ws):
        return False
    default = mr.get("_default_branch") or gl._repo_default_branch(ws.get("path"))
    if not default or mr.get("target_branch") != default:
        return False
    main = gl.repo_main(proj)
    trust_mod = gl._mod("trust")
    snap, ok = trust_mod.trusted(main) if main else (None, False)
    held = snap and not ok and ((snap.get("lifecycle") or trust_mod.LIFECYCLE) in (snap.get("files") or {})
                                or (snap.get("config") or {}).get("lifecycle"))  # a custom lifecycle.doc, or the config's knobs
    return not held


def _check_custom_check(name: str, req: str, want: str, own: str, mr: dict[str, Any] | None) -> tuple[str, str, Any] | None:
    hits = [c for c in (mr.get("_checks") or []) if c.get("name") == want] if mr else []
    if any(c.get("status") in ("success", "skipped") for c in hits):
        return None
    if any(c.get("status") in ("running", "pending", "queued", "in_progress", "created") for c in hits):
        return "ci", f"{name}: check `{want}` running", None
    pipe_st = (mr.get("head_pipeline") or {}).get("status") if mr else None
    if not hits and pipe_st in ("running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"):
        return "ci", f"{name}: waiting for check `{want}`", None
    return own or "agent", f"{name}: {req} (check `{want}` has not passed)", None


def check_custom(step: str, mr: dict[str, Any] | None, ws: dict[str, Any], *, gl: CustomStepContext) -> tuple[str, str, Any] | None:
    """Evaluate a repo's own custom stage: `label=x`, `check=name`, or `signoff`."""
    proj = ws["project"]
    stage = next(s for s in gl.lifecycle_doc(proj)["stages"] if s["key"] == step)
    name, req = step.replace("_", " "), stage["req"] or "done?"
    done, own = stage["done"], stage.get("owner") or ""
    if done.startswith("label="):
        label = done[6:]
        return None if mr and label in mr.get("labels", []) else (own or "agent", f"{name}: {req} (add the label `{label}` when it's met)", None)
    if done.startswith("check="):
        return _check_custom_check(name, req, done[6:], own, mr)
    ws_branch, mr_branch = ws.get("branch") or "", (mr or {}).get("source_branch") or ""
    ref_id = str(mr["iid"]) if mr else f"@{ws_branch or ws.get('name') or 'branch'}"
    so = gl.signoffs()
    keys = ([f"{proj}#{mr['iid']}"] if mr else []) + [
        f"{proj}@{b}" for b in dict.fromkeys((mr_branch, ws_branch, "" if mr else ref_id[1:])) if b
    ]
    if any(step in so.get(k, []) for k in keys):
        return None
    return own or "me", f"{name}: {req} Sign it off?", ["python3", str(gl.HERE / "greenlight.py"), "signoff", proj, ref_id, step]


def check_verify(proj: str, mr: dict[str, Any], workspace: Any = None, *, gl: VerifyReader) -> tuple[str, str, Any] | None:
    """Evaluate the built-in `verified` step."""
    v = gl.verify_status(proj, mr["iid"], mr.get("sha"), workspace)
    if v and v["phase"] == "verify" and v.get("verdict") == "pass" and (carry := gl._carry_verify(proj, mr, workspace)):
        if carry == "wait":
            return "ci", "waiting on CI: a green run carries the verified pass over the rebase (the change is the same line for line)", None
        v = gl.verify_status(proj, mr["iid"], mr.get("sha"), workspace)
    if not v:
        return "agent", "Verify changes end to end (fresh verifier)", None
    if v["phase"] == "pass":
        return None
    if v.get("pins_changed"):
        return "agent", "Verify required scenarios (fresh verifier)", None
    raw_grade = v.get("grade")
    grade: dict[str, Any] = raw_grade if isinstance(raw_grade, dict) else {}
    gtag = f" [grade {grade['average']:.2f}/5]" if isinstance(grade.get("average"), int | float) else ""
    why = v.get("summary") or grade.get("reason") or (v.get("defects") or ["see the verification evidence"])[0]
    if v["phase"] == "escalated":
        if v["verdict"] == "uncertain":
            return "me", f"verifier uncertain{gtag}: {why}", None
        return "me", f"verification failed {v['round']}/{VERIFY_MAX_ROUNDS} rounds{gtag}: {why}", None
    if v["phase"] == "fix" and v.get("verdict") == "uncertain":
        return "agent", f"Prove what the verifier couldn't (full send){gtag}: {'; '.join(v.get('unproven') or [])[:300]}", None
    if v["phase"] == "fix":
        return "agent", f"Fix verification defects (round {v['round']}/{VERIFY_MAX_ROUNDS}){gtag}: {why}", None
    if v["verdict"] == "pass":
        return "agent", f"Re-verify changes (new commits since verified {(v.get('sha') or '')[:7]})", None
    return "agent", f"Re-verify after fixes (round {v['round'] + 1}/{VERIFY_MAX_ROUNDS})", None


def check_pipeline(mr: dict[str, Any]) -> tuple[str, str, Any] | None:
    st = (mr.get("head_pipeline") or {}).get("status")
    if st in (None, "success", "manual", "skipped"):
        return None
    if st in ("running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"):
        return "ci", f"pipeline {st}", None
    return "agent", f"Fix CI (pipeline {st}: {mr['head_pipeline']['web_url']})", None


def check_threads(mr: dict[str, Any], *, gl: ThreadReader) -> tuple[str, str, Any] | None:
    ds = gl.unresolved(mr)
    todo = [d for d in ds if gl.awaiting_me(d)]
    if ds and not todo:
        return "reviewers", f"{len(ds)} thread{'s' * (len(ds) != 1)} answered, waiting on reviewer re-review", None
    if todo or mr.get("blocking_discussions_resolved") is False:
        return "agent", f"Resolve MR Threads ({len(todo) or 'GitLab says some'} unresolved)", None
    return None


def _check_review_bot(mr: dict[str, Any], proj: str, github: bool, upd: list[str], *, gl: MetadataContext) -> tuple[str, str, Any] | None:
    bot = gl.repo_bot(proj)
    if not bot:
        return None
    assignees = {u["username"] for u in mr["assignees"]}
    reviewers = {u["username"] for u in mr["reviewers"]}
    if bot in assignees and bot in reviewers:
        return None
    flags = (["--add-assignee", bot, "--add-reviewer", bot] if github else ["--assignee", f"+{bot}", "--reviewer", f"+{bot}"])
    return "greenlight", f"assign {bot} as assignee + reviewer", upd + flags


def _check_milestone(mr: dict[str, Any], milestone: dict[str, Any] | None, upd: list[str]) -> tuple[str, str, Any] | None:
    if mr.get("milestone"):
        return None
    if not milestone:
        return "me", "which milestone? latest active release is ambiguous", None
    return "greenlight", f"set milestone {milestone['title']}", upd + ["--milestone", milestone["title"]]


def check_metadata(step: str, mr: dict[str, Any], ws: dict[str, Any], milestone: dict[str, Any] | None, *, gl: MetadataContext) -> tuple[str, str, Any] | None:
    """Build the forge edit for review assignment, milestone, or draft transition."""
    iid, proj = mr["iid"], ws["project"]
    github = ws.get("forge") == "github"
    repo_ref = gl.forge_repo(proj)
    upd = ["gh", "pr", "edit", str(iid), "-R", repo_ref] if github else ["glab", "mr", "update", str(iid), "-R", repo_ref]
    if step == "review_bot":
        return _check_review_bot(mr, proj, github, upd, gl=gl)
    if step == "milestone":
        return _check_milestone(mr, milestone, upd)
    if not mr["draft"]:
        return None
    ready = ["gh", "pr", "ready", str(iid), "-R", repo_ref] if github else upd + ["--ready"]
    if gl.intents(ws, mr)["stay_draft"]:
        return "me", "goal says keep draft but everything else is green: take it out of draft?", ready
    if not gl.repo_auto_ready(gl.lifecycle_opts(proj)) and not gl._full_send_is_member(ws):
        return "me", "everything is green: mark ready for review?", ready
    return "greenlight", "mark ready for review", ready


def _blockers(mr: dict[str, Any], project: str) -> str:
    """The open MRs GitLab says block this one: "!3" in `project`, "acme/other!3" in another."""
    def name(proj: str, iid: Any) -> str:
        if not proj:
            return f"!{iid} in another project"  # GitLab didn't say which
        return f"!{iid}" if proj.lower() == project.lower() else f"{proj}!{iid}"
    refs, iids = mr.get("_blocked_by_refs") or [], mr["_blocked_by"]
    # fewer refs than MRs: cached by a version that left some out
    return ", ".join([name(p, i) for p, i in refs] if len(refs) == len(iids) else [f"!{i}" for i in iids])


def blocked_merge(mr: dict[str, Any], opts: Any, project: str = "") -> tuple[str, str, Any]:
    st = mr.get("detailed_merge_status")
    if st == "need_rebase":
        if flag_on(opts, "auto_rebase"):
            return "agent", "Rebase Branch (behind target branch)", None
        return "me", "GitLab needs a rebase to merge (no conflict): rebase it?", None
    if st in ("ci_must_pass", "ci_still_running", "checking", "unchecked", "preparing"):
        return "ci", f"merge status {st}", None
    if st == "in_merge_queue":
        return "ci", "in GitHub's merge queue", None
    if st == "merge_request_blocked" and mr.get("_blocked_by"):
        return "dependency", f"waiting on {_blockers(mr, project)} to merge first", None
    if st == "blocked_status":
        return "me", "GitHub blocks the merge (branch protection): check the PR", None
    return "me", f"not mergeable: {st}", None


def audited_merge(ws: dict[str, Any], mr: dict[str, Any], merge: list[str], *, full_send: bool = False, gl: AuditMergeContext) -> tuple[str, str, Any]:
    """Pin both reviewed head and audited base for any unattended merge route."""
    if why := gl._mod("fullsend").peer_hold({**ws, "mr": mr}):
        return "dependency", f"waiting on another host: {why}", None
    proj, iid, base = ws["project"], mr["iid"], mr.get("target_branch")
    github = ws.get("forge") == "github"
    v = gl._audit_merge_verdict(ws, mr)
    if why := v.get("peer_hold"):
        return "dependency", f"waiting on another host: {why}", None
    if v.get("closed"):
        return "done", "already merged or closed", None
    pin = (
        [sys.executable, str(gl.HERE / "audit.py"), "checked-merge", "github" if github else "gitlab",
         proj, str(iid), base, mr["sha"], v["target_oid"], *merge]
        if mr.get("sha") and base and v.get("target_oid") else None
    )
    if v.get("pending"):
        return "ci", f"automerge waits on the semantic audit of {(mr.get('sha') or '')[:8]}", merge
    if pin and not v.get("ok") and gl._mod("yolo").assumed_good({**ws, "mr": mr, "next": {"step": "merge"}}, v):
        return "greenlight", "merge (YOLO: every try used up, assumed good) (full send)", pin
    if not v.get("ok") or not pin:
        manual_pin = merge + ["--match-head-commit" if github else "--sha", mr["sha"]] if mr.get("sha") else merge
        return "me", f"automerge held by the semantic audit: {gl._audit_summary(v)}. Merge anyway?", pin or manual_pin
    via = " (full send)" if full_send else ""
    return "greenlight", f"merge (semantic audit passed){via}", pin


def merge_approval(ws: dict[str, Any], mr: dict[str, Any], opts: Any, merge: list[str], *, gl: MergeApprovalContext) -> tuple[str, str, Any]:
    """Decide who may merge after forge, hold, and base checks pass."""
    proj = ws["project"]
    keys = [s["key"] for s in gl.lifecycle_doc(proj)["stages"]]
    before = keys[:keys.index("merge")] if "merge" in keys else keys
    checks = [k for k in before if k not in BUILTIN or k == "verified"]
    if not gl.repo_human_approval(opts) or set(mr.get("_approved_by", [])) - {gl._me(), gl.repo_bot(proj)}:
        if gl.repo_auto_merge(opts):
            return audited_merge(ws, mr, merge, gl=gl)
        if gl._full_send_may_merge(ws, mr, proj, checks):
            return audited_merge(ws, mr, merge, full_send=True, gl=gl)
        return "me", "approved and mergeable: merge it?", merge

    if flag_on(opts, "automerge") and gl.repo_auto_merge(opts) and checks:
        return audited_merge(ws, mr, merge, gl=gl)

    explicit = opt_val(opts, "human_approval").strip().lower() == "true"
    yours = not gl.approvals_needed(mr) and not explicit
    if yours and gl._full_send_may_merge(ws, mr, proj, checks):
        return audited_merge(ws, mr, merge, full_send=True, gl=gl)
    if flag_on(opts, "solo"):
        return "me", "mergeable, and nobody else reviews this repo: review it, then merge?", merge
    if not yours:
        return "reviewers", "mergeable but no human approval yet (only a bot or you approved)", None
    return "me", "mergeable, nothing blocks it: merge it?", merge


def _with_stale_rules_note(mr: dict[str, Any], verdict: tuple[str, str, Any]) -> tuple[str, str, Any]:
    owner, action, cmd = verdict
    if mr.get("_branch_rules_stale") and owner in ("me", "greenlight", "reviewers", "ci"):
        return owner, f"{action} (branch rules refresh failed; using cached rules)", cmd
    return verdict


def check_merge(mr: dict[str, Any], ws: dict[str, Any], *, gl: CheckMergeContext) -> tuple[str, str, Any]:
    proj, iid = ws["project"], mr["iid"]
    opts = gl.lifecycle_opts(proj)
    if mr.get("detailed_merge_status") != "mergeable":
        return blocked_merge(mr, opts, proj)

    github = ws.get("forge") == "github"
    how = mr_merge_method(gl.repo_merge_method(proj, opts), mr)
    base, default = mr.get("target_branch"), mr.get("_default_branch") or gl._repo_default_branch(ws.get("path"))
    if not how:
        if default and base != default and not flag_on(opts, "merge_any_base") and mr.get("_base_mr") and not gl.intents(ws, mr)["is_held"]:
            return "dependency", f"targets {base}: waiting on {gl.ref(ws.get('forge'), mr['_base_mr'])} to merge first", None
        if mr.get("_merge_methods_blocked"):
            return _with_stale_rules_note(
                mr,
                ("me", "no usable merge method: repository and branch rules allow none or could not be parsed (check rulesets and branch protection)", None),
            )
        return "me", "merge_method is empty in config: set merge, squash, or rebase", None
    repo_ref = gl.forge_repo(proj)
    merge = (
        ["gh", "pr", "merge", str(iid), "-R", repo_ref, f"--{how}"]
        if github
        else ["glab", "mr", "merge", str(iid), "-R", repo_ref, "--yes"] + ([f"--{how}"] if how != "merge" else [])
    )
    if gl.intents(ws, mr)["is_held"]:
        return _with_stale_rules_note(mr, ("me", "mergeable, but the goal says hold: merge now?", merge))
    if default and base != default and not flag_on(opts, "merge_any_base"):
        if mr.get("_base_mr"):
            return "dependency", f"targets {base}: waiting on {gl.ref(ws.get('forge'), mr['_base_mr'])} to merge first", None
        return _with_stale_rules_note(mr, ("me", f"mergeable into {base}, not {default}: merge it by hand?", None))
    return _with_stale_rules_note(mr, merge_approval(ws, mr, opts, merge, gl=gl))


def check(step: str, mr: dict[str, Any] | None, ws: dict[str, Any], milestone: dict[str, Any] | None, *, gl: EvaluatorContext) -> tuple[str, str, Any] | None:
    """Return None if `step` passes, otherwise `(owner, action, command_or_None)`."""
    if step not in BUILTIN:
        return check_custom(step, mr, ws, gl=gl)
    if mr is None:
        return None
    if step == "ci_green":
        return check_pipeline(mr)
    if step == "no_conflicts":
        if mr.get("_forge") == "github" and mr["has_conflicts"] is None:
            return "ci", "Waiting for GitHub to check for conflicts", None
        return ("agent", "Rebase Branch (merge conflicts)", None) if mr["has_conflicts"] else None
    if step == "verified":
        return check_verify(ws["project"], mr, ws, gl=gl)
    if step in ("review_bot", "milestone", "ready"):
        return check_metadata(step, mr, ws, milestone, gl=gl)
    if step == "threads":
        return check_threads(mr, gl=gl)
    if step == "approved":
        if mr.get("detailed_merge_status") in ("not_approved", "requested_changes") or mr.get("_approvals_left"):
            return "reviewers", "waiting on approvals", None
        return None
    if step == "merge":
        return check_merge(mr, ws, gl=gl)
    return None


def step_result(
    proj: str,
    step: str,
    hit: tuple[str, str, Any],
    name: str,
    *,
    gl: StepResultContext,
    mr: dict[str, Any] | None = None,
    ws: dict[str, Any] | None = None,
) -> dict[str, Any]:
    owner, action, cmd = hit
    out: dict[str, Any] = {"step": step, "owner": owner, "action": action, "cmd": cmd, "lifecycle": name}
    if step == "merge" and owner == "dependency" and isinstance(mr, dict) and mr.get("_base_mr"):
        forge = (ws.get("forge") if isinstance(ws, dict) else None) or mr.get("_forge") or mr.get("forge")
        out["waiting_on"] = {"kind": "merge", "ref": gl.ref(forge, mr["_base_mr"])}
    if step not in BUILTIN:
        stage = next((s for s in gl.lifecycle_doc(proj)["stages"] if s["key"] == step), None)
        if stage and stage.get("phase"):
            out["phase"] = stage["phase"]
    return out


def parked_step(ws: dict[str, Any], mr: dict[str, Any] | None, *, gl: ParkedStepContext, clock: Clock | None = None) -> dict[str, Any] | None:
    """The parked step, or None. `clock` dates only the revisit check: `gl.intents` reads "tomorrow" by the system date."""
    goal = gl.intents(ws, mr)
    snooze = goal["revisit_date"]
    if PLAN_RE.match(ws["goal"]):
        return {"step": "plan", "owner": "parked", "action": "being planned in the Plan view", "hidden": True}
    if (pause := goal.get("paused_on")) and pause[1] not in ("merged", "closed"):
        dep_ref = gl.ref(ws.get("forge"), pause[0])
        return {
            "step": "parked",
            "owner": "parked",
            "action": f"parked until {dep_ref} merges",
            "auto": True,
            "waiting_on": {"kind": "merge", "ref": dep_ref},
        }
    if mr and mr["state"] in ("merged", "closed"):
        return None
    if goal["is_parked"]:
        return {"step": "parked", "owner": "parked", "action": "parked until you unpark it", "hidden": True}
    if (
        snooze and snooze > today_iso(clock)
        and (ws.get("_revisit", {}).get("resumes_work") or REVISIT_RE.search(said(ws, mr or {})))
    ):
        return {
            "step": "parked",
            "owner": "parked",
            "action": f"parked until {snooze}",
            "auto": True,
            "waiting_on": {"kind": "date", "until": snooze},
        }
    return None


def goal_step(ws: dict[str, Any], milestone: dict[str, Any] | None, name: str, steps: list[str], *, gl: GoalStepContext) -> dict[str, Any]:
    """Evaluate a workspace that has no MR yet."""
    if ws.get("branch_gone"):
        return {"step": "done", "owner": "done", "action": "its branch was deleted on the remote, so the change is over: cleanup.py removes it if its commits are on the remote, else delete it yourself"}
    if ws["branch"].startswith("auto-") and not ws["goal"]:
        return {"step": "automation", "owner": "me", "action": "automation run with no MR: delete?"}
    if not ws["goal"]:
        return {"step": "goal", "owner": "me", "action": "no MR and no goal: what's this workspace for?"}
    if AUTOMATION_RE.search(ws["goal"]):
        return {"step": "freeform", "owner": "working", "action": "run by an Orca automation"}
    if GOAL_MET_RE.match(ws["goal"]):
        return {"step": "done", "owner": "done", "action": f"{ws['goal'][:200]}: cleanup.py removes it once nothing on it can be lost"}
    if "mr_open" in steps:
        for step in steps[:steps.index("mr_open")]:
            if step not in BUILTIN and (hit := gl.check(step, None, ws, milestone)):
                return step_result(ws["project"], step, hit, name, gl=gl)
    return {"step": "freeform", "owner": "agent", "action": f"work toward goal: {ws['goal']}"}


def review_step(mr: dict[str, Any], me: str, *, gl: ThreadReader) -> dict[str, Any]:
    if me in mr.get("_approved_by", []):
        return {"step": "done", "owner": "done", "action": "approved by me: remove workspace"}
    mine = [d for d in gl.unresolved(mr) if d["notes"][0]["author"]["username"] == me]
    if not mine and not mr.get("_can_approve", True):
        return {"step": "review", "owner": "reviewers", "action": "GitLab won't take your approval on it: waiting on others"}
    if not mine:
        return {"step": "review", "owner": "me", "action": "review it"}
    if any(gl.awaiting_me(d) for d in mine):
        return {"step": "review", "owner": "me", "action": "author replied on your threads: re-review"}
    return {"step": "review", "owner": "author", "action": f"{len(mine)} of your threads open, waiting on author"}


def evaluate(ws: dict[str, Any], mr: dict[str, Any] | None, milestone: dict[str, Any] | None, *, gl: EvaluatorContext, clock: Clock | None = None) -> dict[str, Any]:
    """Resolve the first applicable lifecycle step and who should act on it."""
    if parked := parked_step(ws, mr, gl=gl, clock=clock):
        return parked
    name, steps = gl.lifecycle(ws["project"])
    if not mr:
        return goal_step(ws, milestone, name, steps, gl=gl)
    pre, post = split_merge(steps)
    me = gl._me()
    if mr["state"] == "merged" and mr["author"]["username"] == me:
        for step in post:
            if step not in BUILTIN and (hit := gl.check(step, mr, ws, milestone)):
                return step_result(ws["project"], step, hit, name, gl=gl)
    if mr["state"] in ("merged", "closed"):
        return {"step": "done", "owner": "done", "action": f"MR {mr['state']}: cleanup.py removes it"}
    if mr["author"]["username"] != me:
        return review_step(mr, me, gl=gl)
    if hit := gl.stack_step(ws, mr):
        return step_result(ws["project"], "no_conflicts", hit, name, gl=gl) | {"cascade": mr["_cascade"]["phase"]}
    for step in pre:
        if hit := gl.check(step, mr, ws, milestone):
            return step_result(ws["project"], step, hit, name, gl=gl, mr=mr, ws=ws)
    return {
        "step": "merge",
        "owner": "ci",
        "action": f"all steps green, waiting on {'GitHub' if ws.get('forge') == 'github' else 'GitLab'}",
        "lifecycle": name,
    }
