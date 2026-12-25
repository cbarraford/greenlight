"""What the phone's Loft shows: goals, what shipped and what Chief decided, from the same board snapshot the Mac app draws.

The rules are loftGoals, goalPart, loftShipped and loftCalls in app/dashboard.html, on one host's workspaces; the phone joins its hosts.
ponytail: of the Mac's four "off track" rules only a stopped agent is here. The other three replay a workspace's whole log in the page;
move them into Python if the phone and the Mac disagree often enough to notice."""
from __future__ import annotations

import datetime
import hashlib
import re
import threading
import time
from typing import Any

import decisions
import fullsend
import greenlight
from dash_rpc.snapshot import snapshot

KINDS = ("needs", "off", "move", "track", "quiet", "done")  # most urgent first
SAY = {"mr_open": "Being built", "ci_green": "Waiting on checks", "no_conflicts": "Catching up with other changes", "verified": "Being tested",
       "review_bot": "Waiting on the review bot", "reviewed": "Being reviewed", "milestone": "Almost ready for review", "ready": "Almost ready for review",
       "threads": "Working through review comments", "approved": "Waiting for a reviewer", "merge": "About to merge"}
WAITS = ("ci_green", "review_bot", "approved")  # what goes on with nobody on it
TRUNK = re.compile(r"(main|master|develop|trunk)")
SHORTHAND = re.compile(r"\s*(draft:|wip:|(merge|review|land)( mr| pr)?( for)? [!#]\d+:|[a-z]+(, ?[a-z]+)*(\([^)]*\))?!?:(?=\s))\s*", re.I)
TAIL = re.compile(r"\s*\((#\d+|!\d+|parked[^)]*|stay draft[^)]*)\)\s*$", re.I)
NOT_CHIEF = re.compile(r"You chose|Deadline default|.*\(\S+ via \S+?\)", re.S)
FRESH_SECS = 5  # several phones and tabs share one reading of the board
MAX_TEXT = 200


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def title(p: dict[str, Any], campaign: bool = True) -> str:
    """What it's for, without the forge's shorthand: "Draft: feat(x): add y (#7)" is "Add y"."""
    if campaign and (p.get("campaign") or {}).get("title"):
        return str(p["campaign"]["title"])[:MAX_TEXT]
    raw = str((p.get("mr") or {}).get("title") or p.get("goal") or p["name"]).split("\n", 1)[0]
    t, was = raw, None
    while t != was:
        was, t = t, TAIL.sub("", SHORTHAND.sub("", t, count=1) if SHORTHAND.match(t) else t)
    return _cap(t.strip() or raw)[:MAX_TEXT]


def _gone(p: dict[str, Any]) -> bool:
    return p["state"] == "done" or (p.get("mr") or {}).get("state") in ("merged", "closed")


def ws_id(p: dict[str, Any]) -> str:
    """A workspace's name in this server's addresses. Its path stays on the host."""
    return hashlib.sha256(str(p.get("path") or p["name"]).encode()).hexdigest()[:16]


def _key(p: dict[str, Any]) -> str:
    """The same for one PR in two workspaces, and for one workspace on two hosts."""
    mr = p.get("mr") or {}
    return f"{p.get('project') or p.get('repo') or ''} {mr.get('ref') or mr.get('iid') or p['name']}"


def _project(p: dict[str, Any]) -> str:
    return str(p.get("project") or p.get("repo") or "")


def _groups(pucks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Workspaces that are one goal: the same campaign, the same PR, or PRs stacked on each other's branch."""
    def branches(p: dict[str, Any]) -> list[str]:
        mr = p.get("mr") or {}
        return [f"{p.get('project') or p.get('repo')}\n{mr[b]}" for b in ("source_branch", "target_branch") if mr.get(b) and not TRUNK.fullmatch(mr[b])]
    heads = {b for p in pucks for b in branches(p)[:1] if (p.get("mr") or {}).get("source_branch")}
    out: list[tuple[set[str], list[dict[str, Any]]]] = []
    for p in pucks:
        keys = {_key(p), *(b for b in branches(p) if b in heads)} | ({"c:" + str(p["campaign"]["id"])} if (p.get("campaign") or {}).get("id") else set())
        met = [g for g in out if g[0] & keys]
        out = [g for g in out if not g[0] & keys]
        out.append((keys.union(*(g[0] for g in met)), [*(q for g in met for q in g[1]), p]))
    return [ps for _, ps in out]


def about(p: dict[str, Any], questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The open questions about this workspace. A question can be about several."""
    def on(q: dict[str, Any]) -> bool:
        return any(s.get("workspace") == p["name"] and (not s.get("repo") or not p.get("project") or s["repo"] == p["project"])
                   for s in q.get("workspaces") or [q])
    return [q for q in questions if on(q)]


def _part(p: dict[str, Any], asked: bool) -> tuple[str, str]:
    """(kind, what to say) of one workspace. A goal takes its most urgent part's."""
    busy, step, driven = (p.get("agent") or {}).get("state") == "working", p.get("step") or "", bool(p.get("full_send"))
    if asked or not _gone(p) and p["state"] == "needs":
        return "needs", "Waiting on your answer"
    if _gone(p):
        return "done", "Done"
    if p["state"] == "crashed":
        return "off", "Its agent stopped unexpectedly"
    if p["state"] == "raised":
        return "move", _cap(str(p.get("action") or p.get("why") or "Ready for you"))[:160]
    going = SAY.get(step) or ("An agent is on it" if busy else "Chief has the next step")
    return ("track" if driven or busy else "quiet"), going if driven or busy or step in WAITS else "Nobody is on it"


def _moved(p: dict[str, Any]) -> float:
    return max((float(e.get("ts") or 0) for e in p.get("activity") or []), default=0) or _when((p.get("mr") or {}).get("updated_at"))


def _when(iso: Any) -> float:
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0


def _merged(p: dict[str, Any]) -> float:
    return max((float(e.get("ts") or 0) for e in p.get("activity") or [] if e.get("kind") == "merge" and e.get("ok") is not False),
               default=0) or _when((p.get("mr") or {}).get("merged_at"))


def _progress(ps: list[dict[str, Any]]) -> dict[str, Any]:
    """How far along: of its parts, or for a single workspace of its own steps."""
    members = int(((next((p for p in ps if p.get("campaign")), None) or {}).get("campaign") or {}).get("members") or 0)
    if (parts := max(len(ps), members)) > 1:
        return {"done": sum(map(_gone, ps)), "of": parts, "unit": "parts"}
    steps = len(ps[0].get("steps") or [])
    return {"done": steps if ps[0]["state"] == "done" else min(int(ps[0].get("step_index") or 0), max(steps - 1, 0)), "of": steps, "unit": "steps"}


def _goal(ps: list[dict[str, Any]], questions: list[dict[str, Any]]) -> dict[str, Any]:
    asks = {id(p): about(p, questions) for p in ps}
    kind, say = min((_part(p, bool(asks[id(p)])) for p in ps), key=lambda x: KINDS.index(x[0]))
    lead = next((p for p in ps if TRUNK.fullmatch((p.get("mr") or {}).get("target_branch") or "")), ps[0])
    live = sorted((p for p in ps if not _gone(p)), key=lambda p: KINDS.index(_part(p, bool(asks[id(p)]))[0]))
    return {"id": _key(lead), "title": title(next((p for p in ps if p.get("campaign")), lead)), "kind": kind, "say": say, "progress": _progress(ps),
            "driven": sum(bool(p.get("full_send")) for p in live), "live": len(live), "moved": int(max(map(_moved, ps))), "workspaces": [ws_id(p) for p in live],
            "projects": list(dict.fromkeys(filter(None, map(_project, ps)))),  # a campaign can span several
            "asks": list(dict.fromkeys(q["id"] for p in ps for q in asks[id(p)]))}


def loft(snap: dict[str, Any], questions: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """questions: the open decision records."""
    now = time.time() if now is None else now
    pucks = [p for p in snap["pucks"] if p.get("full_send") or not p.get("hidden")]
    mine = [p for p in pucks if (p.get("goal") or p.get("campaign") or p.get("full_send")) and p.get("step") not in ("review", "automation")
            and (p.get("mr") or {}).get("role") != "review" and (p.get("mr") or {}).get("state") != "closed"]
    goals = [_goal(ps, questions) for ps in _groups(mine)]
    shipped: dict[str, dict[str, Any]] = {_key(p): {"id": _key(p), "title": title(p, campaign=False), "at": int(at), "project": _project(p)}
               for p in mine if _gone(p) and (at := _merged(p)) >= now - 7 * 86400}
    decided = [{"what": _cap(re.sub(r"^Chief\s+", "", str(e.get("summary") or "")))[:MAX_TEXT], "why": str(e.get("detail") or "")[:600],
                "goal": title(p), "workspace": p["name"], "at": int(e["ts"]), "project": _project(p)}
               for p in mine for e in p.get("activity") or []
               if e.get("kind") == "decided" and e.get("ok") is not False and (e.get("ts") or 0) >= now - 86400 and not NOT_CHIEF.match(str(e.get("summary") or ""))]
    return {"goals": sorted((g for g in goals if g["live"]), key=lambda g: (KINDS.index(g["kind"]), -g["moved"])),
            "shipped": sorted(shipped.values(), key=lambda s: -s["at"])[:8], "decided": sorted(decided, key=lambda d: -d["at"])[:20],
            "confidence": fullsend.confidence_info()["zone"], "scanned": snap.get("scanned") or None}


_lock = threading.Lock()  # held while a snapshot is built
_last: tuple[float, dict[str, Any]] = (0, {})


def board() -> dict[str, Any]:
    """The board's snapshot, FRESH_SECS old, or older while the next one is built: it reads the worktrees and their terminals, which can
    take many seconds, and only one request does that. The very first ones wait for it."""
    global _last  # noqa: PLW0603
    if not _lock.acquire(blocking=not _last[1]):
        return _last[1]
    try:
        if not _last[1] or time.monotonic() - _last[0] > FRESH_SECS:
            if not (greenlight.STATE / "last.json").exists():  # a host that has never scanned: nothing on its board, which is no error
                return {"pucks": []}
            snap = snapshot()
            _last = (time.monotonic(), snap)
        return _last[1]
    finally:
        _lock.release()


def questions() -> list[dict[str, Any]]:
    """The open decision records."""
    return [r for r in decisions.load() if r.get("via") == "ping" and decisions.is_open(r)]


def current() -> dict[str, Any]:
    return loft(board(), questions())
