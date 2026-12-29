"""What the phone's Center shows and may do: the board, one workspace, its agent's question, last words and terminal, and a message to it.

The Mac's own readers and typists do the work (dash_rpc.snapshot, dash_rpc.pane_ask). This adds the phone's rules: an answer goes only to
the question it showed, a message is typed once, and what is decided on the Mac (`_held`) can't be said from here."""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import re
import threading
from typing import Any

import ade_common
import asks
import greenlight
import phone_answers
import phone_loft
import safety_prompts
from dash_rpc import pane_ask
from dash_rpc.source import DashDataSource
from dash_rpc.transcripts import last_said

STAGES = ("Define", "Build", "Verify", "Review", "Land")
TERMINAL_LINES = 300
MAX_TEXT = phone_answers.MAX_TEXT
# What an agent may ask that is decided on the Mac: a merge, a sign-off, a promotion, trust or money (MAC_ACT), or a yes that outlives this one question (LASTING)
MAC_ACT = re.compile(r"\bmerg(?:e|es|ing)\b|\bsign(?:s|ing)?[ -]?off\b|\bpromot\w*|\btrust\w*|\b(?:bill(?:ed|ing)|invoices?|credits?|extra usage|upgrad(?:e|es|ing)|"
                     r"pay(?:s|ing|ments?)?|purchas(?:e|es|ing)|buy(?:s|ing)?|spend(?:s|ing)?|(?:add|more) funds|subscri(?:be|ptions?)|charg(?:e|es|ing))\b|"
                     r"[$€£]\s?\d|\d\s?(?:usd|eur|gbp|dollars|euros)\b", re.I)
LASTING = re.compile(r"\b(?:don['’]t|do not|never) (?:ask|show|prompt)|\balways\b|\ballow all\b|\ball edits\b|\bbypass\b|\bauto[ -]?(?:accept|mode)\b|"
                     r"\b(?:for|during) (?:this|the|the rest of (?:this|the)) session\b", re.I)
# The same said in your own words. "Merge" and "pay" are ordinary words in code too, so here it's the order to do it that counts. It catches the usual
# ways to say it, not every one: an agent still has its own rules about what it may do.
MAC_TELL = re.compile(phone_answers.MAC_SAY.pattern + r"|(?<!\bthe )(?<!\ba )\bmerge(?:\s+(?:now|please|this|that|them|these|everything|all))*\s*(?:$|[.!?;,])|"
                      r"\bmerge\b(?!\s+(?:conflict|main\b|master\b|origin\b))(?:[^.!?\n]|\.(?=\w)){0,40}(?:\b(?:PR|MR|pull request|merge request)s?\b|[#!]\d|\binto\s+(?:main|master|trunk|develop)\b)|"
                      r"\bmerge\s+(?:this|the|my|our|your)\s+branch\b|\b[pm]r\s+merge\b|\btree\s+(?:(?:auto-)?merge|signoff)\b|(?:pulls|merge_requests)/\d+/merge\b|\bmergePullRequest\b|"
                      r"\bsigning[\s-]*off\b|\bpromot(?:e|es|ing)\b|\b(?:buy|purchase)\b|\bpay\s+(?:for|the|this|that|it|\d+)\b|\b(?:pay|spend|charge)\b(?:[^.!?\n]|\.(?=\d)){0,30}(?:[$€£]\s?\d|\d\s?(?:usd|eur|gbp|dollars|euros)\b)|"
                      r"\bcharge\s+(?:\w+\s+)?card\b|\bsubscribe\s+(?:(?:me|us)\s+)?to\s+(?:\w+\s+){0,3}plan\b|"
                      r"\b(?:add|use|enable|turn on)\s+(?:\w+\s+)?(?:funds|credits|extra usage)\b|\bupgrade\s+(?:\w+\s+)?(?:plan|subscription)\b", re.I)
# The commands that do it, looked for in the prompt's whole block with the spaces out: a terminal wraps a command anywhere
MAC_RUN = re.compile(r"[pm]rmerge(?!d)|checked-merge|mergepullrequest|(?:merge_requests|pulls)/\d+/merge|tree(?:auto-)?merge|treesignoff", re.I)
TICKING = re.compile(r"^\s*[✻✽✶✳✢·*•\u2800-\u28ff]\s(.*(?:…\s*|\bWorking\s)\()(?:\d+[hms]\s?)+")  # "✻ Waiting for 2 background agents… (3m 12s)"
CODEX_FOOT = re.compile(r"\btab to add notes\b.*\bto submit\b.*\bto interrupt$")  # its question's own "esc to interrupt", however it wraps
ASKS = re.compile(r"\?|\b(?:confirm|approve|approval|(?:say|type|reply|answer)\s+(?:with\s+)?[\"'“‘`]?(?:yes|ok|so|go|the word)|(?:want|like) me to|"
                  r"reply and|let me know(?! if (?:(?:any|some)thing|it (?:breaks|fails))\b)|the word|waiting (?:for|on) you|your (?:ok|okay|call|go-ahead))\b", re.I)
# What answers "Shall I merge it?": one or two words, whichever they are, or more that say go ahead. Not when it opens with a no.
NO = re.compile(r"^\W*(?:(?:please|just)\s+)?(?:no(?!\s+problem)|nope|not|don['’]t|do not|never|stop|wait|hold|cancel)\b", re.I)
YES = re.compile(r"^\W*(?:i\s+(?:do\s+)?)?(?:y|yes|yep|yeah|yup|ok|okay|sure|absolutely|definitely|correct|confirm|approve|agree)\b|[,;.!]\s*yes\b|"
                 r"(?<!n't )(?<!n’t )(?<!not )(?<!never )\b(?:go ahead|go for it|do (?:it|so|that)|proceed|approved|sounds good|looks good|lgtm|sgtm|(?:ship|land) it)\b", re.I)
ON_MAC = phone_answers.ON_MAC
COMMANDS = "Commands are typed on your Mac. Say what you want in words."

_typing = threading.Lock()  # one phone at a time: two answers typed together would be one garbled line
_typed: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()  # ponytail: in memory, so a restart between a message and its retry forgets it


def _agent(p: dict[str, Any]) -> dict[str, Any]:
    return p.get("agent") or {}


def _state(p: dict[str, Any]) -> str:
    """The state its hex shows: faceOf and boardState in app/dashboard.html."""
    agent, state = _agent(p).get("state"), str(p["state"])
    if state in ("quiet", "done") and agent in ("working", "waiting"):
        return "needs" if agent == "waiting" else "working"
    alone = state == "queued" or state == "quiet" and p.get("hidden") or state == "working" and p.get("owner") != "working"
    return "ci" if alone and agent not in ("working", "waiting") and (p.get("mr") or {}).get("pipeline") in greenlight.LIVE_PIPELINE else state


def _row(p: dict[str, Any]) -> dict[str, Any]:
    mr = p.get("mr") or {}
    return {"id": phone_loft.ws_id(p), "name": p["name"], "title": phone_loft.title(p), "project": p.get("project") or p.get("repo") or "",
            "ref": str(mr.get("ref") or ""), "url": str(mr.get("web_url") or ""), "state": _state(p), "agent": str(_agent(p).get("state") or "none"),
            "next": str(p.get("action") or p.get("why") or "")[:300]}


def board() -> dict[str, Any]:
    """Every workspace but the parked ones, as the Mac's board."""
    return {"workspaces": [_row(p) for p in phone_loft.board()["pucks"] if p.get("full_send") or not p.get("hidden")]}


def _find(ws: str) -> dict[str, Any] | None:
    return next((p for p in phone_loft.board()["pucks"] if phone_loft.ws_id(p) == ws), None)


def _term(p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]] | None:
    """(worktree, agent, terminal, what's on it) read now, whatever the agent is doing. By path: two repos can have a workspace of one name."""
    if not p.get("path"):
        return None  # its name alone could be another repo's workspace
    rows: list[dict[str, Any]] = []
    with contextlib.suppress(OSError, ValueError):  # no scan saved yet
        rows = (pane_ask._load_last_json(copy_data=False) or {}).get("rows") or []
    wid = next((str(r.get("id")) for r in rows if r.get("path") == p["path"]), str(p["path"]))
    t = pane_ask.waiting_term(p["name"], wid=wid, any_state=True)
    if isinstance(t, str):
        return None
    w, ag, h, rd = t
    tail = _unboxed(rd.get("tail") or [])
    rd = {**rd, "tail": tail}
    if ag.get("state") != "waiting" and _stopped(tail) and (ag.get("state") == "working" or ade_common.prompt_ask(tail) or _cursor(tail)):
        # the last scan is behind, or it's a menu a scan calls finished, like a usage limit's. A finished reply's own list has no cursor on it.
        ag = {**ag, "state": "waiting"}
    return w, ag, h, rd


def _unboxed(tail: list[Any]) -> list[str]:
    """The screen's lines, with a menu out of the box some are drawn in: pane_ask reads its choices only then."""
    lines = [ade_common.plain(str(x)) for x in tail]
    bare = _newest([re.sub(r"^\s*│\s?|\s*│\s*$", "", x) for x in lines])
    lower = _cursor(bare) and _menu_end(bare) > _menu_end(lines)  # a list in the reply above it is no menu
    return bare if pane_ask.menu(bare) and (lower or not pane_ask.menu(lines)) else _newest(lines)


def _newest(lines: list[str]) -> list[str]:
    """The lines, with only the last list's read as choices when the cursor is on it: a list in the reply above has the same numbers."""
    first = _first(lines)
    if not any(_picked(x) for x in lines[first:]):
        return lines
    return [re.sub(r"(\d)\.", r"\1)", x, count=1) if i < first and pane_ask.MENU_RE.match(x) else x for i, x in enumerate(lines)]


def _first(lines: list[str]) -> int:
    """Where the last list starts: its numbers go up, and its first choice can be off the screen."""
    nums = [(i, m[1]) for i, x in enumerate(lines) if (m := pane_ask.MENU_RE.match(x))]
    return next((i for (_, before), (i, n) in reversed(list(zip(nums, nums[1:], strict=False))) if n <= before), nums[0][0] if nums else 0)


def _picked(line: str) -> bool:
    return bool(pane_ask.MENU_RE.match(line)) and line.lstrip()[:1] in "❯›●▸>"


def _stopped(tail: list[str]) -> bool:
    """Whether a working agent's screen ends on a prompt. A list in its output can look like a menu; with no sign of work under it, it is one."""
    under = tail[_menu_end(tail):]
    busy = any(ade_common.BUSY_RE.search(x) for x in under) and not CODEX_FOOT.search(" ".join(" ".join(under).split()))
    return bool(ade_common.prompt_ask(tail) or not busy and pane_ask.menu(tail))


def _lead(tail: list[str]) -> str:
    """The line right above a menu's choices: what it asks, when nothing marks it as a question ("Pay $50")."""
    first = _first(tail) if pane_ask.menu(tail) else 0
    return next((x.strip() for x in reversed(tail[:first]) if re.search(r"\w", x)), "")


def _menu_end(lines: list[str]) -> int:
    """The line after the last thing that reads as a choice."""
    return max((i for i, x in enumerate(lines) if pane_ask.MENU_RE.match(x)), default=-1) + 1


def _cursor(tail: list[str]) -> bool:
    """Whether one of the last list's own lines is picked out, as only a menu's are. An older menu may still be on screen above it."""
    return any(_picked(x) for x in tail[_first(tail):])


def _keys(tail: list[str]) -> set[str]:
    """What presses a choice of the menu on screen, offered to the phone or not."""
    return {k for k, _ in [*pane_ask.menu(tail), *(ade_common.agy_question(tail) or {}).get("options", [])]}


def _screen(tail: list[str]) -> str:
    """The prompt on screen down to its last choice, without what moves while it waits: the cursor, the footer and how long it has waited. All else counts: a command can turn on one `>` or space."""
    end = _menu_end(tail)
    text = "\n".join(TICKING.sub(r"\1", re.sub(r"^\s*[❯›●▸>]\s*(?=\d\.(?:\s|$))", "", x)).strip() for x in tail[max(0, end - 40):end])
    return safety_prompts.COUNTDOWN_RE.sub("", text)


def _held(question: str, label: str, screen: str) -> str | None:
    """Why this choice in an agent's menu is the Mac's to make, or None."""
    asked = f"{question}\n{label}"
    return ON_MAC if MAC_ACT.search(asked) or LASTING.search(asked) or MAC_RUN.search(screen) else None


def _typed_held(question: str, waiting: bool = True) -> str | None:
    """Why this can't be answered in words from the phone: the last sentences that ask, each with the one before it, count, not all it reported.
    A waiting agent's last sentence asks, however it's put; a finished one's may only report."""
    said = [x for x in re.split(r"(?<=[.!?])\s+|\n+", question) if x.strip()]
    ends = [i for i, x in enumerate(said) if ASKS.search(x) or waiting and i == len(said) - 1][-3:]
    return _held(" ".join(x for i in ends for x in said[max(0, i - 1):i + 1]), "", "")


def _message(ag: dict[str, Any]) -> str:
    """What the agent last said, as far as its state tells."""
    return str(ag.get("lastAssistantMessage") or ag.get("said") or "").strip()


def _agrees(text: str) -> bool:
    return bool(YES.search(text)) or len(text.split()) < 3 and not NO.search(text)


def _ask(p: dict[str, Any], t: Any) -> dict[str, Any] | None:
    """What its agent is stopped on, as the phone shows it, bound by `seen` to what was on the screen. None when it asks nothing."""
    w, ag, _, rd = t
    tail = rd.get("tail") or []
    if ag.get("state") == "working":
        return None
    raw = pane_ask.ask_user(p["name"], source=_reading(t))
    if raw.get("error") or ag.get("state") != "waiting" and raw["kind"] == "prompt" and not raw.get("questions"):
        return None  # a finished turn's last message is `said`, not a question
    question, options = str(raw["question"]), raw["options"]
    screen = re.sub(r"[\s│|]+", "", "".join(tail[-40:]))
    mac = raw["kind"] == "trust"
    several = raw.get("questions") or []
    lead = _lead(tail)
    offer = None
    if lead and not several and question == _message(ag)[-4000:] and " ".join(lead.split()) not in " ".join(question.split()):
        # pane_ask found no question above the menu, and gave what the agent said before it. "Choose one:" may still answer that.
        offer, question = _typed_held(question, waiting=False), lead
    # words answer the whole menu, so what any of its choices does counts, but not a "don't ask again": words can't pick that one
    whole = "\n".join([question, lead, *(f"{o['label']}\n{o.get('detail') or ''}" for o in options), json.dumps(several, ensure_ascii=False)])
    if len(several) > 1 or any(q.get("multiSelect") for q in several):
        options = []  # ponytail: several questions, or several picks, are answered in words; pane_ask.answer_batch can press them when that isn't enough
        question = "\n\n".join("\n".join([str(q["question"]), *(f"• {o.get('label') if isinstance(o, dict) else o}" for o in q.get("options") or [])]) for q in several)
    menu = raw["kind"] == "menu" or bool(several)
    held = ON_MAC if mac or offer or menu and (MAC_RUN.search(screen) or MAC_ACT.search(whole) or LASTING.search(question)) else _typed_held(question)
    key = [w.get("worktreeId"), ag.get("paneKey"), ag.get("stateStartedAt"), question, options, _screen(tail) if _stopped(tail) else ""]
    return {"seen": hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:32], "question": question, "typed_held": held,
            "options": [{"key": o["key"], "label": o["label"].removesuffix(" (esc)"), "does": o.get("detail") or "", "held": ON_MAC if mac or offer else _held(f"{question}\n{lead}", f"{o['label']}\n{o.get('detail') or ''}", screen)}
                        for o in options]}


def _reading(t: Any) -> DashDataSource:
    """pane_ask on the terminal just read, so what is checked is what is answered; and on the draft its menu hides, once that is closed."""
    read = DashDataSource(_tail=lambda h: _unboxed(pane_ask._tail(h)))  # a boxed menu that stays open isn't a closed one
    return DashDataSource(waiting_term=lambda *_a, **_k: t, draft_under_menu=_draft, _picker_closed=lambda h: pane_ask._picker_closed(h, source=read))


def _draft(h: str) -> str:
    return (greenlight.orca("terminal", "read", "--terminal", h, "--limit", "60")["terminal"].get("draft") or "").strip()


def workspace(ws: str) -> dict[str, Any] | None:
    """One workspace's page; None when it's gone from the board."""
    if (p := _find(ws)) is None:
        return None
    t, ag = _term(p), _agent(p)
    ask = _ask(p, t) if t else None
    life = p.get("life") or {}
    said = "" if ask and not ask["options"] or not p.get("path") else last_said(p["path"])  # an open question is its last message
    return {**_row(p), "goal_text": str(p.get("goal") or "")[:MAX_TEXT], "stages": list(STAGES), "stage": life.get("stage"), "at": str(life.get("sub_name") or ""),
            "do": str(life.get("do") or p.get("action") or "")[:600], "by": str(life.get("holder") or ""), "said": said, "ask": ask,
            "asks": [q["id"] for q in phone_loft.about(p, phone_answers.open_records())],
            "agent": {"state": (t[1].get("state") if t else None) or ag.get("state") or "none", "type": str((t[1].get("agentType") if t else None) or ag.get("type") or ""),
                      "since": _secs(t[1].get("stateStartedAt")) if t else None}, "terminal": t is not None}


def _secs(at: Any) -> int | None:
    return int(at / 1000 if at > 1e11 else at) if isinstance(at, int | float) else None


def terminal(ws: str) -> dict[str, Any] | None:
    """The end of its agent's terminal, to read. Nothing here can type into it."""
    p = _find(ws)
    t = _term(p) if p else None
    if not t:
        return None
    tail = greenlight.orca("terminal", "read", "--terminal", t[2], "--limit", str(TERMINAL_LINES))["terminal"].get("tail") or []
    return {"lines": [ade_common.plain(str(x)).rstrip() for x in tail]}


def tell(ws: str, doc: dict[str, Any]) -> dict[str, Any]:
    """Type to its agent. doc: {id: this message's own, seen: the question it answers or null, key: a menu choice, or text: your words}.
    {"did": "sent"}; "changed": it asks something else now, or nothing; "held": the Mac's to say; "busy" / "gone": it couldn't be typed.
    Once sent, the same id gets that answer again, so a reply lost on the way isn't typed twice."""
    with _typing:
        if doc["id"] in _typed:
            return _typed[doc["id"]]
        res = _tell(ws, doc)
        if res["did"] == "sent":
            _typed[doc["id"]] = res
            while len(_typed) > 256:
                _typed.popitem(last=False)
        return res


def _tell(ws: str, doc: dict[str, Any]) -> dict[str, Any]:
    p = _find(ws)
    t = _term(p) if p else None
    if not p or not t:
        return {"did": "gone", "why": "No agent is open in this workspace." if p else "That workspace is no longer on the board."}
    ask, key = _ask(p, t), doc.get("key")
    text = " ".join(pane_ask._strip_ctrl(doc.get("text") or "").split())  # what is checked is what is typed
    if ask and key is None and text in _keys(t[3]["tail"]):
        key = text  # typed on a menu, a choice's number presses it
    if (ask or {}).get("seen") != doc.get("seen"):
        return {"did": "changed", "why": "Its question changed since you saw it." if ask else "It isn't asking that any more."}
    if key is not None:
        pick = next((o for o in (ask or {}).get("options") or [] if o["key"] == key), None)
        if not pick or pick["held"]:
            gone = "That choice is no longer there." if doc.get("key") is not None else "Say it in words, not as a number."
            return {"did": "held", "why": pick["held"]} if pick else {"did": "changed", "why": gone}
    elif text[:1] in "!/":  # or nothing: only Enter
        return {"did": "held", "why": COMMANDS}
    elif asks.risky_say(text, pattern=MAC_TELL) or ask and ask["typed_held"]:
        return {"did": "held", "why": ON_MAC}
    elif not ask and _agrees(text) and _typed_held(_message(t[1]) or last_said(p["path"]), waiting=False):
        return {"did": "held", "why": ON_MAC}  # it ended its turn on "Shall I merge it?": a no, or something else to do, can still be said
    if (t[3].get("draft") or "").strip():
        return {"did": "busy", "why": "There's unsent text in that agent's input box. Send or clear it on your Mac."}
    if t[1].get("state") == "working" and not ask:  # it reads this when its turn allows; pane_ask.answer would take a list in its output for a menu
        greenlight.orca("terminal", "send", "--terminal", t[2], "--text", text, "--enter")
        pane_ask._note_answer(p["name"], "told the agent", text)
        return {"did": "sent"}
    res = pane_ask.answer(p["name"], key if key is not None else text, pick=key is not None, source=_reading(t))
    return {"did": "sent"} if res.get("ok") else {"did": "busy", "why": str(res.get("error") or "Its agent didn't take that.")[:300]}
