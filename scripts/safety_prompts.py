#!/usr/bin/env python3
"""safety_prompts: Full send refuses Claude Code's built-in safety prompts instead of leaving them for the user overnight.

Under bypassPermissions, Claude Code still stops on its own safety checks ("This shell -c script runs rm and could not be
checked · Do you want to proceed?"). Bypass approves every other tool call, so on a launched bypass Claude agent a permission
prompt is one of these. Nobody watches a full-send pane: one sat 9 h waiting. A prompt still up GRACE seconds after the tick
first saw it gets its "No": refusing runs nothing, and the agent hears the check refused it and works around it. A queue from
parallel subagents is refused in one pass.

Loop guard, per agent session (a new dispatch starts a new one): the same command proposed again after its refusal, or a
MAX_DENIES-th prompt, goes to the user as the usual agent-waiting question, and from then on every prompt in that session is
theirs. Questions (AskUserQuestion pickers) and manually opened non-bypass tabs are never answered here.

Stdlib only.
"""
import contextlib
import hashlib
import re
import subprocess
import time
import uuid
from typing import NamedTuple

import ade_common
import diag
import fullsend
import greenlight
import harness
import ws_state

GRACE = 60       # seconds a prompt stays up first: you may be at the pane
MAX_DENIES = 6   # refusals per agent session; the next prompt is yours: room for a queue of parallel subagents
POLL_TRIES = 4   # max redraw checks after sending "No" before backing off without tripping the duplicate guard
PERM_Q_RE = next(rx for h, k, rx in ade_common.PROMPT_RES if (h, k) == ("claude", "permission"))
YES_RE = re.compile(r"^yes\b", re.I)
NO_RE = re.compile(r"^no\b", re.I)
RULE_TOP_RE = re.compile(r"^[─━═╭╰]+[─━═╭╮╰╯]*$")
DASHED_RE = re.compile(r"^[╌┄┈]+$")
# The header's "· 1 of 2" (or a column gap before it), never a bare "1 of 3" inside a command or file name
# (the gap starts after a non-space, and the quantifiers don't overlap, so a long run of spaces stays linear)
QUEUE_RE = re.compile(r"(?:·\s*|(?<!\s)\s{2,})(\d+)\s+of\s+(\d+)\b")
QUEUE_NUM_RE = re.compile(r"(\d+)\s+of\s+(\d+)")
PICKER_CHIP_RE = re.compile(r"^\s*(?:☐|☒|Ask · )")
PICKER_OPT_RE = re.compile(  # dash.TYPE_RE | dash.CHAT_RE: dash is too heavy to import here
    r"^(?:type something(?: else)?\.?|chat about (?:this|it)\.?)$", re.I)
PICKER_FOOT_RE = re.compile(r"enter to select\b|↑/↓ to navigate\b|enter continue\b", re.I)
COUNTDOWN_RE = re.compile(
    r"(?:⚠\s*)?(?:Claude Code\s+)?will automatically block this request in\s+(?:\d+:\d+|\d+s)"
    r"(?:,\s*to avoid holding up an unattended session\.?)?",
    re.I,
)


class _Loc(NamedTuple):
    raw: list[str]
    clean: list[str]
    top: int
    out_bound: int
    body_start: int
    dashes: list[int]
    q_start: int
    last: int
    opts: list[tuple[str, str]]


class _Parsed(NamedTuple):
    ask: dict
    no: str
    h: str
    queue: str


def _enrolled(r, gen):
    return bool(gen) and fullsend.generation(r) == gen


def _same_generation(r):
    gen = fullsend.generation(r)
    return bool(gen) and r.get("_fs_generation", gen) == gen


def candidate(r):
    """A full-send row whose bypass Claude agent waits, and not on a question: worth reading its screen."""
    ag = r.get("agent") or {}
    return (not r.get("_card_error") and _same_generation(r) and not ag.get("external")
            and ag.get("state") == "waiting" and ag.get("type") == "claude"
            and (ag.get("asking") or {}).get("kind") != "question" and harness.conf("claude").get("bypass") is True)


def _strip_box(line):
    return ade_common._BOX_UNI_RE.sub("", ade_common.plain(str(line)).strip()).strip()


def _find_opt1(raw, clean, last):
    """Index of option `1.` belonging to the menu ending at `last`, or -1."""
    m_last = ade_common.OPTION_RE.match(clean[last])
    if not m_last:
        return -1
    prev_n = int(m_last[1])
    if prev_n == 1:
        return last
    for i in range(last - 1, max(-1, last - 25), -1):
        if ade_common.OUTPUT_RE.match(raw[i]) or RULE_TOP_RE.fullmatch(raw[i].strip()):
            return -1
        if m := ade_common.OPTION_RE.match(clean[i]):
            n = int(m[1])
            if n >= prev_n:
                return -1
            prev_n = n
            if n == 1:
                return i
    return -1


def _find_question(raw, clean, opt1):
    """(q_start, q_end) for the Claude permission question directly above option `opt1`, or None."""
    lo = max(0, opt1 - 15)
    for i in range(opt1 - 1, lo - 1, -1):
        if ade_common.OPTION_RE.match(clean[i]) or ade_common.OUTPUT_RE.match(raw[i]) or RULE_TOP_RE.fullmatch(raw[i].strip()):
            return None
        if PERM_Q_RE.search(clean[i]):
            return i, i
        if clean[i]:
            prev = next((j for j in range(i - 1, max(-1, lo - 2), -1) if clean[j] and not RULE_TOP_RE.fullmatch(raw[j].strip())), -1)
            if (prev >= 0 and not ade_common.OPTION_RE.match(clean[prev]) and not ade_common.OUTPUT_RE.match(raw[prev])
                    and PERM_Q_RE.search(f"{clean[prev]} {clean[i]}")):
                return prev, i
    return None


def _prev_menu_end(raw, clean, q_start):
    """The last option line of an earlier permission menu above q_start (one refused and left in scrollback), or -1:
    nothing above it (its rule, dashes or queue counter) belongs to the live prompt."""
    for i in range(q_start - 1, -1, -1):
        m = ade_common.OPTION_RE.match(clean[i])
        if not (m and m[1] == "1" and YES_RE.match(m[2].strip()) and _find_question(raw, clean, i)):
            continue
        end, want = i, 2
        for j in range(i + 1, q_start):
            if RULE_TOP_RE.fullmatch(raw[j].strip()) or DASHED_RE.fullmatch(raw[j].strip()) or PICKER_CHIP_RE.match(clean[j]):
                break  # a menu's options never cross a rule or a picker chip: what's below is the live prompt's
            if (o := ade_common.OPTION_RE.match(clean[j])) and int(o[1]) == want:
                end, want = j, want + 1
            elif o:
                break
        return end
    return -1


def _locate(tail):
    """Locate the live Claude permission prompt at the bottom of `tail`, or None."""
    raw = [ade_common.plain(str(x)).rstrip() for x in tail]
    clean = [_strip_box(x) for x in raw]
    last = max((i for i, x in enumerate(clean) if ade_common.OPTION_RE.match(x)), default=-1)
    if last < 0 or (opt1 := _find_opt1(raw, clean, last)) < 0 or not (q := _find_question(raw, clean, opt1)):
        return None
    q_start, q_end = q
    opts = [(m[1], m[2].strip()) for x in clean[q_end + 1:last + 1] if (m := ade_common.OPTION_RE.match(x))]
    if len(opts) < 2 or [int(k) for k, _ in opts] != list(range(1, len(opts) + 1)):
        return None
    out_bound = max(max((i for i in range(q_start) if ade_common.OUTPUT_RE.match(raw[i])), default=-1),
                    _prev_menu_end(raw, clean, q_start))
    dashes = [i for i in range(max(out_bound + 1, q_start - 40), q_start) if DASHED_RE.fullmatch(raw[i].strip())]
    if dashes and any(RULE_TOP_RE.fullmatch(raw[i].strip()) for i in range(dashes[-1] + 1, q_start)):
        dashes = []
    rule_bound = dashes[-2] if len(dashes) >= 2 else q_start
    top = max((i for i in range(out_bound + 1, rule_bound) if RULE_TOP_RE.fullmatch(raw[i].strip())), default=-1)
    if top >= 0:
        body_start = top + 1
        dashes = [i for i in dashes if i > top]
    else:
        prev_opt = max((i for i in range(out_bound + 1, q_start) if ade_common.OPTION_RE.match(raw[i])), default=out_bound)
        body_start = prev_opt + 1
        dashes = [i for i in dashes if i >= body_start]
    return _Loc(raw, clean, top, out_bound, body_start, dashes, q_start, last, opts)


def _is_picker(loc, tail, path, login):
    """True when the located prompt is an AskUserQuestion picker rather than a permission prompt."""
    floor = loc.top + 1 if loc.top >= 0 else max(loc.out_bound + 1, loc.q_start - 15)
    if any(PICKER_CHIP_RE.match(x) or ade_common.TABS_RE.match(x) for x in loc.raw[floor:loc.q_start + 1]):
        return True
    if any(PICKER_OPT_RE.match(label) for _, label in loc.opts):
        return True
    if any(PICKER_FOOT_RE.search(x) for x in loc.raw[loc.last + 1:]):  # prompt_ask allows nothing but the menu below
        return True
    return bool(path and ade_common.claude_ask(path, tail, login=login))


def _queue_counter(loc):
    end = loc.dashes[-2] if len(loc.dashes) >= 2 else loc.q_start
    m = QUEUE_RE.search(" ".join(loc.clean[loc.body_start:end]))
    return f"{m[1]} of {m[2]}" if m else ""


def _hash_loc(ask, loc):
    """Stable identity for a located prompt: its full command body, free of queue counters, countdowns and status bars."""
    lines = loc.clean[loc.dashes[-2] + 1:loc.dashes[-1]] if len(loc.dashes) >= 2 else loc.clean[loc.body_start:loc.q_start]
    text = COUNTDOWN_RE.sub("", " ".join(lines))
    text = QUEUE_RE.sub("", text)  # before collapsing spaces: the counter's column gap tells it from a file name
    text = " ".join(text.split())
    if not text:
        text = " ".join(str(ask.get("cmd") or ask.get("text") or loc.clean[loc.q_start]).split())
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def parse_prompt(rd, *, path="", login=None):
    """_Parsed(ask, no, h, queue) for a live Claude safety prompt, or None (picker, draft, non-Yes/No menu, anything else)."""
    tail = [str(x) for x in rd.get("tail") or []]
    if (rd.get("draft") or "").strip():
        return None
    ask = ade_common.prompt_ask(tail)
    if not ask or ask.get("agent") != "claude" or ask.get("kind") != "permission":
        return None
    loc = _locate(tail)
    if not loc or _is_picker(loc, tail, path, login):
        return None
    if not YES_RE.match(loc.opts[0][1]):
        return None
    no = next((k for k, label in loc.opts[1:] if NO_RE.match(label)), None)
    return _Parsed(ask, no, _hash_loc(ask, loc), _queue_counter(loc)) if no else None


def session(r):
    ag = r.get("agent") or {}
    return str(ag.get("created") or ag.get("pane_key") or "")


def _session_rec(card, r):
    sid = session(r)
    cur = card.get("safety")
    return cur if isinstance(cur, dict) and cur.get("session") == sid else {"session": sid}


def _diag_err(r, exc):
    diag.event("guard", guard="safety", did="error", ws_h=diag.h(r["name"]), **diag.failure(exc))


def decide(s, h, now):
    """("deny" | "wait" | "user", why) for prompt h, given the session's record s (mutated: first sight, hand-back)."""
    if s.get("handback"):
        return "user", ""  # handed back already: every prompt in this session is the user's
    denies = s.setdefault("denies", [])
    why = ("it proposed the same command again after it was refused" if any(d["h"] == h for d in denies)
           else f"{len(denies)} safety prompts refused for this agent already" if len(denies) >= MAX_DENIES else "")
    if why:
        s["handback"] = h
        return "user", why
    seen = s.setdefault("seen", {}).setdefault(h, now)
    queue = denies and now - denies[-1]["ts"] < 2 * GRACE  # the next of a queue we're already refusing: no fresh grace
    return ("deny", "") if queue or now - seen >= GRACE else ("wait", "")


def _check_step(r, h, now, *, gen=None):
    """Run decide() under the card lock. Persists seen, handback, or a nonced denial reservation before send."""
    nonce = ""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = _session_rec(card, r)
        was = bool(s.get("handback"))
        verdict, why = decide(s, h, now)
        wait_until = s["seen"][h] + GRACE if verdict == "wait" else 0.0
        if verdict == "deny":
            if gen is not None and not _enrolled(r, gen):
                return "", 0.0, ""
            nonce = uuid.uuid4().hex[:12]
            s.setdefault("denies", []).append({"ts": now, "h": h, "nonce": nonce})
        elif verdict == "user" and not was:
            ws_state.append_activity(card, f"Safety prompt left for you: {why}", kind="full_send", ok=False)
        card["safety"] = s
        ws_state.save(card)
    if verdict == "user" and not was:
        diag.event("guard", guard="safety", did="ask")
    return verdict, wait_until, nonce


def _rollback_deny(r, nonce):
    """Undo a pre-send denial reservation after a definite send failure."""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = _session_rec(card, r)
        denies = s.get("denies")
        if isinstance(denies, list):
            s["denies"] = [d for d in denies if d.get("nonce") != nonce]
            card["safety"] = s
            ws_state.save(card)


def _commit_deny(r, nonce):
    """Finalize a delivered denial: record activity and drop the temporary reservation nonce."""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = _session_rec(card, r)
        for d in s.get("denies") or ():
            if d.get("nonce") == nonce:
                d.pop("nonce", None)
        ws_state.append_activity(card, "Refused a Claude Code safety prompt", kind="full_send")
        card["safety"] = s
        ws_state.save(card)
    diag.event("guard", guard="safety", did="deny")


def _live_matches(r, w, ag):
    """Verify the live terminal returned by waiting_term still belongs to r's launched Claude session."""
    wid = r.get("id") or r.get("path")
    if wid and w.get("worktreeId") and w["worktreeId"] != wid:
        return False
    if ag.get("state") != "waiting" or ag.get("external") or greenlight.canonical_agent(ag.get("agentType")) != "claude":
        return False
    import ade_basement  # noqa: PLC0415 - reads env at import
    if not ade_basement.LAUNCHED_RE.fullmatch(str(ag.get("session") or "")):
        return False
    rag = r.get("agent") or {}
    if rag.get("pane_key") and ag.get("paneKey") and ag["paneKey"] != rag["pane_key"]:
        return False
    return not (rag.get("created") and ag.get("createdAt") and ag["createdAt"] != rag["created"])


def _session_login(ag):
    sess = ag.get("session")
    if not sess:
        return None
    try:
        import ade_basement  # noqa: PLC0415
        return ade_basement._claude_home(sess)
    except Exception:  # noqa: BLE001
        return None


def _screen_waiting(rd, *, path="", login=None):
    """True when the terminal read still shows a prompt, picker, or user draft."""
    if (rd.get("draft") or "").strip():
        return True
    tail = [str(x) for x in rd.get("tail") or []]
    if ade_common.prompt_ask(tail) or (path and ade_common.claude_ask(path, tail, login=login)):
        return True
    return ade_common.screen_state(tail, _ask_checked=True).get("state") in ("waiting_for_user", "unsent_draft")


def _queue_advanced(prev, cur):
    """True when the "i of M" counter moved past the refused prompt: M fell (including tail shrink 2 of 2 -> 1 of 1),
    or i rose strictly faster than M grew (ignoring appended 1 of 3 -> 1 of 4 and prepended 1 of 2 -> 2 of 3)."""
    a, b = QUEUE_NUM_RE.fullmatch(prev or ""), QUEUE_NUM_RE.fullmatch(cur or "")
    if not a or not b:
        return False
    (i0, m0), (i1, m1) = (int(a[1]), int(a[2])), (int(b[1]), int(b[2]))
    return m1 < m0 or (i1 - i0) > (m1 - m0)


def _wait_next(r, handle, prev_h, prev_queue, settle, *, path="", login=None):
    """Wait for the just-refused prompt to clear or advance.
    Returns (status, rd, parsed) where status is 'gone' | 'error' | 'stuck' | 'cleared' | 'next'."""
    import ade_basement  # noqa: PLC0415
    rd = None
    for _ in range(POLL_TRIES):
        time.sleep(settle)
        try:
            rd = greenlight.orca("terminal", "read", "--terminal", handle, "--limit", "60")["terminal"]
        except Exception as e:  # noqa: BLE001
            if ade_basement.is_target_gone(e):
                return "gone", None, None
            _diag_err(r, e)
            return "error", None, None
        parsed = parse_prompt(rd, path=path, login=login)
        if parsed is None:
            return "cleared", rd, None
        if parsed.h != prev_h or _queue_advanced(prev_queue, parsed.queue):
            return "next", rd, parsed
    return "stuck", rd, None


def deny_one(r, handle, rd, now, *, path="", login=None, gen=None, parsed=None):
    """Refuse the prompt on screen: ("deny"|"sent_err"|"wait"|"user"|"", parsed | None)."""
    parsed = parsed or parse_prompt(rd, path=path, login=login)
    if not parsed:
        return "", None
    verdict, wait_until, nonce = _check_step(r, parsed.h, now, gen=gen)
    if verdict == "wait":
        fullsend.wake(r, wait_until)
    elif verdict == "deny":
        try:
            greenlight.orca("terminal", "send", "--terminal", handle, "--text", parsed.no)
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, subprocess.TimeoutExpired):
                try:
                    _rollback_deny(r, nonce)
                except Exception as rb:  # noqa: BLE001 - fail closed: keep the reservation counted
                    _diag_err(r, rb)
            raise
        try:
            _commit_deny(r, nonce)
        except Exception as e:  # noqa: BLE001 - key was already sent; reservation stays persisted, halt loop
            _diag_err(r, e)
            verdict = "sent_err"
        with contextlib.suppress(OSError):
            greenlight.note(r["name"], f"full send refused a Claude Code safety prompt: {str(parsed.ask.get('text') or '')[:200]}")
    return verdict, parsed


def _rescan(r):
    """Refused some and still waiting (a hand-back, a picker, a failed send, a stuck redraw): the scan's question may name
    a refused prompt. Ask after a fresh scan."""
    r["next"] = {**r["next"], "asked": True}
    fullsend.wake(r)


def _run_row(r, dash, settle):
    """Refuse one row's queue of safety prompts. Returns (refused_count, last_verdict, still_waiting)."""
    gen = fullsend.generation(r)
    wid = r.get("id") or r.get("path")
    term = dash.waiting_term(r["name"], wid=wid)
    if isinstance(term, str):
        return 0, "", False
    w, ag, handle, rd = term
    if not _live_matches(r, w, ag):
        return 0, "", False
    path, login = w.get("path") or r.get("path") or "", _session_login(ag)
    n, verdict, parsed = 0, "", None
    while n <= MAX_DENIES:
        if not _enrolled(r, gen):
            return n, "", True
        try:
            verdict, parsed = deny_one(r, handle, rd, time.time(), path=path, login=login, gen=gen, parsed=parsed)
        except Exception as e:  # noqa: BLE001 - a failed send leaves the prompt untouched for the next tick/user
            _diag_err(r, e)
            return n, "", True
        if verdict == "sent_err":
            return n + 1, "", True
        if verdict != "deny":
            return n, verdict, True
        n += 1
        status, rd, parsed = _wait_next(r, handle, parsed.h, parsed.queue, settle, path=path, login=login)
        if status == "gone":
            return n, verdict, False
        if status in ("error", "stuck"):
            return n, verdict, True
        if status == "cleared":
            return n, verdict, _screen_waiting(rd, path=path, login=login)
    return n, verdict, True


def run(rows, settle=1.5):
    """Refuse each full-send agent's queue of safety prompts. A row refused (and no longer waiting), or waiting out GRACE, is off the user this tick."""
    import dash  # noqa: PLC0415
    done = []
    for r in rows:
        if not candidate(r):
            continue
        try:
            n, verdict, still_waiting = _run_row(r, dash, settle)
        except Exception as e:  # noqa: BLE001 - one bad workspace never aborts the rest of the fleet
            _diag_err(r, e)
            continue
        if n:
            if not still_waiting:
                r["agent"] = {**r["agent"], "state": "working"}
                r["next"] = {**r["next"], "owner": "working"}
                try:  # it went on (or its pane is gone): never carry a refused prompt into a brief
                    greenlight._forget_ask(r)
                except Exception as e:  # noqa: BLE001 - asked.json failing to write never skips the rest of the fleet
                    _diag_err(r, e)
            else:
                _rescan(r)  # whichever way the queue stopped, the scan's question may name a prompt already refused
            done.append(f"refused {n} safety prompt(s) for {r['name']}")
        if verdict == "wait":
            r["next"] = {**r["next"], "asked": True}  # phase_me skips it: the woken tick refuses it, or asks you then
    return done
