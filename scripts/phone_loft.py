"""What the phone's Loft shows: goals, what shipped and what Chief decided, from the same board snapshot the Mac app draws.

The rules are runwayGoals, goalPart, runwayMerged and runwayCalls in app/dashboard.html, on one host's workspaces; the phone joins its hosts.
ponytail: of the Mac's four "off track" rules only a stopped agent is here. The other three replay a workspace's whole log in the page;
move them into Python if the phone and the Mac disagree often enough to notice."""
from __future__ import annotations

import datetime
import hashlib
import math
import re
import threading
import time
from typing import Any, NamedTuple

import fullsend
import phone_answers
import projects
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


class Part(NamedTuple):
    """One workspace's status (goalPart in app/dashboard.html)."""

    kind: str
    say: str
    parked: bool = False
    wait: bool = False


class Standing(NamedTuple):
    """One PR (possibly open in several workspaces) standing in a goal group."""

    copies: list[dict[str, Any]]
    puck: dict[str, Any]
    opens: dict[str, Any]
    part: Part


class GoalGroup(NamedTuple):
    """One goal's workspaces, open questions by puck id, and deduplicated standing parts."""

    every: list[dict[str, Any]]
    asks: dict[int, list[dict[str, Any]]]
    stand: list[Standing]


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _short(t: str, n: int) -> str:
    s = " ".join(str(t or "").split())
    return s[: n - 1] + "…" if len(s) > n else s


def num(v: Any) -> float:
    """Finite float coercion (matching JS num() in app/dashboard.html), rejecting booleans."""
    if isinstance(v, bool) or v is None:
        return 0.0
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def opt_int(v: Any) -> int | None:
    """Integer coercion accepting signed ASCII digit strings, rejecting booleans and oversized strings."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and (s := v.strip()).isascii() and (s.isdigit() or s.startswith("-") and s[1:].isdigit()):
        try:
            return int(s)
        except ValueError:
            return None
    return None


def mr_iid(mr: dict[str, Any]) -> int | None:
    """Positive integer PR/MR number, accepting ASCII digit strings and rejecting booleans."""
    n = opt_int(mr.get("iid"))
    return n if n is not None and n > 0 else None


def mr_ref(mr: dict[str, Any]) -> str:
    """Forge PR/MR ref ("#7" or "!7"), or "" when absent."""
    if ref := mr.get("ref"):
        return str(ref)
    iid = mr_iid(mr)
    return f"!{iid}" if iid is not None else ""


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
    mr = raw if isinstance(raw := p.get("mr"), dict) else {}
    raw_t = str(mr.get("title") or p.get("goal") or p.get("name") or mr_ref(mr)).split("\n", 1)[0]
    t, was = raw_t, None
    while t != was:
        was, t = t, TAIL.sub("", SHORTHAND.sub("", t, count=1) if SHORTHAND.match(t) else t)
    return _cap(t.strip() or raw_t)[:MAX_TEXT]


def gone(p: dict[str, Any]) -> bool:
    return p.get("state") == "done" or (p.get("mr") or {}).get("state") in ("merged", "closed")


def ws_id(p: dict[str, Any]) -> str:
    """A workspace's name in this server's addresses. Its path stays on the host."""
    return hashlib.sha256(str(p.get("path") or p["name"]).encode()).hexdigest()[:16]


def project_of(p: dict[str, Any]) -> str:
    """The project name this workspace or merged row belongs to, matching phone_center._row."""
    return str(p.get("project") or p.get("repo") or "").strip() or projects.project_for_path(p.get("path"))


def part_key(p: dict[str, Any]) -> str:
    """The same for one PR in two workspaces, and for one workspace on two hosts."""
    mr = raw if isinstance(raw := p.get("mr"), dict) else {}
    return f"{p.get('project') or p.get('repo') or ''} {mr_ref(mr) or p.get('name') or ''}"


def _groups(pucks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Workspaces that are one goal: the same PR, or PRs stacked on each other's branch."""
    def branches(p: dict[str, Any]) -> list[str]:
        mr = p.get("mr") or {}
        return [f"{p.get('project') or p.get('repo')}\n{mr[b]}" for b in ("source_branch", "target_branch") if mr.get(b) and not TRUNK.fullmatch(mr[b])]
    heads = {b for p in pucks for b in branches(p)[:1] if (s := (p.get("mr") or {}).get("source_branch")) and not TRUNK.fullmatch(s)}
    out: list[tuple[set[str], list[dict[str, Any]]]] = []
    for p in pucks:
        keys = {part_key(p), *(b for b in branches(p) if b in heads)}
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


def _part_info(p: dict[str, Any], asked: bool) -> Part:
    """One workspace's status: Part(kind, say, parked, wait). Matches goalPart in app/dashboard.html."""
    busy, step, driven = (p.get("agent") or {}).get("state") == "working", p.get("step") or "", bool(p.get("full_send"))
    if asked:
        return Part("needs", "Waiting on your answer")
    if gone(p):
        return Part("done", "Done")
    if driven and p.get("hidden") and not p.get("auto_parked") and step != "plan" and p["state"] != "crashed":
        return Part("needs", "Parked. Nothing happens until you unpark it", parked=True)
    if p["state"] == "needs":
        return Part("needs", "Waiting on your answer")
    if p.get("deciding"):
        return Part("track", "Chief is deciding")
    if p["state"] == "crashed":
        return Part("off", "Its agent stopped unexpectedly")
    if p["state"] == "raised":
        raw = str(p.get("action") or p.get("why") or "")
        say = "An agent already tried this once. Try again?" if "same situation" in raw else _cap(_short(raw or "Ready for you", 160))
        return Part("move", say)
    if driven and not busy and (wait := _wait_say(p)):
        return Part("track", wait, wait=True)
    going = SAY.get(step) or ("An agent is on it" if busy else "Chief has the next step")
    return Part("track" if driven or busy else "quiet", going if driven or busy or step in WAITS else "Nobody is on it")


def _moved(p: dict[str, Any]) -> float:
    return max((num(e.get("ts")) for e in p.get("activity") or [] if isinstance(e, dict)), default=0.0) or _when((p.get("mr") or {}).get("updated_at"))


def _when(iso: Any) -> float:
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0


def merged_ts(p: dict[str, Any]) -> float:
    """When this PR merged: mr.merged_at first, else the latest successful merge activity (mergedTs in app/dashboard.html)."""
    mr = raw if isinstance(raw := p.get("mr"), dict) else {}
    ts = _when(mr.get("merged_at"))
    if ts:
        return ts
    acts = raw_a if isinstance(raw_a := p.get("activity"), list) else []
    return max((num(e.get("ts")) for e in acts if isinstance(e, dict) and e.get("kind") == "merge" and e.get("ok") is not False), default=0.0)


def _progress(ps: list[dict[str, Any]]) -> dict[str, Any]:
    """How far along: of its parts, or for a single one of its own steps."""
    if len(ps) > 1:
        return {"done": sum(map(gone, ps)), "of": len(ps), "unit": "parts"}
    steps = len(ps[0].get("steps") or [])
    return {"done": steps if ps[0]["state"] == "done" else min(int(ps[0].get("step_index") or 0), max(steps - 1, 0)), "of": steps, "unit": "steps"}


def _stand(copies: list[dict[str, Any]], asked: set[int]) -> Standing:
    """One PR open in several workspaces is one part: Chief's live copy stands for it, then auto-parked, then any Chief copy.
    Another non-parked copy still surfaces when it needs you or is ready for you, and a real question wins over a hand-parked copy."""
    p = (next((c for c in copies if c.get("full_send") and not c.get("hidden")), None)
         or next((c for c in copies if c.get("full_send") and c.get("auto_parked")), None)
         or next((c for c in copies if c.get("full_send")), None)
         or next((c for c in copies if not gone(c)), copies[0]))
    says = [(c, _part_info(c, id(c) in asked)) for c in copies]

    def can_speak(c: dict[str, Any], info: Part) -> bool:
        if c is p:
            return True
        if info.parked:
            return False
        return not p.get("full_send") or info.kind == "needs" or (info.kind == "move" and not c.get("hidden"))

    opens, info = min(((c, info) for c, info in says if can_speak(c, info)), key=lambda x: (KINDS.index(x[1].kind), x[1].parked, x[0] is not p))
    return Standing(copies, p, opens, info)


def _decided(p: dict[str, Any], since: float) -> list[dict[str, Any]]:
    """What Chief settled here. One it answered and then carried out is logged twice: the second says why, the first only how to undo it."""
    out: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    for e in p.get("activity") or []:
        said, why = str(e.get("summary") or ""), str(e.get("detail") or "")
        if e.get("kind") != "decided" or e.get("ok") is False or (e.get("ts") or 0) < since or NOT_CHIEF.match(said):
            continue
        out.append({"what": _cap(re.sub(r"^Chief\s+", "", said))[:MAX_TEXT], "why": "" if why.startswith("undo: ") else why[:600],
                    "goal": title(p), "workspace": p["name"], "project": project_of(p), "at": int(e["ts"])})
        if out[-1]["what"].startswith("Chose: ") and not e.get("model"):  # with a model, it judged something new
            carried.append(out[-1])
    for chose in sorted(carried, key=lambda d: d["at"]):
        said = ("Answered for you: " + chose["what"].removeprefix("Chose: "))[:MAX_TEXT]
        if before := [d for d in out if d["what"] == said and d["at"] <= chose["at"]]:
            out.remove(max(before, key=lambda d: d["at"]))  # its own answer, and no earlier one that was never carried out
    return out


def _mine(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Every workspace of yours on the board: no hidden non-Chief rows, no reviews, automations or closed MRs."""
    pucks = [p for p in snap.get("pucks") or [] if p.get("full_send") or not p.get("hidden")]
    return [p for p in pucks if (p.get("goal") or p.get("full_send")) and p.get("step") not in ("review", "automation")
            and (p.get("mr") or {}).get("role") != "review" and (p.get("mr") or {}).get("state") != "closed"]


def groups_of(snap: dict[str, Any], questions: list[dict[str, Any]]) -> list[GoalGroup]:
    """Every goal group with its open questions and deduplicated standing parts, shared by Loft and Runway."""
    out: list[GoalGroup] = []
    for every in _groups(_mine(snap)):
        asks = {id(p): about(p, questions) for p in every}
        copies: dict[str, list[dict[str, Any]]] = {}
        for p in every:
            copies.setdefault(part_key(p), []).append(p)
        asked_ids = {i for i, qs in asks.items() if qs}
        out.append(GoalGroup(every, asks, [_stand(cs, asked_ids) for cs in copies.values()]))
    return out


def _goal(group: GoalGroup) -> dict[str, Any]:
    ps = [s.puck for s in group.stand]
    parts = sorted(group.stand, key=lambda s: KINDS.index(s.part.kind))
    top = parts[0].part
    onto = {id(p): (p.get("mr") or {}).get("target_branch") or "" for p in ps}
    heads = {(p.get("mr") or {}).get("source_branch") for p in ps}
    roots = [p for p in ps if TRUNK.fullmatch(onto[id(p)])] or [p for p in ps if onto[id(p)] not in heads]  # with the lower end of the stack on another host
    lead = min(roots or ps, key=part_key)  # not the first: the board's order follows what's urgent
    live = [p for p in ps if not gone(p)]
    proj = project_of(lead) or next((pr for p in ps if (pr := project_of(p))), "")
    return {"id": part_key(lead), "title": title(lead), "project": proj, "kind": top.kind, "say": top.say, "progress": _progress(ps),
            "driven": sum(bool(p.get("full_send")) for p in live), "live": len(live), "moved": int(max(map(_moved, group.every))),
            "asks": list(dict.fromkeys(q["id"] for p in group.every for q in group.asks[id(p)])),
            "parts": [{"id": part_key(s.puck), "title": title(s.puck), "project": project_of(s.puck), "kind": s.part.kind, "say": s.part.say,
                       "workspace": ws_id(s.opens), "driven": bool(s.puck.get("full_send"))}
                      for s in parts]}


def loft(snap: dict[str, Any], questions: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """questions: the open decision records."""
    now = time.time() if now is None else now
    mine = _mine(snap)
    goals = [_goal(g) for g in groups_of(snap, questions)]
    shipped: dict[str, dict[str, Any]] = {part_key(p): {"id": part_key(p), "title": title(p), "project": project_of(p), "at": int(at)}
               for p in mine if gone(p) and (at := merged_ts(p)) >= now - 7 * 86400}
    decided = [d for p in mine for d in _decided(p, now - 86400)]
    groups = projects.phone_groups(snap)
    return {"goals": sorted((g for g in goals if g["live"]), key=lambda g: (KINDS.index(g["kind"]), -g["moved"])),
            "shipped": sorted(shipped.values(), key=lambda s: -s["at"])[:8], "decided": sorted(decided, key=lambda d: -d["at"]), "confidence": fullsend.confidence_info()["zone"],
            **({"projects": groups} if groups else {})}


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
            with usage.nonblocking():  # an agent's usage is fetched beside it, never waited for
                _last = (time.monotonic(), snapshot())
        return _last[1]
    finally:
        _lock.release()


def current() -> dict[str, Any]:
    return loft(board(), phone_answers.open_records())
