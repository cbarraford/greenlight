#!/usr/bin/env python3
"""safety_prompts: Full send refuses Claude Code's built-in safety prompts instead of leaving them for the user overnight.

Under bypassPermissions, Claude Code still stops on its own safety checks ("This shell -c script runs rm and could not be
checked · Do you want to proceed?"). Bypass approves every other tool call, so on a bypass Claude agent a permission prompt
is one of these. Nobody watches a full-send pane: one sat 9 h waiting. A prompt still up GRACE seconds after the tick first
saw it gets its "No": refusing runs nothing, and the agent hears the check refused it and works around it. A queue from
parallel subagents is refused in one pass.

Loop guard, per agent session (a new dispatch starts a new one): the same command proposed again after its refusal, or a
MAX_DENIES-th prompt, goes to the user as the usual agent-waiting question, and from then on every prompt in that session is
theirs. Questions (AskUserQuestion pickers) are never answered here.

Stdlib only.
"""
import hashlib
import re
import time

import diag
import fullsend
import greenlight
import harness
import ws_state

GRACE = 60       # seconds a prompt stays up first: you may be at the pane
MAX_DENIES = 6   # refusals per agent session; the next prompt is yours: room for a queue of parallel subagents
NO_RE = re.compile(r"no\b", re.I)
PICKER_RE = re.compile(r"^\s*(?:☐|☒|Ask · |←)")  # an AskUserQuestion's chip or tabs: a question for you, never refused


def candidate(r):
    """A full-send row whose bypass Claude agent waits, and not on a question: worth reading its screen."""
    ag = r.get("agent") or {}
    return (fullsend.is_member(r) and ag.get("state") == "waiting" and ag.get("type") == "claude"
            and (ag.get("asking") or {}).get("kind") != "question" and harness.conf("claude").get("bypass") is True)


def safety_ask(rd):
    """The live Claude permission prompt on screen, or None (a picker, unsent text of yours, anything else)."""
    import ade_common  # noqa: PLC0415
    tail = [str(x) for x in rd.get("tail") or []]
    if (rd.get("draft") or "").strip() or any(PICKER_RE.match(x) for x in tail):
        return None
    ask = ade_common.prompt_ask(tail)
    return ask if ask and ask.get("agent") == "claude" and ask.get("kind") == "permission" else None


def prompt_h(ask, tail):
    """The prompt's identity: its command, else (Claude's boxed subagent prompt, where prompt_ask reads none) the block from
    the last rule down, less the queue's "2 of 4" counter."""
    lines = [str(x) for x in tail]
    top = max((i for i, x in enumerate(lines) if set(x.strip()) == {"─"}), default=-1)
    text = str(ask.get("cmd") or "") or re.sub(r"\s*·?\s*\b\d+ of \d+\b", "", "\n".join(lines[top + 1:]))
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


def _step(r, h, now):
    """decide() under the card lock, with its activity line; the session record resets with a new agent session."""
    with ws_state.lock():
        card = ws_state.load(r["card"])
        s = card.get("safety") if (card.get("safety") or {}).get("session") == session(r) else {"session": session(r)}
        was = bool(s.get("handback"))
        verdict, why = decide(s, h, now)
        if verdict == "deny":
            s["denies"].append({"ts": now, "h": h})
            ws_state.append_activity(card, "Refused a Claude Code safety prompt", kind="full_send")
        elif verdict == "user" and not was:
            ws_state.append_activity(card, f"Safety prompt left for you: {why}", kind="full_send", ok=False)
        card["safety"] = s
        ws_state.save(card)
    if verdict == "deny" or verdict == "user" and not was:
        diag.event("guard", guard="safety", did="deny" if verdict == "deny" else "ask")
    return verdict


def deny_one(r, term, now):
    """Refuse the prompt on screen: "deny" when its "No" went, else "wait", "user" or "" (no safety prompt there)."""
    _w, _ag, handle, rd = term
    import dash  # noqa: PLC0415
    ask = safety_ask(rd)
    no = ask and next((k for k, label in dash.menu(rd.get("tail") or []) if NO_RE.match(label.strip())), None)
    if not no:
        return ""
    verdict = _step(r, prompt_h(ask, rd.get("tail") or []), now)
    if verdict == "wait":
        fullsend.wake(r, now + GRACE)
    elif verdict == "deny":  # the key goes to the terminal classified just now, as full send's (not your) answer
        greenlight.orca("terminal", "send", "--terminal", handle, "--text", no)
        hf = greenlight.history_file(r["name"])
        hf.parent.mkdir(parents=True, exist_ok=True)
        with hf.open("a") as f:
            f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} full send refused a Claude Code safety prompt: {str(ask.get('text') or '')[:200]}\n")
    return verdict


def run(rows, settle=1.5):
    """Refuse each full-send agent's queue of safety prompts. A row refused, or waiting out GRACE, is off the user this tick."""
    import dash  # noqa: PLC0415
    done = []
    for r in rows:
        if not candidate(r):
            continue
        n, verdict = 0, "deny"
        while verdict == "deny" and n <= MAX_DENIES and not isinstance(term := dash.waiting_term(r["name"]), str):
            if (verdict := deny_one(r, term, time.time())) == "deny":
                n += 1
                time.sleep(settle)  # the next queued prompt draws
        if n:
            r["agent"] = {**r["agent"], "state": "working"}
            r["next"] = {**r["next"], "owner": "working"}
            done.append(f"refused {n} safety prompt(s) for {r['name']}")
        elif verdict == "wait":
            r["next"] = {**r["next"], "asked": True}  # phase_me skips it: the woken tick refuses it, or asks you then
    return done
