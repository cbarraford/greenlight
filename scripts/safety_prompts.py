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
import time

import ade_common
import diag
import fullsend
import greenlight
import harness
import ws_state

GRACE = 60       # seconds a prompt stays up first: you may be at the pane
MAX_DENIES = 6   # refusals per agent session; the next prompt is yours: room for a queue of parallel subagents
POLL_TRIES = 4   # max redraw checks after sending "No" before backing off without tripping the duplicate guard
LAUNCHED_RE = re.compile(r"mc-[0-9a-f]{8}")  # Greenlight-launched sessions only (never manual mc-<base36> tabs)
PERM_Q_RE = re.compile(r"^\s*(?:[^\w\s]{1,3}\s*)?Do you want to (?:proceed|make this edit|create|allow|run)\b.*\?", re.I)
YES_RE = re.compile(r"^yes\b", re.I)
NO_RE = re.compile(r"^no\b", re.I)
RULE_TOP_RE = re.compile(r"^[─━═╭╰]+[─━═╭╮╰╯]*$")
DASHED_RE = re.compile(r"^[╌┄┈]+$")
PICKER_CHIP_RE = re.compile(r"^\s*(?:☐|☒|Ask · )")
PICKER_OPT_RE = re.compile(r"^(?:type something(?: else)?\.?|chat about (?:this|it)\.?)$", re.I)
PICKER_FOOT_RE = re.compile(r"enter to select\b|↑/↓ to navigate\b|enter continue\b", re.I)
COUNTDOWN_RE = re.compile(r"will automatically block this request in\b", re.I)


def _same_generation(r):
    gen = fullsend.generation(r)
    return bool(gen) and r.get("_fs_generation", gen) == gen


def candidate(r):
    """A full-send row whose bypass Claude agent waits, and not on a question: worth reading its screen."""
    ag = r.get("agent") or {}
    return (not r.get("_card_error") and fullsend.is_member(r) and _same_generation(r) and not ag.get("external")
            and ag.get("state") == "waiting" and ag.get("type") == "claude"
            and (ag.get("asking") or {}).get("kind") != "question" and harness.conf("claude").get("bypass") is True)


def _strip_box(line):
    t = ade_common.plain(str(line)).strip()
    if t.startswith("|") and t.endswith("|") and len(t) >= 2:
        return t[1:-1].strip()
    return re.sub(r"^[│┃]\s*|\s*[│┃]$", "", t).strip()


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


def _locate(tail):
    """Locate the live Claude permission prompt at the bottom of `tail`:
    (raw, clean, top, dashes, q_start, q_end, last, opts), or None."""
    raw = [ade_common.plain(str(x)).rstrip() for x in tail]
    clean = [_strip_box(x) for x in raw]
    last = max((i for i, x in enumerate(clean) if ade_common.OPTION_RE.match(x)), default=-1)
    if last < 0 or (opt1 := _find_opt1(raw, clean, last)) < 0 or not (q := _find_question(raw, clean, opt1)):
        return None
    q_start, q_end = q
    opts = [(m[1], m[2].strip()) for x in clean[q_end + 1:last + 1] if (m := ade_common.OPTION_RE.match(x))]
    if len(opts) < 2 or [int(k) for k, _ in opts] != list(range(1, len(opts) + 1)):
        return None
    prev_bound = max((i for i in range(q_start) if ade_common.OPTION_RE.match(raw[i]) or ade_common.OUTPUT_RE.match(raw[i])), default=-1)
    dashes = [i for i in range(max(prev_bound + 1, q_start - 40), q_start) if DASHED_RE.fullmatch(raw[i].strip())]
    rule_bound = dashes[-2] if len(dashes) >= 2 else q_start
    top = max((i for i in range(prev_bound + 1, rule_bound) if RULE_TOP_RE.fullmatch(raw[i].strip())), default=-1)
    return raw, clean, top, dashes, q_start, q_end, last, opts


def _is_picker(loc, tail, path, login):
    """True when the located prompt is an AskUserQuestion picker rather than a permission prompt."""
    raw, _clean, top, _dashes, q_start, _q_end, last, opts = loc
    floor = top + 1 if top >= 0 else max(0, q_start - 15)
    prev = max((i for i in range(floor, q_start) if ade_common.OPTION_RE.match(raw[i]) or ade_common.OUTPUT_RE.match(raw[i])), default=floor - 1)
    if any(PICKER_CHIP_RE.match(x) or ade_common.TABS_RE.match(x) for x in raw[prev + 1:q_start + 1]):
        return True
    if any(PICKER_OPT_RE.match(label) for _, label in opts):
        return True
    if any(PICKER_FOOT_RE.search(x) for x in raw[last + 1:last + 5]):
        return True
    return bool(path and ade_common.claude_ask(path, tail, login=login))


def _hash_loc(ask, loc):
    """Stable identity for a located prompt: its full command body, free of queue counters, countdowns and status bars."""
    raw, clean, top, dashes, q_start, _q_end, _last, _opts = loc
    if len(dashes) >= 2 and dashes[-2] > top:
        body = raw[dashes[-2] + 1:dashes[-1]]
    else:
        body = [x for x in raw[top + 1:q_start] if not COUNTDOWN_RE.search(x)]
    text = re.sub(r"\s*·?\s*\b\d+ of \d+\b", "", "\n".join(body))
    if not " ".join(text.split()):
        text = str((ask or {}).get("cmd") or (ask or {}).get("text") or clean[q_start])
    return hashlib.sha1(" ".join(text.split()).encode()).hexdigest()[:12]


def _parse_prompt(rd, *, path="", login=None):
    """(ask, no_key, prompt_hash) for a live Claude safety prompt, or None (picker, draft, non-Yes/No menu, anything else)."""
    tail = [str(x) for x in rd.get("tail") or []]
    if (rd.get("draft") or "").strip():
        return None
    ask = ade_common.prompt_ask(tail)
    if not ask or ask.get("agent") != "claude" or ask.get("kind") != "permission":
        return None
    loc = _locate(tail)
    if not loc or _is_picker(loc, tail, path, login):
        return None
    opts = loc[7]
    if not YES_RE.match(opts[0][1]):
        return None
    no = next((k for k, label in opts[1:] if NO_RE.match(label)), None)
    return (ask, no, _hash_loc(ask, loc)) if no else None


def safety_ask(rd, *, path="", login=None):
    """The live Claude permission prompt on screen, or None (a picker, unsent text of yours, anything else)."""
    parsed = _parse_prompt(rd, path=path, login=login)
    return parsed[0] if parsed else None


def prompt_h(ask, tail):
    """The prompt's identity: its full command body above the question, less queue counters, countdowns and status bars."""
    lines = [str(x) for x in tail]
    if loc := _locate(lines):
        return _hash_loc(ask, loc)
    text = str((ask or {}).get("cmd") or (ask or {}).get("text") or "")
    return hashlib.sha1(" ".join(text.split()).encode()).hexdigest()[:12]


def session(r):
    ag = r.get("agent") or {}
    return str(ag.get("created") or ag.get("pane_key") or "")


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


def _check_step(r, h, now):
    """Run decide() under the card lock. Persists seen/handback now; denials are committed only after send succeeds."""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = card.get("safety") if (card.get("safety") or {}).get("session") == session(r) else {"session": session(r)}
        was = bool(s.get("handback"))
        verdict, why = decide(s, h, now)
        wait_until = s["seen"][h] + GRACE if verdict == "wait" else 0.0
        if verdict != "deny":
            if verdict == "user" and not was:
                ws_state.append_activity(card, f"Safety prompt left for you: {why}", kind="full_send", ok=False)
            card["safety"] = s
            ws_state.save(card)
    if verdict == "user" and not was:
        diag.event("guard", guard="safety", did="ask")
    return verdict, wait_until


def _record_deny(r, h, now):
    """Commit a refusal after the key was delivered to the terminal."""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = card.get("safety") if (card.get("safety") or {}).get("session") == session(r) else {"session": session(r)}
        s.setdefault("denies", []).append({"ts": now, "h": h})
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
    if not LAUNCHED_RE.fullmatch(str(ag.get("session") or "")):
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


def _wait_next(handle, prev_h, settle, *, path="", login=None):
    """Wait for the just-refused prompt `prev_h` to clear or advance. Returns (rd | None, changed)."""
    rd = None
    for _ in range(POLL_TRIES):
        time.sleep(settle)
        try:
            rd = greenlight.orca("terminal", "read", "--terminal", handle, "--limit", "60")["terminal"]
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "TargetGone":
                return None, True
            return None, False
        parsed = _parse_prompt(rd, path=path, login=login)
        if parsed is None or parsed[2] != prev_h:
            return rd, True
    return rd, False


def deny_one(r, term, now, *, path="", login=None, gen=None):
    """Refuse the prompt on screen: ("deny"|"wait"|"user"|"", prompt_hash)."""
    _w, _ag, handle, rd = term
    parsed = _parse_prompt(rd, path=path, login=login)
    if not parsed:
        return "", ""
    ask, no, h = parsed
    verdict, wait_until = _check_step(r, h, now)
    if verdict == "wait":
        fullsend.wake(r, wait_until)
    elif verdict == "deny":
        if gen is not None and not (fullsend.is_member(r) and fullsend.generation(r) == gen):
            return "", h
        greenlight.orca("terminal", "send", "--terminal", handle, "--text", no)
        _record_deny(r, h, now)
        with contextlib.suppress(OSError):
            greenlight.note(r["name"], f"full send refused a Claude Code safety prompt: {str(ask.get('text') or '')[:200]}")
    return verdict, h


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
    n, verdict, still_waiting = 0, "", False
    while n <= MAX_DENIES:
        if not (fullsend.is_member(r) and fullsend.generation(r) == gen):
            return n, "", True
        try:
            verdict, h = deny_one(r, (w, ag, handle, rd), time.time(), path=path, login=login, gen=gen)
        except Exception:  # noqa: BLE001 - a failed send leaves the prompt untouched for the next tick/user
            return n, "", True
        if verdict != "deny":
            still_waiting = verdict == "user" or (verdict == "" and _screen_waiting(rd, path=path, login=login))
            return n, verdict, still_waiting
        n += 1
        rd, changed = _wait_next(handle, h, settle, path=path, login=login)
        if rd is None:
            return n, verdict, not changed
        if not changed:
            return n, verdict, True
        if not _parse_prompt(rd, path=path, login=login):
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
        except Exception:  # noqa: BLE001 - one bad workspace never aborts the rest of the fleet
            continue
        if n:
            if not still_waiting:
                r["agent"] = {**r["agent"], "state": "working"}
                r["next"] = {**r["next"], "owner": "working"}
            done.append(f"refused {n} safety prompt(s) for {r['name']}")
        elif verdict == "wait":
            r["next"] = {**r["next"], "asked": True}  # phase_me skips it: the woken tick refuses it, or asks you then
    return done
