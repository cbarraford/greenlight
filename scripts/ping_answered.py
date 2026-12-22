#!/usr/bin/env python3
"""Close a workspace's "agent is waiting on you" question the moment its agent is answered, not at the next scan.

The dashboards lift a workspace to "Needs you" while a question about it is open, and only a scan used to close one: after
you answered the agent in its terminal the hex kept saying "Needs you" for a minute or more. `dash.py stream` calls sweep()
on every frame, on the host the workspace lives on. An answered question is resolved there and then (the outbox line reaches
every open dashboard, on this machine or another), and that one workspace is rescanned: now, and once more when the agent's
turn ends.

An agent that merely stopped looking stuck isn't proof: a background task wakes it for a moment while its question still
stands. Proof is your prompt in its transcript after the reply that asked, or its permission, plan or question prompt gone
from the screen, in the same session of the same pane.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import diag  # noqa: E402

WAITING = "agent is waiting"  # how greenlight.waiting_action starts: the row is yours because of its agent's prompt
_ANSWERED: dict[str, tuple[Any, ...]] = {}  # workspace id -> the ask already proved answered, until a scan replaces it
_FINISHING: dict[str, tuple[Any, Any]] = {}  # workspace id -> the pane whose answered turn still runs


def _agent(w: dict[str, Any], pane: tuple[Any, Any]) -> dict[str, Any] | None:
    """The live agent in that pane, in the same session of it."""
    return next((a for a in w.get("agents") or [] if isinstance(a, dict) and pane[0] and a.get("paneKey") == pane[0]
                 and (pane[1] is None or a.get("createdAt") == pane[1])), None)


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


def proved(row: dict[str, Any], w: dict[str, Any]) -> bool:
    """Whether the agent the scan found waiting in row has been answered since, by the live listing's worktree w."""
    pane_key, created, asked, said_h, *_ = _ask(row["agent"])
    ag = _agent(w, (pane_key, created))
    if not ag or any(isinstance(a, dict) and a.get("state") == "waiting" for a in w.get("agents") or []):
        return False  # gone, or something there still waits on you
    kind = str(ag.get("agentType") or "")
    if asked and asked != "reply":
        if not (ag.get("handle") and str(pane_key).startswith("basement:")):
            return False  # another ADE's screen: its scan says
        import ade_basement  # noqa: PLC0415
        return ade_basement.prompt_gone(ag["handle"], kind)
    if not said_h or ade_common.said_hash(ag.get("said")) == said_h:
        return False  # still on the reply that asked
    return ade_common.agent_answered(kind, row["path"], said_h, since_ms=ag.get("createdAt"), login=_login(ag, kind),
                                     session_id=ag.get("sessionId"))


def _close(wid: str, asked: Any, pings: dict[str, Any]) -> None:
    """Resolve the open question about this agent's prompt; another one asked under the workspace's id stays."""
    import decisions  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import ping_validity  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    keys = [wid] + ([f"@trust:{wid}"] if asked == "trust" else [])
    if not any(k in pings for k in keys):
        return
    recs = [r for r in decisions.load() if r.get("key") in keys and decisions.is_open(r)]
    for key in keys:
        rec = next((r for r in reversed(recs) if r["key"] == key), None)
        if key not in pings or not rec or rec.get("user_reopened"):
            continue
        if key == wid and not (rec.get("kind") == "agent-waiting" and WAITING in str(rec.get("raw") or rec.get("question"))):
            continue
        greenlight.resolve(key, "its agent was answered")
        diag.event("ping_clear", ping_kind=ping_validity.ping_kind_token(rec.get("kind")), via="answered", reason="agent_answered", ws_h=diag.h(wid))
        if key == wid:  # orchestrate.phase_me's marker: the same words asked again are a new question
            for name in (ws_state.safe(wid), ws_state.safe(wid) + ".generated"):
                (greenlight.STATE / "me-pings" / name).unlink(missing_ok=True)


def _rescan(path: str, reason: str) -> None:
    """Rescan just this workspace now (its micro-tick), where a scheduled tick would run at all."""
    import microtick  # noqa: PLC0415
    if microtick.orchestrator_enabled() and microtick.enqueue(path, reason, blocking=False, immediate=True):
        import auto  # noqa: PLC0415
        auto.drain_microticks()


def _sweep_row(row: dict[str, Any], w: dict[str, Any], pings: dict[str, Any]) -> None:
    wid, agent, nxt = row["id"], row.get("agent") or {}, row.get("next") or {}
    if (pane := _FINISHING.get(wid)) and (ag := _agent(w, pane) or {}).get("state") != "working":
        del _FINISHING[wid]
        if ag:
            _rescan(row["path"], "agent_waiting" if ag.get("state") == "waiting" else "agent_done")
    if nxt.get("owner") != "me" or not str(nxt.get("action") or "").startswith(WAITING):
        _ANSWERED.pop(wid, None)
        return
    ask = _ask(agent)
    if _ANSWERED.get(wid) != ask:
        _ANSWERED.pop(wid, None)
        if not proved(row, w):
            return
        _ANSWERED[wid] = ask
        if (_agent(w, (ask[0], ask[1])) or {}).get("state") == "working":
            _FINISHING[wid] = (ask[0], ask[1])
        _close(wid, ask[2], pings)
        _rescan(row["path"], "answer")
    w["answered"] = True  # dashboard_rows.update_agent: the row waits on that scan, not on you


def sweep(frame: Any, live: dict[str, tuple[dict[str, Any], Any]]) -> None:
    """One stream frame's look at every workspace the last scan left waiting on you. Never fails the frame."""
    try:
        rows = frame.scan.get("rows") or []
        import greenlight  # noqa: PLC0415
        pings = greenlight.pinged()
    except Exception as e:  # noqa: BLE001 - no scan yet, or an unreadable one: snapshot() says so
        diag.event("ping_answered", op="load", **diag.failure(e))
        return
    for row in rows:
        try:
            if row.get("id") in live and row.get("path"):
                _sweep_row(row, live[row["id"]][0], pings)
        except Exception as e:  # noqa: BLE001 - one workspace's transcript or lock never stops the others
            diag.event("ping_answered", op="sweep", **diag.failure(e))
