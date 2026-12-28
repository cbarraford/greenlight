#!/usr/bin/env python3
"""The one rule for when Greenlight interrupts you: silence means nothing needs you.

An open question interrupts when only you can answer it and either

  blocking   another workspace is stuck behind its workspace, or
  stopped    all full-send work has stopped, and this question is why

and once more (`reminder`) if another workspace gets stuck behind it before you answer. Everything else, one stalled agent or a kind
nobody knows included, is a mark in the menu bar and on the board. check() runs after every tick over all open questions, so a cheap one
still reaches you once work piles up behind it, and one held by away hours goes out after they end.

What was sent is kept on the question's own record in decisions.jsonl:
`attention` {"why", "ts", "stuck": [workspace ids], "origin": first record id, "reminded"} (cleared to `None` with `attention_gen`
bumped on in-place reopens so reopened questions re-evaluate fresh).
The outbox gets {"interrupt": record id, "why", "stuck": how many}; the phone's push (phone_push.py) reads the record."""
from __future__ import annotations

import json
import time
from typing import Any

import away
import conflict_radar
import decisions
import diag
import fullsend
import greenlight
from _gl.telemetry_gen import KNOWN_PING_KINDS

Row = dict[str, Any]
OVER = {"done", "parked"}
WAITING = {"me", "dependency"}  # nothing moves these but you, or a workspace that waits itself
STOPPED_SECS = 90 * 60  # no tick got as far as its actions for this long: the automation's failures stopped the work, not one step


def _owner(row: Row) -> str:
    return str((row.get("next") or {}).get("owner") or "")


def _open(row: Row) -> bool:
    return _owner(row) not in OVER and (row.get("mr") or {}).get("state") not in ("merged", "closed")


def _dep(child: Row, base: Row) -> str:
    """How child waits on base: 'hard' (stacked PR or GitLab blocker), 'soft' (goal says '(after #N)'), or ''."""
    if conflict_radar._stacked_on(child, base):
        return "hard"
    iid = (base.get("mr") or {}).get("iid")
    if iid is None or not child.get("project") or child.get("project") != base.get("project"):
        return ""
    if iid in ((child.get("mr") or {}).get("_blocked_by") or ()):
        return "hard"
    after = {int(next(g for g in m.groups() if g)) for m in greenlight.AFTER_RE.finditer(child.get("goal") or "")}
    return "soft" if iid in after else ""


def stuck_behind(ids: set[str], rows: list[Row]) -> list[str]:
    """The workspaces that wait on any of `ids`, directly or through one another. One whose agent is still at work isn't stuck yet.
    ponytail: this host's workspaces only; peers' listings don't carry target branches or goals."""
    live = [r for r in rows if r.get("id") and _open(r)]
    seen, todo, out = set(ids), [r for r in live if r["id"] in ids], set()
    while todo:
        base = todo.pop()
        for r in live:
            rid = r["id"]
            if rid in ids or not (dep := _dep(r, base)):
                continue
            if rid not in seen:
                seen.add(rid)
                todo.append(r)
            if rid not in out and _owner(r) != "working" and (
                dep == "hard" or _owner(r) not in ("agent", "greenlight") or not greenlight._after_allows(r, r.get("next") or {})
            ):
                out.add(rid)
    return sorted(out)


def _login_expired(row: Row) -> bool:
    return bool(row.get("_stale_down")) and row.get("_stale_class") == "auth"


def _peer_owners() -> dict[str, list[str]]:
    """{peer: the owners of its open full-send workspaces}, as last listed."""
    import peers  # noqa: PLC0415 - as peers does with greenlight: only a check needs it
    return {p: [str(r.get("owner") or "") for r in got.get("rows") or () if isinstance(r, dict) and r.get("full_send") and r.get("owner") not in OVER]
            for p, got in peers.read_cache()["peers"].items() if isinstance(got, dict)}


def _worked_file() -> Any:
    return greenlight.STATE / "auto" / "last_work"


def _orchestrator_down(key: str, now: float) -> bool:
    """Whether this failing automation is the one that moves the work, and none of its ticks has got to act for STOPPED_SECS."""
    try:
        auto = json.loads((greenlight.STATE / "automations.json").read_text()).get(key.partition(":")[2])
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(auto, dict) or auto.get("kind") != "orchestrator":
        return False
    return now - _worked_file().stat().st_mtime >= STOPPED_SECS


def _ids(rec: Row) -> set[str]:
    named = [rec.get("worktree_id"), *(s.get("worktree_id") for s in rec.get("workspaces") or () if isinstance(s, dict))]
    return {i for i in named if i}


def _stops_all(rec: Row, mine: list[Row], elsewhere: dict[str, list[str]], now: float) -> bool:
    """Whether this question is why full-send work stands still. mine: this host's open full-send workspaces."""
    kind, key = rec.get("kind"), str(rec.get("key") or "")
    if key.startswith("@timer:"):
        peer = key.partition(":")[2]
        return (bool(elsewhere.get(peer))
                and all(_owner(r) in WAITING or _login_expired(r) for r in mine)
                and not any(o not in WAITING for p, owners in elsewhere.items() if p != peer for o in owners))
    if any(o not in WAITING for owners in elsewhere.values() for o in owners):
        return False
    if kind == "automation-failed":
        return bool(mine) and _orchestrator_down(key, now)
    if kind == "auth-outage":  # no judgment calls: every review, verdict and push gate waits for you
        return bool(mine)
    if kind == "forge-outage":
        return bool(mine) and all(_login_expired(r) for r in mine)
    return (any(_owner(r) == "me" and r["id"] in _ids(rec) for r in mine)
            and all(_owner(r) in WAITING or _login_expired(r) for r in mine))


def _same_question(a: Row, b: Row) -> bool:
    return all(a.get(f) == b.get(f) for f in ("kind", "step", "mr", "sha"))


def _origin_id(rec: Row) -> str:
    gen = rec.get("attention_gen")
    return f"{rec['id']}#{gen}" if isinstance(gen, int) and not isinstance(gen, bool) and gen > 0 else str(rec["id"])


def sent(rec: Row, recs: list[Row], idx: int) -> Row | None:
    """What was sent about this question: on its record, or on the superseded chain it replaced when it was only asked again."""
    if rec.get("via") != "ping" or rec.get("deadline") or rec.get("kind") not in KNOWN_PING_KINDS:
        return None
    if "attention" in rec:
        att = rec["attention"]
        return att if isinstance(att, dict) else None
    if not rec.get("key"):
        return None
    for i in range(idx - 1, -1, -1):
        prev = recs[i]
        if prev.get("key") != rec["key"]:
            continue
        if prev.get("closed") != "superseded" or not _same_question(prev, rec):
            return None
        if "attention" in prev:
            att = prev["attention"]
            return ({"origin": prev["id"]} | att) if isinstance(att, dict) else None
    return None


def _due(recs: list[Row], rows: list[Row], members: Any, elsewhere: dict[str, list[str]], now: float) -> list[Row]:
    """Mark the questions that interrupt now, and return them."""
    mine = [r for r in rows if r.get("id") and _open(r) and fullsend.entry(r, snapshot=members)]
    out: list[Row] = []
    stopped: Row | None = None
    told = False  # you already know of a question that holds everything
    for idx, rec in enumerate(recs):
        if not decisions.is_open(rec) or rec.get("via") != "ping" or rec.get("deadline") or rec.get("kind") not in KNOWN_PING_KINDS:
            continue
        stuck, prev_sent = stuck_behind(_ids(rec), rows), sent(rec, recs, idx)
        if prev_sent:
            rec["attention"] = prev_sent
            if not prev_sent.get("reminded") and set(stuck) - set(prev_sent.get("stuck") or ()):
                rec["attention"] = {"origin": _origin_id(rec)} | prev_sent | {"reminded": int(now), "stuck": stuck}
                out.append(rec)
            told = told or _stops_all(rec, mine, elsewhere, now)
        elif stuck:
            rec["attention"] = {"why": "blocking", "ts": int(now), "stuck": stuck, "origin": _origin_id(rec)}
            out.append(rec)
        elif stopped is None and not told and not out and _stops_all(rec, mine, elsewhere, now):
            stopped = rec
    if stopped is not None and not told and not out:  # one says it: answer it and work moves again, or the next one is asked at the next tick
        stopped["attention"] = {"why": "stopped", "ts": int(now), "stuck": [], "origin": _origin_id(stopped)}
        out.append(stopped)
    return out


def check(now: float | None = None, worked: bool = False) -> list[str]:
    """Interrupt for what needs it now. worked: a whole tick got as far as its actions. -> the reasons sent."""
    now = time.time() if now is None else now
    if worked or not _worked_file().exists():  # the first check starts the clock
        _worked_file().parent.mkdir(parents=True, exist_ok=True)
        _worked_file().touch()
    if away.holds("", now) or not any(decisions.is_open(r) for r in decisions.load()):  # "": no kind is exempt
        return []
    rows, members, elsewhere = decisions.rows(), fullsend.members(), _peer_owners()
    whys: list[str] = []
    with decisions.book() as recs:
        due = _due(recs, rows, members, elsewhere, now)
        for rec in due:
            sent = rec["attention"]
            why = "reminder" if sent.get("reminded") else sent["why"]
            greenlight.outbox({"interrupt": rec["id"], "why": why, "stuck": len(sent["stuck"])})
            whys.append(why)
            diag.event("attention", why=why, ping_kind=rec["kind"], n=len(sent["stuck"]))
    return whys
