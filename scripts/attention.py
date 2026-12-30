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
bumped when its record is reopened, or asked again under another kind or with a deadline, so it is weighed afresh).
The outbox gets {"interrupt": record id, "why", "stuck": how many}; the phone's push (phone_push.py) reads the record."""
from __future__ import annotations

import fcntl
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
    iid, base_proj = (base.get("mr") or {}).get("iid"), base.get("project")
    if iid is None or not base_proj or (child.get("forge") or "") != (base.get("forge") or ""):
        return ""
    blocked = (child.get("mr") or {}).get("blocked_by")
    if isinstance(blocked, list):
        base_lower = str(base_proj).lower()
        for entry in blocked:
            if (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str)
                    and entry[0].lower() == base_lower and entry[1] == iid):
                return "hard"
            if isinstance(entry, int) and child.get("project") == base_proj and entry == iid:
                return "hard"
    if child.get("project") != base_proj:
        return ""
    after = {int(next(g for g in m.groups() if g)) for m in greenlight.AFTER_RE.finditer(child.get("goal") or "")}
    return "soft" if iid in after else ""


def _stuck_now(row: Row, dep: str) -> bool:
    """Whether a dependent workspace is actually stuck right now (not still running CI, agent, greenlight or review)."""
    own = _owner(row)
    if own in WAITING:
        return True
    return dep == "soft" and own in ("agent", "greenlight") and not greenlight._after_allows(row, row.get("next") or {})


def stuck_behind(ids: set[str], rows: list[Row]) -> list[str]:
    """The workspaces currently waiting behind any of `ids`, directly or through one another. One still moving isn't stuck yet.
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
            if rid not in out and _stuck_now(r, dep):
                out.add(rid)
    return sorted(out)


def _outage_forge(rec: Row) -> str:
    """The forge a forge-outage ping ('@gitlab-down', '@github-down') names, else ''."""
    key = str(rec.get("key") or "")
    return key[1:-5] if key.startswith("@") and key.endswith("-down") and len(key) > 6 else ""


def _login_expired(row: Row, outage_classes: dict[str, str] | None = None) -> bool:
    forge = row.get("forge")
    if outage_classes and isinstance(forge, str) and forge in outage_classes:
        return outage_classes[forge] == "auth"
    return bool(row.get("_stale_down")) and row.get("_stale_class") == "auth"


def _peer_owners() -> dict[str, list[str]]:
    """{peer: the owners of its open full-send workspaces}, as last listed. A stalled agent's is yours there too."""
    import peers  # noqa: PLC0415 - as peers does with greenlight: only a check needs it
    return {p: ["me" if r.get("stalled") else str(r.get("owner") or "") for r in got.get("rows") or () if isinstance(r, dict) and r.get("full_send") and r.get("owner") not in OVER]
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


def _stops_all(
    rec: Row, mine: list[Row], elsewhere: dict[str, list[str]], now: float, outage_classes: dict[str, str] | None = None,
) -> bool:
    """Whether this question is why full-send work stands still. mine: this host's open full-send workspaces."""
    kind, key = rec.get("kind"), str(rec.get("key") or "")
    all_stopped = all(_owner(r) in WAITING or _login_expired(r, outage_classes) for r in mine)
    if key.startswith("@timer:"):
        peer = key.partition(":")[2]
        return (bool(elsewhere.get(peer))
                and all_stopped
                and not any(o not in WAITING for p, owners in elsewhere.items() if p != peer for o in owners))
    if any(o not in WAITING for owners in elsewhere.values() for o in owners):
        return False
    if kind == "automation-failed":
        return bool(mine) and _orchestrator_down(key, now)
    if kind == "auth-outage":  # no judgment calls: every review, verdict and push gate waits for you
        return bool(mine)
    if kind == "forge-outage":
        cls = rec.get("outage_class")
        if cls is not None and cls != "auth":
            return False
        forge = _outage_forge(rec)
        affected = [r for r in mine if not forge or r.get("forge") == forge]
        return bool(affected) and all_stopped and any(_login_expired(r, outage_classes) for r in affected)
    return all(_owner(r) in WAITING for r in mine) and any(_owner(r) == "me" and r["id"] in _ids(rec) for r in mine)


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
        if prev.get("closed") != "superseded" or prev.get("deadline") or not _same_question(prev, rec):  # the app dropped it for a deadline
            return None
        if "attention" in prev:
            att = prev["attention"]
            return ({"origin": prev["id"]} | att) if isinstance(att, dict) else None
    return None


def _eligible(rec: Row) -> bool:
    return decisions.is_open(rec) and rec.get("via") == "ping" and not rec.get("deadline") and rec.get("kind") in KNOWN_PING_KINDS


def stalled(recs: list[Row]) -> set[str]:
    """The workspaces with an open question about a stalled agent. The watchdog makes them yours in its tick's own rows only:
    the saved scan still says the agent works, or that one is wanted."""
    return {i for r in recs if r.get("kind") == "agent-stalled" and _eligible(r) for i in _ids(r)}


def _due(recs: list[Row], rows: list[Row], members: Any, elsewhere: dict[str, list[str]], now: float) -> list[Row]:
    """Mark the questions that interrupt now, and return them."""
    held = stalled(recs)
    mine = [{**r, "next": {**(r.get("next") or {}), "owner": "me"}} if r["id"] in held else r
            for r in rows if r.get("id") and _open(r) and fullsend.entry(r, snapshot=members)]
    outage_classes = {
        f: str(r["outage_class"]) for r in recs
        if _eligible(r) and r.get("kind") == "forge-outage" and isinstance(r.get("outage_class"), str)
        and (f := _outage_forge(r))
    }
    out: list[Row] = []
    stopped: Row | None = None
    told = False  # you already know of a question that holds everything
    for idx, rec in enumerate(recs):
        if not _eligible(rec):
            continue
        stuck, prev_sent = stuck_behind(_ids(rec), rows), sent(rec, recs, idx)
        if prev_sent:
            rec["attention"] = prev_sent
            if not prev_sent.get("reminded") and set(stuck) - set(prev_sent.get("stuck") or ()):
                rec["attention"] = {"origin": _origin_id(rec)} | prev_sent | {"reminded": int(now), "stuck": stuck}
                out.append(rec)
            told = told or _stops_all(rec, mine, elsewhere, now, outage_classes)
        elif stuck:
            rec["attention"] = {"why": "blocking", "ts": int(now), "stuck": stuck, "origin": _origin_id(rec)}
            out.append(rec)
            told = told or _stops_all(rec, mine, elsewhere, now, outage_classes)
        elif stopped is None and not told and _stops_all(rec, mine, elsewhere, now, outage_classes):
            stopped = rec
    if stopped is not None and not told:  # one says it: answer it and work moves again, or the next one is asked at the next tick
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
    # ping.lock: a question's record and its outbox line are written under it, so the app hears the question before its interrupt
    with (greenlight.STATE / "ping.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with decisions.book() as recs:
            for rec in _due(recs, rows, members, elsewhere, now):
                sent = rec["attention"]
                why = "reminder" if sent.get("reminded") else sent["why"]
                greenlight.outbox({"interrupt": rec["id"], "why": why, "stuck": len(sent["stuck"])})
                whys.append(why)
                diag.event("attention", why=why, ping_kind=rec["kind"], n=len(sent["stuck"]))
    return whys
