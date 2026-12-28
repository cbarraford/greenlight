"""What the phone's Runway shows: Chief's tracks over five stages, step moves and recent merges, from the same board snapshot the Mac draws.

The rules are RWY_STAGES, RWY_AT, rwyPos, rwyTrack, rwyPart, runwayMerged, rwyProof and rwySum in app/dashboard.html (DESIGN.md §10.19a).
Like phone_loft.py, "off track" covers only a stopped agent here; see phone_loft.py's header comment."""
from __future__ import annotations

import math
import re
from typing import Any

import phone_answers
import phone_loft

STAGES = ("Build", "Review", "Check", "Try it out", "Merge")
STAGE_AT: dict[str, int] = {
    "freeform": 0, "mr_open": 0,
    "reviewed": 1, "review_bot": 1, "review": 1, "approved": 1, "threads": 1,
    "ci_green": 2, "no_conflicts": 2,
    "verified": 3, "tried": 3,
    "merge": 4, "deploy": 4,
}
URGENT = frozenset({"needs", "off", "move"})
FS_ST = re.compile(r"^(?:\(new\)|(?:[\d.]+ )?([\w?]+)\/(\S+)) → (?:([\d.]+) )?([\w?]+)\/(\S+)", re.ASCII)
PROOF_FIELDS = (
    ("goal", "Does the job"),
    ("bugs", "Bugs"),
    ("reliability", "Reliability"),
    ("security", "Security"),
    ("speed", "Speed"),
    ("design", "Design"),
    ("clean_code", "Clean code"),
    ("ux", "Look and feel"),
)


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _num(v: Any) -> float:
    if isinstance(v, bool) or v is None:
        return 0.0
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def _opt_int(v: Any) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and (s := v.strip()).isascii() and (s.isdigit() or s.startswith("-") and s[1:].isdigit()):
        return int(s)
    return None


def pos(p: dict[str, Any], step: Any) -> tuple[int, float] | None:
    """(stage index 0..4, position 0..1 along the track), or None when `step` isn't in this repo's order."""
    steps = _list(p.get("steps"))
    rev = next((j for j, k in enumerate(steps) if isinstance(k, str) and STAGE_AT.get(k) == 1), -1)
    try:
        i = steps.index(step)
    except ValueError:
        return (0, 0.05) if step == "freeform" else None
    last = 0
    st: list[int] = []
    for j, k in enumerate(steps):
        if isinstance(k, str) and k in STAGE_AT:
            raw = 0 if STAGE_AT[k] == 2 and j < rev else STAGE_AT[k]  # checks before the review are part of building
            last = max(last, raw)
        st.append(last)
    same = st.count(st[i])
    k_idx = i - st.index(st[i])
    return st[i], (st[i] + (k_idx + 1) / (same + 1)) / 5


def _cur_step(p: dict[str, Any]) -> Any:
    """Fallback step from steps/step_index/progress (fsCur + stepsOf in app/dashboard.html)."""
    steps = _list(p.get("steps"))
    n = len(steps)
    if not n or p.get("state") == "done":
        return None
    idx = _opt_int(p.get("step_index"))
    cur = min(idx, n - 1) if idx is not None else min(math.floor(_num(p.get("progress")) * n + 0.5), n - 1)
    return steps[cur] if 0 <= cur < n else None


def _moves(p: dict[str, Any]) -> list[dict[str, Any]]:
    """Recent step changes, oldest first, as {at, from, to} positions along the track."""
    acts = [e for e in reversed(_list(p.get("activity"))) if isinstance(e, dict)]
    acts.sort(key=lambda e: _num(e.get("ts")))
    out: list[dict[str, Any]] = []
    for e in acts:
        if e.get("kind") != "stage":
            continue
        m = FS_ST.search(str(e.get("summary") or ""))
        if not m or m[1] == m[4]:
            continue
        if m[1]:
            fp = pos(p, m[1])
            frm: float | None = fp[1] if fp else None
        else:
            frm = 0.0
        tp = pos(p, m[4])
        out.append({"at": int(_num(e.get("ts"))), "from": frm, "to": tp[1] if tp else None})
    return out


def _sent_back(moves: list[dict[str, Any]], now_pos: float, kind: str, waiting: bool) -> bool:
    """Stateless send-back flag: True when the latest step change moved backwards (and the change isn't waiting on a dependency).
    A phone that tracks its own 'since you last looked' timestamp should compute send-back over `moves` relative to that time."""
    if kind != "track" or waiting or not moves:
        return False
    last = moves[-1]
    return any(v is not None and v > now_pos + 0.001 for v in (last["from"], last["to"]))


def _mr_key(p: dict[str, Any]) -> str | None:
    mr = _dict(p.get("mr"))
    return f"{p.get('project') or ''} {phone_loft.mr_ref(mr)}" if phone_loft.mr_iid(mr) is not None else None


def _derived_proof(mr: dict[str, Any], v: dict[str, Any] | None) -> dict[str, str]:
    scores = _dict(v.get("scores")) if v is not None else {}
    gap = len(_list(v.get("unproven"))) if v is not None else 0
    gates = [str(g.get("name")) for g in (_list(v.get("gates")) if v is not None else []) if isinstance(g, dict) and g.get("ok")]
    ci, ok = mr.get("pipeline") == "success", _num(mr.get("approvals"))

    def by(n: float) -> str:
        return "full" if n >= 4 else "part" if n >= 3 else "none"

    out: dict[str, str] = {}
    if isinstance(g_sc := scores.get("goal_fit"), dict):
        out["goal"] = by(_num(g_sc.get("score")))
    if ci or ok > 0:
        out["bugs"] = "full" if ci and ok > 0 else "part"
    if isinstance(r_sc := scores.get("surface_realism"), dict):
        out["reliability"] = "part" if gap else by(_num(r_sc.get("score")))
    if any("perf" in g for g in gates):
        out["speed"] = "part"
    if isinstance(u_sc := scores.get("ux_craft"), dict):
        out["ux"] = by(_num(u_sc.get("score")))
    return out


def proof(p: dict[str, Any]) -> list[dict[str, str]]:
    """[{name, state: full|part|none}] for a merged change (rwyProof in app/dashboard.html)."""
    mr = _dict(p.get("mr"))
    raw_v = mr.get("verify")
    v = raw_v if isinstance(raw_v, dict) else None
    rec = _dict(v.get("quality")) if v is not None else {}
    sure = bool(v is not None and v.get("phase") == "pass")
    derived = _derived_proof(mr, v)
    out: list[dict[str, str]] = []
    for k, name in PROOF_FIELDS:
        if k == "ux" and not (rec.get("ux") is not None or "ux" in derived):
            continue
        r = rec.get(k)
        st = r["state"] if isinstance(r, dict) and r.get("state") in ("full", "part", "none") else derived.get(k, "none")
        if st == "full" and v is not None and not sure and (k != "bugs" or isinstance(r, dict) or bool(r)):
            st = "part"
        out.append({"name": name, "state": st})
    return out


def proof_summary(ps: list[dict[str, str]]) -> str:
    """Plain-English summary of recorded proof (rwySum in app/dashboard.html)."""
    none = [x for x in ps if x["state"] == "none"]
    part = [x for x in ps if x["state"] == "part"]
    if len(none) == len(ps):
        return "No proof recorded"
    if none:
        who = none[0]["name"] if len(none) == 1 else str(len(none))
        return f"{who} not checked" + (f", {len(part)} partly" if part else "")
    return f"{len(part)} partly checked" if part else "All checked"


def _merged(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Recent merges, newest first, including changes whose workspace is gone (runwayMerged in app/dashboard.html)."""
    by: dict[str, tuple[dict[str, Any], float]] = {}
    rows = [*_list(snap.get("merged")), *_list(snap.get("pucks"))]
    for p in rows:
        if not isinstance(p, dict):
            continue
        k = _mr_key(p)
        mr = _dict(p.get("mr"))
        if not k or mr.get("state") != "merged" or mr.get("role") == "review" or p.get("step") == "review":
            continue
        prev = by.get(k)
        use = p
        if prev and not mr.get("verify") and _dict(prev[0].get("mr")).get("verify"):
            use = {**p, "mr": {**mr, "verify": prev[0]["mr"]["verify"]}}
        by[k] = (use, phone_loft.merged_ts(p) or (prev[1] if prev else 0.0))
    out: list[dict[str, Any]] = []
    for k, (p, ts) in sorted(by.items(), key=lambda kv: -kv[1][1]):
        mr = _dict(p.get("mr"))
        ps = proof(p)
        out.append({
            "id": k,
            "pr": phone_loft.mr_iid(mr),
            "ref": phone_loft.mr_ref(mr),
            "title": phone_loft.title(p),
            "at": int(ts),
            "checked": sum(1 for x in ps if x["state"] == "full"),
            "part": sum(1 for x in ps if x["state"] == "part"),
            "of": len(ps),
            "summary": proof_summary(ps),
        })
    return out


def _asked_at(qs: list[dict[str, Any]], part: phone_loft.Part) -> int:
    if part.kind != "needs" or part.parked:
        return 0
    times = [ts for q in qs if (ts := _num(q.get("ts"))) > 0]
    return int(min(times)) if times else 0


def _track_row(p: dict[str, Any], opens: dict[str, Any], part: phone_loft.Part, asked_at: int) -> tuple[tuple[Any, ...], dict[str, Any]]:
    stage_i, now_pos = pos(p, p.get("step")) or pos(p, _cur_step(p)) or (0, 0.05)
    mvs = _moves(p)
    at = mvs[-1]["at"] if mvs else 0
    mr = _dict(p.get("mr"))
    pr_num = phone_loft.mr_iid(mr)
    since = int(_num(p.get("full_send_since")))
    kind = "parked" if part.parked else part.kind
    back = _sent_back(mvs, now_pos, kind, part.wait)
    twin = f"{p.get('project') or p.get('repo') or ''}\n{p['name']}"
    key = (now_pos, -(pr_num or 0), -at, -since, twin)
    row = {
        "id": phone_loft.part_key(p),
        "workspace": phone_loft.ws_id(opens),
        "pr": pr_num,
        "ref": phone_loft.mr_ref(mr),
        "title": phone_loft.title(p),
        "kind": kind,
        "say": part.say,
        "waiting": part.wait,
        "stage": STAGES[stage_i],
        "pos": now_pos,
        "back": back,
        "at": at,
        "since": since,
        "asked_at": asked_at,
        "moves": mvs,
    }
    return key, row


def runway(snap: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
    """Chief's tracks over five stages and recent merges, from one board snapshot and open decision records."""
    tracks: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for group in phone_loft.groups_of(snap, questions):
        goal_part = min((s.part for s in group.stand), key=lambda x: (phone_loft.KINDS.index(x.kind), x.parked))
        live = [s for s in group.stand if not phone_loft.gone(s.puck)]
        inherit_goal = goal_part.kind in URGENT and not any(s.part.kind in URGENT for s in live)
        goal_qs = [q for qs in group.asks.values() for q in qs]
        for s in live:
            if not s.puck.get("full_send"):
                continue
            part = goal_part if inherit_goal else s.part
            own_qs = [q for c in s.copies for q in group.asks[id(c)]]
            tracks.append(_track_row(s.puck, s.opens, part, _asked_at(own_qs or goal_qs, part)))
    tracks.sort(key=lambda x: x[0])
    return {"stages": list(STAGES), "tracks": [row for _, row in tracks], "merged": _merged(snap)}


def current() -> dict[str, Any]:
    return runway(phone_loft.board(), phone_answers.open_records())
