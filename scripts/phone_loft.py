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

import fullsend
import phone_answers
import usage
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
SIBLING = re.compile(r"^Waiting on sibling · stacked on (.+?)(?: \(([#!]\d+)\))?, which an agent ")
FRESH_SECS = 5  # several phones and tabs share one reading of the board
MAX_TEXT = 200


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _short(t: str, n: int) -> str:
    s = " ".join(str(t or "").split())
    return s[: n - 1] + "…" if len(s) > n else s


def _wait_say(p: dict[str, Any]) -> str:
    """What a driven change waits on (another PR or sibling), matching waitSay in app/dashboard.html."""
    if m := SIBLING.search(str(p.get("full_send_status") or "")):
        return f"Waiting on {m[2] or _short(m[1], 120)}, which an agent is still changing"
    if p.get("owner") == "dependency" or p.get("auto_parked"):
        raw = str(p.get("action") or "")
        raw = re.sub(r"^targets \S+: ", "", raw)
        raw = re.sub(r" to merge first(?: \(the goal says after [!#]\d+\))?$", " to merge", raw)
        raw = re.sub(r"^parked until ([!#]\d+) merges$", r"waiting on \1 to merge", raw)
        s = _short(raw, 160)
        return _cap(s) if s else ""
    return ""


def title(p: dict[str, Any]) -> str:
    """What it's for, without the forge's shorthand: "Draft: feat(x): add y (#7)" is "Add y"."""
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


def _groups(pucks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Workspaces that are one goal: the same PR, or PRs stacked on each other's branch."""
    def branches(p: dict[str, Any]) -> list[str]:
        mr = p.get("mr") or {}
        return [f"{p.get('project') or p.get('repo')}\n{mr[b]}" for b in ("source_branch", "target_branch") if mr.get(b) and not TRUNK.fullmatch(mr[b])]
    heads = {b for p in pucks for b in branches(p)[:1] if (s := (p.get("mr") or {}).get("source_branch")) and not TRUNK.fullmatch(s)}
    out: list[tuple[set[str], list[dict[str, Any]]]] = []
    for p in pucks:
        keys = {_key(p), *(b for b in branches(p) if b in heads)}
        met = [g for g in out if g[0] & keys]
        out = [g for g in out if not g[0] & keys]
        out.append((keys.union(*(g[0] for g in met)), [*(q for g in met for q in g[1]), p]))
    return [ps for _, ps in out]


def about(p: dict[str, Any], questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The open questions about this workspace. A question can be about several."""
    def ours(q: dict[str, Any]) -> bool:
        return any(s.get("workspace") == p["name"] and (not s.get("repo") or not p.get("project") or s["repo"] == p["project"])
                   for s in q.get("workspaces") or [q])
    return [q for q in questions if ours(q)]


def _part_info(p: dict[str, Any], asked: bool) -> dict[str, Any]:
    """One workspace's status: {kind, say, parked, wait}. Matches goalPart in app/dashboard.html."""
    busy, step, driven = (p.get("agent") or {}).get("state") == "working", p.get("step") or "", bool(p.get("full_send"))
    if asked:
        return {"kind": "needs", "say": "Waiting on your answer", "parked": False, "wait": False}
    if _gone(p):
        return {"kind": "done", "say": "Done", "parked": False, "wait": False}
    if driven and p.get("hidden") and not p.get("auto_parked") and step != "plan" and p["state"] != "crashed":
        return {"kind": "needs", "say": "Parked. Nothing happens until you unpark it", "parked": True, "wait": False}
    if p["state"] == "needs":
        return {"kind": "needs", "say": "Waiting on your answer", "parked": False, "wait": False}
    if p.get("deciding"):
        return {"kind": "track", "say": "Chief is deciding", "parked": False, "wait": False}
    if p["state"] == "crashed":
        return {"kind": "off", "say": "Its agent stopped unexpectedly", "parked": False, "wait": False}
    if p["state"] == "raised":
        raw = str(p.get("action") or p.get("why") or "")
        say = "An agent already tried this once. Try again?" if "same situation" in raw else _cap(_short(raw or "Ready for you", 160))
        return {"kind": "move", "say": say, "parked": False, "wait": False}
    if driven and not busy and (wait := _wait_say(p)):
        return {"kind": "track", "say": wait, "parked": False, "wait": True}
    going = SAY.get(step) or ("An agent is on it" if busy else "Chief has the next step")
    return {"kind": "track" if driven or busy else "quiet", "say": going if driven or busy or step in WAITS else "Nobody is on it",
            "parked": False, "wait": False}


def _part(p: dict[str, Any], asked: bool) -> tuple[str, str]:
    """(kind, what to say) of one workspace. A goal takes its most urgent part's."""
    info = _part_info(p, asked)
    return info["kind"], info["say"]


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
    """How far along: of its parts, or for a single one of its own steps."""
    if len(ps) > 1:
        return {"done": sum(map(_gone, ps)), "of": len(ps), "unit": "parts"}
    steps = len(ps[0].get("steps") or [])
    return {"done": steps if ps[0]["state"] == "done" else min(int(ps[0].get("step_index") or 0), max(steps - 1, 0)), "of": steps, "unit": "steps"}


def _stand_info(copies: list[dict[str, Any]], asked: set[int]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """One PR open in several workspaces is one part: (the copy that stands for it, the one to open, its _part_info).
    Chief's live copy stands for it, then auto-parked, then any Chief copy; another copy's hand-park never speaks for a live one."""
    p = (next((c for c in copies if c.get("full_send") and not c.get("hidden")), None)
         or next((c for c in copies if c.get("full_send") and c.get("auto_parked")), None)
         or next((c for c in copies if c.get("full_send")), None)
         or next((c for c in copies if not _gone(c)), copies[0]))
    says = [(c, _part_info(c, id(c) in asked)) for c in copies]
    opens, info = min((x for x in says if x[0] is p or not x[1]["parked"] and (not p.get("full_send") or x[1]["kind"] == "needs")),
                      key=lambda x: (KINDS.index(x[1]["kind"]), x[0] is not p))
    return p, opens, info


def _stand(copies: list[dict[str, Any]], asked: set[int]) -> tuple[dict[str, Any], dict[str, Any], tuple[str, str]]:
    """One PR open in several workspaces is one part: (the copy that stands for it, the one to open, its (kind, say))."""
    p, opens, info = _stand_info(copies, asked)
    return p, opens, (info["kind"], info["say"])


def _decided(p: dict[str, Any], since: float) -> list[dict[str, Any]]:
    """What Chief settled here. One it answered and then carried out is logged twice: the second says why, the first only how to undo it."""
    out: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    for e in p.get("activity") or []:
        said, why = str(e.get("summary") or ""), str(e.get("detail") or "")
        if e.get("kind") != "decided" or e.get("ok") is False or (e.get("ts") or 0) < since or NOT_CHIEF.match(said):
            continue
        out.append({"what": _cap(re.sub(r"^Chief\s+", "", said))[:MAX_TEXT], "why": "" if why.startswith("undo: ") else why[:600], "goal": title(p), "workspace": p["name"], "at": int(e["ts"])})
        if out[-1]["what"].startswith("Chose: ") and not e.get("model"):  # with a model, it judged something new
            carried.append(out[-1])
    for chose in sorted(carried, key=lambda d: d["at"]):
        said = ("Answered for you: " + chose["what"].removeprefix("Chose: "))[:MAX_TEXT]
        if before := [d for d in out if d["what"] == said and d["at"] <= chose["at"]]:
            out.remove(max(before, key=lambda d: d["at"]))  # its own answer, and no earlier one that was never carried out
    return out


def _goal(every: list[dict[str, Any]], questions: list[dict[str, Any]]) -> dict[str, Any]:
    asks = {id(p): about(p, questions) for p in every}
    copies: dict[str, list[dict[str, Any]]] = {}
    for p in every:
        copies.setdefault(_key(p), []).append(p)
    stand = [_stand(cs, {i for i, qs in asks.items() if qs}) for cs in copies.values()]
    ps, parts = [p for p, _, _ in stand], sorted(stand, key=lambda x: KINDS.index(x[2][0]))
    kind, say = parts[0][2]
    onto = {id(p): (p.get("mr") or {}).get("target_branch") or "" for p in ps}
    heads = {(p.get("mr") or {}).get("source_branch") for p in ps}
    roots = [p for p in ps if TRUNK.fullmatch(onto[id(p)])] or [p for p in ps if onto[id(p)] not in heads]  # with the lower end of the stack on another host
    lead = min(roots or ps, key=_key)  # not the first: the board's order follows what's urgent
    live = [p for p in ps if not _gone(p)]
    return {"id": _key(lead), "title": title(lead), "kind": kind, "say": say, "progress": _progress(ps),
            "driven": sum(bool(p.get("full_send")) for p in live), "live": len(live), "moved": int(max(map(_moved, every))),
            "asks": list(dict.fromkeys(q["id"] for p in every for q in asks[id(p)])),
            "parts": [{"id": _key(p), "title": title(p), "kind": k, "say": s, "workspace": ws_id(c), "driven": bool(p.get("full_send"))}
                      for p, c, (k, s) in parts]}


def _mine(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Every workspace of yours on the board: no hidden non-Chief rows, no reviews, automations or closed MRs."""
    pucks = [p for p in snap.get("pucks") or [] if p.get("full_send") or not p.get("hidden")]
    return [p for p in pucks if (p.get("goal") or p.get("full_send")) and p.get("step") not in ("review", "automation")
            and (p.get("mr") or {}).get("role") != "review" and (p.get("mr") or {}).get("state") != "closed"]


def loft(snap: dict[str, Any], questions: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """questions: the open decision records."""
    now = time.time() if now is None else now
    mine = _mine(snap)
    goals = [_goal(ps, questions) for ps in _groups(mine)]
    shipped: dict[str, dict[str, Any]] = {_key(p): {"id": _key(p), "title": title(p), "at": int(at)}
               for p in mine if _gone(p) and (at := _merged(p)) >= now - 7 * 86400}
    decided = [d for p in mine for d in _decided(p, now - 86400)]
    return {"goals": sorted((g for g in goals if g["live"]), key=lambda g: (KINDS.index(g["kind"]), -g["moved"])),
            "shipped": sorted(shipped.values(), key=lambda s: -s["at"])[:8], "decided": sorted(decided, key=lambda d: -d["at"]), "confidence": fullsend.confidence_info()["zone"]}


_lock = threading.Lock()
_last: tuple[float, dict[str, Any]] = (0, {})


def board() -> dict[str, Any]:
    """The board's snapshot, at most FRESH_SECS old. It reads the worktrees and their terminals, so requests take turns."""
    global _last  # noqa: PLW0603
    with _lock:
        if not _last[1] or time.monotonic() - _last[0] > FRESH_SECS:
            with usage.nonblocking():  # an agent's usage is fetched beside it, never waited for
                _last = (time.monotonic(), snapshot())
        return _last[1]


def current() -> dict[str, Any]:
    return loft(board(), phone_answers.open_records())
