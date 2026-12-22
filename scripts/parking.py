"""A parked workspace that needs you comes back to the floor by itself, also one parked by hand.

"(parked)" in a goal keeps a workspace off the dashboard's floor and out of the orchestrator's work. When it needs you (its agent
waits on an answer, it's your move, someone is blocked on you, an open question names it), the snapshot shows it on the floor at
once (dash_rpc/snapshot.py) and the next tick takes "(parked)" out of its goal (run(), from orchestrate.tick), so it stays there and
greenlight works on it again until it's parked again.

Parking one that already needs you has to hold, or it would jump straight back: parks.json ({worktree id: need}) keeps what it needed
you for when you parked it. Only another need brings it back. A park writes FRESH, and the next tick puts the need's own digest there.
"""
from __future__ import annotations

import contextlib
import importlib
from pathlib import Path
from typing import Any

import ade_common
from _gl import paths, state_io
from gl_core.evaluator import PARKED_RE

FRESH = "fresh"  # just parked: whatever it needs you for now is what you parked it with
NEEDS = ("needs", "raised", "crashed")  # dashboard_rows.state_of's states that are yours, as the page's MINE


def _file() -> Path:
    return paths.home() / "parks.json"


def holds() -> dict[str, str]:
    got = state_io.read_json(_file(), {})
    return got if isinstance(got, dict) else {}


def _set(wid: str, need: str | None, was: str | None = None) -> None:
    """Record (or, with None, forget) what a parked workspace needed you for. was: only while that's still what is recorded."""
    with ade_common.locked(_file()):
        got = holds()
        if was is not None and got.get(wid) != was or got.get(wid) == need:
            return
        if need is None:
            got.pop(wid, None)
        else:
            got[wid] = need
        state_io.write_json_atomic(_file(), got, mode=0o600)


def says_parked(goal: Any) -> bool:
    return bool(PARKED_RE.search(goal or ""))


def goal_set(wid: str, before: Any, after: Any, again: bool = False) -> None:
    """You changed a goal: a park holds against what it needs you for now. again: you parked it, though its goal said so already."""
    if not says_parked(after):
        _set(wid, None)
    elif again or not says_parked(before):
        _set(wid, FRESH)


def open_questions() -> dict[str, str]:
    """{worktree id: decision id} for every question you haven't answered."""
    import decisions  # noqa: PLC0415
    return {str(w["worktree_id"]): str(r.get("id") or r.get("key"))
            for r in decisions.load() if decisions.is_open(r)
            for w in [r, *(r.get("workspaces") or [])] if w.get("worktree_id")}


def need(r: dict[str, Any], blocks: Any, card: dict[str, Any], asked: dict[str, str]) -> str:
    """What this row needs you for, as a digest that stays the same while it's the same thing; "" when it doesn't."""
    import dashboard_rows  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    ag, nxt = r["agent"], r["next"]
    state = dashboard_rows.state_of(r, blocks)[0]
    if ag.get("state") == "waiting":  # not its time: a pane's moves with every repaint
        what = ("waiting", greenlight.prompt_text(ag) or ag.get("last"))
    elif drift := card.get("steward_drift"):
        what = ("drift", drift.get("kind") if isinstance(drift, dict) else "")
    elif state == "needs":
        what = ("block", (lifestage.block_of(r, blocks) or {}).get("reason"))
    elif state in NEEDS:
        what = (state, f"{nxt.get('step')} {nxt.get('action')}")
    elif r.get("id") in asked:
        what = ("asked", asked[r["id"]])
    else:
        return ""
    return ws_state.digest(f"{what[0]}:{what[1]}")


def _unpark(r: dict[str, Any], boards: dict[str, Any]) -> bool:
    """False when another host has a copy that isn't parked: greenlight works on it there, and two hosts on one PR would fight."""
    dash: Any = importlib.import_module("dash")
    import peers  # noqa: PLC0415
    return not peers.has_live_copy(r, boards) and not dash.park(r["name"], False, r["id"], why="as it needs you").get("error")


def run(rows: list[dict[str, Any]], cards: dict[str, Any], known: list[dict[str, Any]]) -> list[str]:
    """The tick's: unpark each row that needs you for something new; -> their names. known: every row of the last full scan."""
    import dashboard_rows  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    import microtick  # noqa: PLC0415
    import peers  # noqa: PLC0415
    held, asked, blocks, done = holds(), open_questions(), lifestage.blocks(), []
    for r in rows:
        wid, was = r["id"], held.get(r["id"])
        if r.get("hostId") or not dashboard_rows.parked_by_hand(r, r):
            if was and was != FRESH:  # a fresh one was parked after this scan
                _set(wid, None, was)
            continue
        now = need(r, blocks, cards.get(str(r.get("card"))) or {}, asked)
        if was == FRESH or not now:
            if was:
                _set(wid, now or None, was)
        elif now != was and holds().get(wid) == was and _unpark(r, peers.boards()):  # holds(): not parked again since this tick began
            r["_unparked"] = True
            done.append(r["name"])
            with contextlib.suppress(OSError, ValueError):  # its real step is the next scan's
                if microtick.orchestrator_enabled():
                    microtick.enqueue(r["path"], "recheck")
    ids = {r["id"] for r in known}
    for wid in [w for w, v in held.items() if w not in ids and v != FRESH]:  # the workspace is gone
        _set(wid, None, held[wid])
    return done


def asking(name: str) -> dict[str, Any] | None:
    """The last scan's row of a parked workspace whose agent waits on you now, unless you parked it with that question. The answer
    you're about to send unparks it: the tick that would have can come after the agent has moved on."""
    dash: Any = importlib.import_module("dash")
    last = state_io.read_json(paths.home() / "last.json", {})
    for r in last.get("rows", []) if isinstance(last, dict) else []:
        if r.get("name") == name and says_parked(r.get("comment")) and r.get("id") not in holds():
            live = dash.live_agents().get(r["id"])
            return r if live and says_parked(live[0].get("comment")) and (live[1] or {}).get("state") == "waiting" else None
    return None


def answered(r: dict[str, Any] | None) -> None:
    import peers  # noqa: PLC0415
    if r:
        with contextlib.suppress(Exception):  # the answer is sent: a goal that can't be written must not say it wasn't
            _unpark(r, peers.read_cache()["peers"])  # the cached boards: you're waiting on this call
