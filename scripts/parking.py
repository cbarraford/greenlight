"""A parked workspace that needs you comes back to the floor by itself, also one parked by hand.

"(parked)" in a goal keeps a workspace off the dashboard's floor and out of the orchestrator's work. When it needs you (its agent
waits on an answer, it's your move, someone is blocked on you, an open question names it), the snapshot shows it on the floor at
once (dash_rpc/snapshot.py) and the next tick takes "(parked)" out of its goal (run(), from orchestrate.tick), so it stays there and
greenlight works on it again until it's parked again.

Parking one that already needs you has to hold, or it would jump straight back: parks.json keeps, by worktree id, what it needed you
for when you parked it ({"held": digests, "at": ns}). Only something else brings it back. An answer you give one that came back marks
it {"back": true}: it's owed its unpark even when the goal can't be written now, or its agent has moved on by the next tick.
"""
from __future__ import annotations

import contextlib
import importlib
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import ade_common
from _gl import paths, state_io
from gl_core.evaluator import PARKED_RE

NEEDS = ("raised", "crashed")  # dashboard_rows.state_of's states that are yours besides "needs", which waiting() and block_of() split
OWN = "own"  # the kind of greenlight's own question about the row's step: the same need said again, not another one
Needs = dict[str, str]  # {digest: kind} of everything it needs you for


def _file() -> Path:
    return paths.home() / "parks.json"


def records() -> dict[str, dict[str, Any]]:
    got = state_io.read_json(_file(), {})
    return {k: v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _set(wid: str, rec: dict[str, Any] | None, *was: dict[str, Any] | None) -> None:
    """Record (or, with None, forget) a park. was: only while that's still what is recorded."""
    with ade_common.locked(_file()):
        got = records()
        if was and got.get(wid) != was[0] or got.get(wid) == rec:
            return
        if rec is None:
            got.pop(wid, None)
        else:
            got[wid] = rec
        state_io.write_json_atomic(_file(), got, mode=0o600)


def says_parked(goal: Any) -> bool:
    return isinstance(goal, str) and bool(PARKED_RE.search(goal))


def open_questions() -> dict[str, dict[str, bool]]:
    """{worktree id: {decision id: whether it's greenlight's own question about that row's step}} for every question you haven't answered."""
    import decisions  # noqa: PLC0415
    out: dict[str, dict[str, bool]] = {}
    for r in decisions.load():
        if decisions.is_open(r):
            for wid in _names(r):
                out.setdefault(wid, {})[_did(r)] = r.get("key") == wid
    return out


def _did(r: dict[str, Any]) -> str:
    return str(r.get("id") or r.get("key"))


def _asked(did: str) -> str:
    import ws_state  # noqa: PLC0415
    return ws_state.digest(f"asked:{did}")


def _names(r: dict[str, Any]) -> set[str]:
    return {str(w["worktree_id"]) for w in [r, *(r.get("workspaces") or [])] if w.get("worktree_id")}


def needs(r: dict[str, Any], blocks: Any, card: dict[str, Any], asked: dict[str, dict[str, bool]]) -> Needs:
    """What this row needs you for, each as a digest that stays the same while it's the same thing."""
    import dashboard_rows  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import lifestage  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    ag, nxt, what = r["agent"], r["next"], []
    if ag.get("state") == "waiting":  # not its time: a pane's moves with every repaint
        what.append(("waiting", greenlight.prompt_text(ag) or ag.get("last")))
    if drift := card.get("steward_drift"):
        what.append(("drift", drift.get("kind") if isinstance(drift, dict) else ""))
    if b := lifestage.block_of(r, blocks):
        what.append(("block", b.get("reason")))
    if (state := dashboard_rows.state_of(r, blocks)[0]) in NEEDS and not r.get("_watchdog"):  # a stall needs you through its question
        what.append((state, f"{nxt.get('step')} {nxt.get('action')}"))
    out = {ws_state.digest(f"{k}:{v}"): k for k, v in what}
    return out | {_asked(d): OWN if own else "asked" for d, own in asked.get(r["id"], {}).items()}


def new_need(now: Needs, rec: dict[str, Any] | None) -> bool:
    """Whether it needs you for something it didn't when you parked it. greenlight asking about what you parked it with isn't new."""
    facts = [d for d, kind in now.items() if kind != OWN] or now
    return bool((rec or {}).get("back")) or not set(facts) <= set((rec or {}).get("held") or [])


def by_hand(r: dict[str, Any], w: dict[str, Any]) -> bool:
    """A row whose "(parked)" (in w's goal) is this host's to take out: not greenlight's own park, nor another host's row."""
    import dashboard_rows  # noqa: PLC0415
    return not r.get("hostId") and dashboard_rows.parked_by_hand(w, r)


def _live() -> Any:
    dash: Any = importlib.import_module("dash")
    return dash.live_agents()


def current(live: Any, only: str | None = None) -> dict[str, tuple[bool, Needs]]:
    """{worktree id: (parked by hand, what it needs you for)}: the last scan's rows with their live agents (live: dash.live_agents()),
    as the snapshot draws them, or with None as that scan saw them, which is what the tick reads."""
    import blocking  # noqa: PLC0415
    import dashboard_rows  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    last = state_io.read_json(paths.home() / "last.json", {})
    rows = last.get("rows", []) if isinstance(last, dict) else []
    blocks, asked, out = blocking.cached(), open_questions(), {}
    for r in rows if live is None else dashboard_rows.live_rows(rows, live):
        if only in (None, r["id"]):
            w = r
            dashboard_rows._normalize_row(r)
            if live is not None:
                w, ag = live[r["id"]]
                dashboard_rows.update_agent(r, w, ag, time.time() * 1000, False)
            out[r["id"]] = by_hand(r, w), needs(r, blocks, ws_state.load(r.get("card") or r["name"]), asked)
    return out


def back(live: Any, only: str | None = None, kind: str = "") -> set[str]:
    """The worktree ids of the workspaces parked by hand that are on the floor now, as they need you for something new.
    kind: only those with a need of that kind."""
    recs = records()
    return {wid for wid, (parked, now) in current(live, only).items()
            if parked and new_need(now, recs.get(wid)) and (not kind or kind in now.values())}


def wakes(live: Any) -> set[str]:
    """Those this host's next tick brings back for good: its board says so, for the other hosts with a copy (_unpark).
    live: the listing the board is drawn from, so the two can't disagree."""
    import microtick  # noqa: PLC0415
    return back(live) if microtick.orchestrator_enabled() else set()


def _held(wid: str, live: Any) -> list[str]:
    """What it needs you for as you park it. When the workspaces can't be listed now, what the last scan saw."""
    for listing in (lambda: _live() if live is None else live, lambda: None):
        with contextlib.suppress(Exception):
            if got := current(listing(), wid).get(wid):
                return sorted(got[1])
    return []


@contextlib.contextmanager
def changing(wid: str, before: Any, after: Any, again: bool = False, live: Any = None) -> Iterator[None]:
    """Around your change of a goal. A park is recorded first (a snapshot between the two would show it back on the floor), and taken
    back when the goal can't be written; an unpark is forgotten after. again: you parked it, though its goal said so already.
    live: the listing you read its goal from, when you have it."""
    was, park = records().get(wid), says_parked(after) and (again or not says_parked(before))
    if park:
        mine: dict[str, Any] = {"held": _held(wid, live), "at": time.time_ns()}
        _set(wid, mine)
    try:
        yield
    except BaseException:
        if park:  # unless someone parked it since
            _set(wid, was, mine)
        raise
    if not says_parked(after):
        _set(wid, None, was)


def _unpark(r: dict[str, Any], was: dict[str, Any] | None, boards: dict[str, Any]) -> bool:
    """False when it was parked again meanwhile, or another host has a copy that greenlight works on (or brings back) there: two hosts
    on one PR would fight."""
    dash: Any = importlib.import_module("dash")
    import peers  # noqa: PLC0415
    if peers.has_live_copy(r, boards) or records().get(r["id"]) != was:
        return False
    return not dash.park(r["name"], False, r["id"], why="as it needs you").get("error")


def run(rows: list[dict[str, Any]], cards: dict[str, Any], known: list[dict[str, Any]], since: int) -> list[str]:
    """The tick's: unpark each row that needs you for something new; -> their names. known: every row of the last full scan. since: ns,
    from before the rows were read: they say nothing about a park made after it."""
    import lifestage  # noqa: PLC0415
    import microtick  # noqa: PLC0415
    import peers  # noqa: PLC0415
    recs, asked, blocks, done = {k: v for k, v in records().items() if int(v.get("at") or 0) <= since}, open_questions(), lifestage.blocks(), []
    boards: dict[str, Any] | None = None
    for r in rows:
        wid, was = r["id"], recs.get(r["id"])
        if not by_hand(r, r):
            if was:
                _set(wid, None, was)
            continue
        now = needs(r, blocks, cards.get(str(r.get("card"))) or {}, asked)
        if new_need(now, was):
            boards = peers.boards(refresh=True) if boards is None else boards  # now: the other host may have just brought its own back
            if _unpark(r, was, boards):
                r["_unparked"] = True
                done.append(r["name"])
                with contextlib.suppress(OSError, ValueError):  # its real step is the next scan's
                    if microtick.orchestrator_enabled():
                        microtick.enqueue(r["path"], "recheck")
        elif was:  # what's settled is new when it comes again
            _set(wid, {**was, "held": sorted(now)}, was)
    ids = {r["id"] for r in known}
    for wid, rec in recs.items():
        if wid not in ids:  # the workspace is gone
            _set(wid, None, rec)
    return done


def _owe(wid: str, was: dict[str, Any] | None) -> dict[str, Any]:
    """You answered one that came back while parked: its unpark is owed, whatever becomes of the need. Not one parked again since (was)."""
    rec = {"back": True, "at": time.time_ns()}
    _set(wid, rec, was)
    return rec


def asking(name: str) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """(the last scan's row, its record) of a parked workspace whose agent waits on you now with something you didn't park it with.
    Your answer unparks it: the tick that would have can come after the agent has moved on."""
    last = state_io.read_json(paths.home() / "last.json", {})
    for r in last.get("rows", []) if isinstance(last, dict) else []:
        if r.get("name") == name:
            was = records().get(str(r["id"]))
            return (r, was) if back(_live(), r["id"], "waiting") else None
    return None


def answered(back: tuple[dict[str, Any], dict[str, Any] | None] | None) -> None:
    import microtick  # noqa: PLC0415
    import peers  # noqa: PLC0415
    if back:
        r, was = back
        with contextlib.suppress(Exception):  # the answer is sent: a goal that can't be written now is the next tick's
            rec = _owe(r["id"], was)
            if not peers.peers():
                _unpark(r, rec, {})
            elif microtick.orchestrator_enabled():  # another host may have brought its copy back: the tick asks it, as you're waiting on this call
                microtick.enqueue(r["path"], "recheck")


def question_answered(rec: dict[str, Any]) -> None:
    """You're answering a question (not marked answered yet): a parked workspace it brought back to the floor stays there, and the tick
    writes the goal. Not when nobody was asked before you answered, nor for what you parked it with, or greenlight asking about that.
    Read from files alone: a listing that fails now would send it back to the rail."""
    recs, asked, did = records(), open_questions(), _did(rec)
    for wid in _names(rec):
        if (own := asked.get(wid, {}).get(did)) is None:
            continue
        was = recs.get(wid)
        parked, now = current(None, wid).get(wid, (False, {}))
        # was: it's parked, though the last scan may be from before
        if (was or parked) and _asked(did) not in ((was or {}).get("held") or []) and (not own or new_need(now, was)):
            _owe(wid, was)
