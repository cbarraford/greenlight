#!/usr/bin/env python3
"""Close a workspace's "agent is waiting on you" question the moment its agent is answered, not at the next scan.

The dashboards lift a workspace to "Needs you" while a question about it is open, and only a scan used to close one: after
you answered the agent in its terminal the hex kept saying "Needs you" for a minute or more. `dash.py stream --trees` (what
the app runs) calls sweep() on every frame, on the host the workspace lives on. An answered question is resolved there and
then (the outbox line reaches every open dashboard, on this machine or another), and that one workspace is rescanned: now,
and once more when the agent's turn ends.

An agent that merely stopped looking stuck isn't proof: a background task wakes it for a moment while its question still
stands. Proof is your prompt in its transcript after the reply that asked, or its permission, plan or question prompt gone
from the screen, in the same session of the same pane.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import diag  # noqa: E402

WAITING = "agent is waiting"  # how greenlight.waiting_action starts: the row is yours because of its agent's prompt
_ANSWERED: dict[str, tuple[Any, ...]] = {}  # workspace id -> (the scan, the ask it read) already proved answered
_ON_SCREEN: dict[str, tuple[Any, ...]] = {}  # workspace id -> the ask its live listing showed too, so its going can be seen
_FINISHING: dict[str, tuple[Any, Any]] = {}  # workspace id -> the pane whose answered turn still runs
_TRUST: dict[str, tuple[Any, Any]] = {}  # workspace id -> (its open trust question, the pane that is about)


def _agent(w: dict[str, Any], pane: tuple[Any, Any] | None) -> dict[str, Any] | None:
    """The live agent in that pane, in the same session of it."""
    return next((a for a in w.get("agents") or [] if isinstance(a, dict) and pane and pane[0] and a.get("paneKey") == pane[0]
                 and (pane[1] is None or a.get("createdAt") == pane[1])), None)


def _waits(w: dict[str, Any]) -> bool:
    return any(isinstance(a, dict) and a.get("state") == "waiting" for a in w.get("agents") or [])


def _ask(agent: dict[str, Any]) -> tuple[Any, ...]:
    """What identifies the prompt the scan read: its pane and session, its kind, and its reply or its text."""
    raw = agent.get("asking")
    asking: dict[str, Any] = raw if isinstance(raw, dict) else {}
    said_h = asking.get("said_h") or ade_common.said_hash(agent.get("said"))
    return agent.get("pane_key"), agent.get("created"), asking.get("kind"), said_h, asking.get("text"), asking.get("cmd")


def _login(ag: dict[str, Any], kind: str) -> str | None:
    if kind not in ("claude", "codex") or not str(ag.get("paneKey")).startswith("basement:"):
        return None
    import ade_basement  # noqa: PLC0415
    return ade_basement._agent_home(ag.get("session"), kind)


def _prompt_gone(ag: dict[str, Any]) -> bool:
    """The prompt left the agent's screen. Another ADE's screen isn't read here: its scan says."""
    if not (ag.get("handle") and str(ag.get("paneKey")).startswith("basement:")):
        return False
    import ade_basement  # noqa: PLC0415
    return ade_basement.prompt_gone(ag["handle"], str(ag.get("agentType") or ""))


def proved(row: dict[str, Any], w: dict[str, Any]) -> bool:
    """Whether the agent the scan found waiting in row has been answered since, by the live listing's worktree w."""
    ask = _ask(row["agent"])
    ag = _agent(w, (ask[0], ask[1]))
    if ag and ag.get("state") == "waiting":
        _ON_SCREEN[row["id"]] = ask
    if not ag or _waits(w):
        return False  # gone, or something there still waits on you
    kind, asked, said_h = str(ag.get("agentType") or ""), ask[2], ask[3]
    if asked and asked != "reply":
        return _prompt_gone(ag)
    sid = row["agent"].get("sid")  # the session that asked: its pane may hold another by now
    known = sid or sum(a.get("agentType") == kind for a in w["agents"]) == 1  # else a sibling's session could pass for it
    if known and said_h and ade_common.said_hash(ag.get("said")) != said_h and ade_common.agent_answered(
            kind, row["path"], said_h, since_ms=ag.get("createdAt"), login=_login(ag, kind), session_id=sid):
        return True
    # A prompt the scan could only call waiting. A pick from Claude's menus leaves no prompt in its transcript, and an agent
    # with no reply on record has none to read. Any other question is part of a reply, and only the transcript answers it.
    return not asked and (kind == "claude" or not said_h) and _ON_SCREEN.get(row["id"]) == ask and _prompt_gone(ag)


def _resolve(key: str, rec: dict[str, Any]) -> None:
    import greenlight  # noqa: PLC0415
    import ping_validity  # noqa: PLC0415
    greenlight.resolve(key, "its agent was answered", only=rec)
    diag.event("ping_clear", ping_kind=ping_validity.ping_kind_token(rec.get("kind")), via="answered", reason="agent_answered",
               ws_h=diag.h(key.removeprefix("@trust:")))


def _open(key: str) -> dict[str, Any] | None:
    import decisions  # noqa: PLC0415
    rec = next((r for r in reversed(decisions.load()) if r.get("key") == key and decisions.is_open(r)), None)
    return None if rec and rec.get("user_reopened") else rec


def _scans(data: dict[str, Any]) -> tuple[Any, dict[Any, Any]]:
    """Which scan read each row: the full scan, and the start of each one-workspace scan since (it keeps the file's id)."""
    return (data.get("scan_id"), data.get("ts")), {p.get("id"): p.get("started_ns") for p in data.get("row_patches") or []}


def _waiting_ping(wid: str, pings: dict[str, Any]) -> dict[str, Any] | None:
    """The open question about wid's waiting agent; None for any other one asked under the workspace's id."""
    rec = _open(wid) if wid in pings else None
    return rec if rec and rec.get("kind") == "agent-waiting" and WAITING in str(rec.get("raw") or rec.get("question")) else None


def _close(wid: str, ask: tuple[Any, ...], rec: dict[str, Any], scan: Any) -> bool:
    """Resolve rec when it is about that ask, as that scan read it."""
    import greenlight  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    # A scan saves its rows before its tick asks about them. Read after the question, so a newer one always shows here, also
    # one in the same words.
    last = json.loads((greenlight.STATE / "last.json").read_text())
    full, alone = _scans(last)
    if (full, alone.get(wid)) != scan or not any(r.get("id") == wid and _ask(r.get("agent") or {}) == ask for r in last["rows"]):
        return False
    _resolve(wid, rec)
    for name in (ws_state.safe(wid), ws_state.safe(wid) + ".generated"):  # orchestrate.phase_me's marker: the same words
        (greenlight.STATE / "me-pings" / name).unlink(missing_ok=True)  # asked again are a new question
    return True


def _rescan(path: str, reason: str) -> None:
    """Rescan just this workspace now (its micro-tick), where a scheduled tick would run at all."""
    import microtick  # noqa: PLC0415
    if microtick.orchestrator_enabled() and microtick.enqueue(path, reason, blocking=False, immediate=True):
        import auto  # noqa: PLC0415
        auto.drain_microticks()


def _sweep_row(row: dict[str, Any], w: dict[str, Any], pings: dict[str, Any], scan: Any) -> None:
    wid, nxt = row["id"], row.get("next") or {}
    if (pane := _FINISHING.get(wid)) and (ag := _agent(w, pane) or {}).get("state") != "working":
        del _FINISHING[wid]
        if ag:
            _rescan(row["path"], "agent_waiting" if ag.get("state") == "waiting" else "agent_done")
    if nxt.get("owner") != "me" or not str(nxt.get("action") or "").startswith(WAITING):
        _ANSWERED.pop(wid, None)
        return
    ask = _ask(row["agent"])
    done = _ANSWERED.get(wid)
    if done and (done[1:] != ask or _waits(w)):
        done = None  # another question, or the same words asked again
    # The tick can ask well after its scan, so also after your answer: a question that opens now is checked again, since the
    # agent may have asked the same thing anew meanwhile.
    rec = _waiting_ping(wid, pings)
    if rec or not done or done[0] != scan:
        if not proved(row, w):
            _ANSWERED.pop(wid, None)
            return
        closed = bool(rec and _close(wid, ask, rec, scan))
        _ANSWERED[wid] = (scan, *ask)  # only now: a close that failed is tried again on the next frame
        if closed or not done:
            if (_agent(w, (ask[0], ask[1])) or {}).get("state") == "working":
                _FINISHING[wid] = (ask[0], ask[1])
            _rescan(row["path"], "answer")
    w["answered"] = True  # dashboard_rows.update_agent: the row waits on that scan, not on you


def _sweep_trust(key: str, live: dict[str, tuple[dict[str, Any], Any]], row: dict[str, Any] | None) -> None:
    """A trust prompt's own question, asked at launch: often before a scan has seen the agent wait, or accepted before a frame
    has."""
    if not (rec := _open(key)):
        return
    wid, asked = key.removeprefix("@trust:"), (rec["id"], rec.get("asked"))  # asking again can reopen the same record
    w = live[wid][0] if wid in live else {}
    on_it = next((a for a in w.get("agents") or [] if isinstance(a, dict) and (a.get("asking") or {}).get("kind") == "trust"), None)
    if on_it:
        _TRUST[wid] = asked, (on_it.get("paneKey"), on_it.get("createdAt"))
        return
    if wid not in _TRUST or _TRUST[wid][0] != asked:  # just asked, maybe since this listing: another launch's pane can't answer it
        ask = _ask((row or {}).get("agent") or {})
        _TRUST[wid] = asked, (ask[:2] if ask[2] == "trust" else None)
        return
    ag = _agent(w, _TRUST[wid][1])
    if ag and _prompt_gone(ag):
        _resolve(key, rec)
        _TRUST.pop(wid, None)
        _rescan(w.get("path") or wid, "answer")


def _try(step: Callable[..., None], *args: Any) -> None:
    """One workspace's transcript or lock never stops the others, or the frame."""
    try:
        step(*args)
    except Exception as e:  # noqa: BLE001
        diag.event("ping_answered", op="sweep", **diag.failure(e))


def sweep(frame: Any, live: dict[str, tuple[dict[str, Any], Any]]) -> None:
    """One stream frame's look at every workspace whose agent waits on you. Never fails the frame."""
    try:
        import greenlight  # noqa: PLC0415
        pings, rows, (full, alone) = greenlight.pinged(), frame.scan.get("rows") or [], _scans(frame.scan)
    except FileNotFoundError:  # no scan yet: nothing was read to have been answered
        return
    except Exception as e:  # noqa: BLE001 - an unreadable scan: snapshot() says so
        diag.event("ping_answered", op="load", **diag.failure(e))
        return
    for r in rows:
        if r.get("id") in live and r.get("path"):
            _try(_sweep_row, r, live[r["id"]][0], pings, (full, alone.get(r["id"])))
    by_id = {r.get("id"): r for r in rows}
    for key in pings:
        if key.startswith("@trust:"):
            _try(_sweep_trust, key, live, by_id.get(key.removeprefix("@trust:")))
