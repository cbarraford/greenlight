#!/usr/bin/env python3
"""bench: the outcome scorecard behind `diag.py bench`, from the trails Greenlight already keeps.

    diag.py bench [--since 30d] [--json]      (or bench.py [--since 30d])

It correlates, oldest first:
    diag/events.jsonl (and its rotated .1-.3)  orch dispatches (harness, step, repo_h, wt_h), audit spans (verdict, harness,
                                               wt_h), verify events (score, verdict), step_move (seconds in a step), chat_turn
    auto/runs.jsonl                            automation runs: engine, model, tokens, Claude's cost
    decisions.jsonl                            the questions put to you, by step (only the step, the repo hashed and the times),
                                               and each carried-out one's +24 h outcome (decisions.py outcomes)

and returns, all hashed or enum-like, every rate and average beside its sample count `n`:
    spend       tokens in and out per (harness, model, repo_h, source); cost only where the harness reports it itself
                (Claude: `cost_cents`). Codex, Gemini, agy and the rest report tokens only, and nothing here prices them.
    scorecard   per (harness, model): dispatches, retries, first-pass audit rate, verify grade, rounds to merge, tokens
    steps       per (harness, step, repo_h): dispatches, retries, audits, verify grades
    dwell       per step: p50 / p95 seconds a workspace sat there before moving on, and how many questions it raised
    full_send   observed seconds per state, publication age, conflict attempts and verification reasons
    hotspots    where the same step was dispatched again on the same workspace, most retries first
    repeats     per ping kind: deduped repeats and post-answer re-asks (decisions.jsonl)
    outcomes    per decision kind and per harness: the +24 h outcome rate (advanced + merged over known outcomes)

Attribution: an audit names its harness from the agent CLI's environment, else the worktree's latest dispatch (wt_h);
a verify event goes to the MR's latest dispatch (mrid_h); a decision to its workspace's latest dispatch before it was answered
(ws_h); a workspace that reached `done` counts its dispatches as rounds
for the harness that had its last one. What can't be attributed is "unknown", never guessed.
Stdlib only; never imports greenlight.py.
"""
import bisect
import contextlib
import json
import math
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decisions as decisions_mod  # noqa: E402
import diag  # noqa: E402
import fullsend  # noqa: E402

COST_HARNESSES = frozenset({"claude"})  # the harnesses whose cost_cents is their own exact figure (DESIGN.md §11: no invented prices)
GATE_OPS = frozenset({"gate", "review"})
TOP = 10


def _num(x):
    if not isinstance(x, int | float) or isinstance(x, bool):
        return None
    try:
        return x if math.isfinite(x) else None
    except OverflowError:  # an int too large for a float
        return None


def _tok(v, fallback=None):
    return v if isinstance(v, str) and diag.token(v) else fallback


def _utf8(v):
    if not isinstance(v, str):
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _safe_h(value):
    return diag.h(value) if _utf8(value) and value else None


def _jsonl(f, after):
    """Dict records from a JSON-lines file with a numeric ts at or after `after`; a bad line is skipped."""
    out = []
    with contextlib.suppress(OSError), open(f, errors="replace") as fh:
        for line in fh:
            with contextlib.suppress(ValueError):
                r = json.loads(line)
                if isinstance(r, dict) and _num(r.get("ts")) is not None and r["ts"] >= after:
                    out.append(r)
    return out


def automation_runs(after):
    return _jsonl(diag.home() / "auto" / "runs.jsonl", after)


def decision_records(after):
    """Only what bench needs from decisions.jsonl: when, the step and kind (tokens), the repo (hashed), wait time,
    and repeat/asked counts. Includes older records deduped inside the window (`last_ts >= after`). Never the text."""
    out = []
    for r in _jsonl(diag.home() / "decisions.jsonl", 0):
        last_ts = _num(r.get("last_ts"))
        latest = max(r["ts"], last_ts) if last_ts is not None else r["ts"]
        if latest < after:
            continue
        raw_step = r.get("step")
        raw_repo = r.get("repo")
        if (isinstance(raw_step, str) and not _utf8(raw_step)) or (isinstance(raw_repo, str) and not _utf8(raw_repo)):
            continue
        step, _ = diag.step_token(raw_step if isinstance(raw_step, str) else None)
        kind = _tok(r.get("kind"), "unknown")
        answered = _num(r.get("answered"))
        asked = _num(r.get("asked"))
        rep = _num(r.get("repeat"))
        out.append({"ts": r["ts"], "in_window": r["ts"] >= after, "step": step, "kind": kind,
                    "repo_h": diag.h(raw_repo) if isinstance(raw_repo, str) else None,
                    "wait": answered - r["ts"] if answered is not None and answered >= r["ts"] else None,
                    "asked": max(1, int(asked)) if asked is not None else 1,
                    "repeat": max(0, int(rep)) if rep is not None else 0})
    return out


def dispatches(events):
    """Every orchestrator dispatch, oldest first."""
    return [{"ts": e["ts"], "ws_h": e.get("ws_h"), "wt_h": e.get("wt_h"), "mrid_h": e.get("mrid_h"), "repo_h": e.get("repo_h"),
             "step": e.get("step") or "unknown", "harness": e.get("harness") or "unknown", "sub_h": e.get("sub_h"),
             "model": e.get("model") or "default"}
            for e in events if e.get("kind") == "orch" and e.get("did") == "dispatched"]


class Index:
    """The latest dispatch on a worktree (wt_h) or MR (mrid_h) at a moment."""

    def __init__(self, ds):
        self.by: dict[tuple, list[dict[str, Any]]] = {}
        for d in ds:
            for k in ("wt_h", "mrid_h", "ws_h"):
                if d.get(k):
                    self.by.setdefault((k, d[k]), []).append(d)
        self.ts = {k: [d["ts"] for d in v] for k, v in self.by.items()}

    def latest(self, key, value, ts):
        lst = self.by.get((key, value)) if value else None
        if not lst:
            return None
        i = bisect.bisect_right(self.ts[(key, value)], ts)
        return lst[i - 1] if i else lst[0]  # an audit before the first dispatch in the window: that worktree's agent all the same

    def all(self, key, value):
        return self.by.get((key, value), [])


def _ratio(a, n):
    return round(a / n, 3) if n else None


def _avg(total, n):
    return round(total / n, 3) if n else None


def _spread(xs):
    return {"n": len(xs), "p50": diag.pct(xs, .5), "p95": diag.pct(xs, .95)} if xs else {"n": 0, "p50": None, "p95": None}


# ---- spend

def _sub_h(rec):
    value = rec.get("sub_h")
    if isinstance(value, str) and diag.HASH.fullmatch(value):
        return None if value == diag.h("default") else value
    sub = rec.get("subscription")
    return _safe_h(sub) if isinstance(sub, str) and sub != "default" else None


def _spend_row(rows, harness, model, repo_h, source, sub_h=None):
    key = (harness, sub_h, model, repo_h, source)
    return rows.setdefault(key, {"harness": harness, **({"sub_h": sub_h} if sub_h else {}),
                                 "model": model, "repo_h": repo_h, "source": source, "n": 0,
                                 "in_tokens": 0, "out_tokens": 0, "cost_cents": None, "cost_n": 0})


def _spend_add(rows, harness, model, repo_h, source, rec):
    r = _spend_row(rows, harness, model, repo_h, source, _sub_h(rec))
    r["n"] += 1
    r["in_tokens"] += max(0, int(_num(rec.get("in_tokens")) or 0))
    r["out_tokens"] += max(0, int(_num(rec.get("out_tokens")) or 0))
    cost = _num(rec.get("cost_cents"))
    if harness in COST_HARNESSES and cost is not None and cost >= 0:  # another harness's cost field, if one ever appears, isn't used: tokens only
        r["cost_cents"] = round((r["cost_cents"] or 0) + cost, 3)
        r["cost_n"] += 1


def spend(events, runs):
    """Tokens and exact cost per (harness, model, repo_h, source). Automations come from runs.jsonl when it's there (the
    complete record), else from the trail's automation events; never both, so nothing counts twice."""
    rows: dict[tuple, dict[str, Any]] = {}
    for e in events:
        if e.get("kind") == "chat_turn":
            _spend_add(rows, _tok(e.get("harness"), "unknown"), _tok(e.get("model"), "default"), None, "chat", e)
    autos = [r for r in runs if r.get("engine") not in (None, "orchestrator")] if runs else \
        [e for e in events if e.get("kind") == "automation" and e.get("engine") not in (None, "orchestrator")]
    for r in autos:
        repo_h = r.get("repo_h") if isinstance(r.get("repo_h"), str) and diag.HASH.fullmatch(r["repo_h"]) else None
        _spend_add(rows, _tok(r.get("engine"), "unknown"), _tok(r.get("model"), "default"), repo_h, "automation", r)
    out = sorted(rows.values(), key=lambda r: (-(r["cost_cents"] or 0), -(r["in_tokens"] + r["out_tokens"])))
    tokens: dict[str, dict[str, int]] = {}
    for r in out:
        t = tokens.setdefault(r["harness"], {"n": 0, "in_tokens": 0, "out_tokens": 0})
        for k in ("n", "in_tokens", "out_tokens"):
            t[k] += r[k]
    cost_n = sum(r["cost_n"] for r in out)
    return {"rows": out, "tokens_by_harness": tokens,
            "claude_usd": round(sum(r["cost_cents"] or 0 for r in out) / 100, 4) if cost_n else None, "claude_cost_n": cost_n}


# ---- scorecard and per-step rows

def _card(harness, model, sub_h=None):
    return {"harness": harness, **({"sub_h": sub_h} if sub_h else {}), "model": model,
            "dispatches": 0, "workspaces": set(), "retries": 0,
            "audit": {"n": 0, "pass": 0, "first_n": 0, "first_pass": 0}, "verify": {"n": 0, "pass": 0, "score_n": 0, "score_sum": 0.0},
            "rounds": {"n": 0, "sum": 0}, "turns": 0, "in_tokens": 0, "out_tokens": 0, "cost_cents": None, "cost_n": 0}


def _audit_who(e, idx):
    d = idx.latest("wt_h", e.get("wt_h"), e["ts"])
    harness = _tok(e.get("harness")) or (d or {}).get("harness") or "unknown"
    return harness, (d or {}).get("model", "default"), (d or {}).get("step", "unknown"), e.get("repo_h") or (d or {}).get("repo_h"), _sub_h(e) or (d or {}).get("sub_h")


def _verify_who(e, idx):
    d = idx.latest("mrid_h", e.get("mr_h"), e["ts"])
    return (d or {}).get("harness", "unknown"), (d or {}).get("model", "default"), (d or {}).get("step", "unknown"), \
        e.get("repo_h") or (d or {}).get("repo_h"), _sub_h(e) or (d or {}).get("sub_h")


def _retry_groups(ds):
    """(ws_h, step) -> the dispatches there: more than one is a retry."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for d in ds:
        groups.setdefault((d["ws_h"], d["step"]), []).append(d)
    return groups


def _add_dispatches(cards, steps, ds):
    for (ws, _step), grp in _retry_groups(ds).items():
        for i, d in enumerate(grp):
            sub_h = _sub_h(d)
            c = cards.setdefault((d["harness"], sub_h, d["model"]), _card(d["harness"], d["model"], sub_h))
            s = steps.setdefault((d["harness"], sub_h, d["step"], d["repo_h"]), _step_row(d["harness"], d["step"], d["repo_h"], sub_h))
            for x in (c, s):
                x["dispatches"] += 1
                x["retries"] += bool(ws) and i > 0  # the second and later dispatch on the same step of the same workspace
                if ws:
                    x["workspaces"].add(ws)


def _add_audits(cards, steps, events, idx):
    first_seen = set()
    for e in events:
        if e.get("kind") != "audit" or e.get("op") not in GATE_OPS or e.get("verdict") not in ("pass", "blocked"):
            continue
        harness, model, step, repo_h, sub_h = _audit_who(e, idx)
        ok = e["verdict"] == "pass"
        c = cards.setdefault((harness, sub_h, model), _card(harness, model, sub_h))
        s = steps.setdefault((harness, sub_h, step, repo_h), _step_row(harness, step, repo_h, sub_h))
        for x in (c["audit"], s["audit"]):
            x["n"] += 1
            x["pass"] += ok
        wt = e.get("wt_h")
        if wt and wt not in first_seen:  # the worktree's first gate run in the window: did it pass without a fix?
            first_seen.add(wt)
            c["audit"]["first_n"] += 1
            c["audit"]["first_pass"] += ok


def _add_verifies(cards, steps, events, idx):
    for e in events:
        if e.get("kind") != "verify" or e.get("verdict") not in ("pass", "fail", "uncertain"):
            continue
        harness, model, step, repo_h, sub_h = _verify_who(e, idx)
        c = cards.setdefault((harness, sub_h, model), _card(harness, model, sub_h))
        s = steps.setdefault((harness, sub_h, step, repo_h), _step_row(harness, step, repo_h, sub_h))
        score = _num(e.get("score"))
        for x in (c["verify"], s["verify"]):
            x["n"] += 1
            x["pass"] += e["verdict"] == "pass"
            if score is not None:
                x["score_n"] += 1
                x["score_sum"] += score


def _add_rounds(cards, events, idx):
    """A workspace that reached done: its dispatches up to then are its rounds, credited to the harness of the last one."""
    seen = set()
    for e in events:
        ws = e.get("ws_h")
        if e.get("kind") != "step_move" or e.get("to") != "done" or not ws or ws in seen:
            continue
        mine = [d for d in idx.all("ws_h", ws) if d["ts"] <= e["ts"]]
        if not mine:
            continue
        seen.add(ws)
        last = mine[-1]
        sub_h = _sub_h(last)
        r = cards.setdefault((last["harness"], sub_h, last["model"]), _card(last["harness"], last["model"], sub_h))["rounds"]
        r["n"] += 1
        r["sum"] += len(mine)


def _add_tokens(cards, spend_rows):
    for r in spend_rows:
        sub_h = _sub_h(r)
        c = cards.setdefault((r["harness"], sub_h, r["model"]), _card(r["harness"], r["model"], sub_h))
        c["turns"] += r["n"]
        c["in_tokens"] += r["in_tokens"]
        c["out_tokens"] += r["out_tokens"]
        if r["cost_cents"] is not None:
            c["cost_cents"] = round((c["cost_cents"] or 0) + r["cost_cents"], 3)
            c["cost_n"] += r["cost_n"]


def _step_row(harness, step, repo_h, sub_h=None):
    return {"harness": harness, **({"sub_h": sub_h} if sub_h else {}), "step": step,
            "repo_h": repo_h, "dispatches": 0, "retries": 0, "workspaces": set(),
            "audit": {"n": 0, "pass": 0}, "verify": {"n": 0, "pass": 0, "score_n": 0, "score_sum": 0.0}}


def _finish_verify(v):
    return {"n": v["n"], "pass_rate": _ratio(v["pass"], v["n"]), "score_n": v["score_n"], "avg_score": _avg(v["score_sum"], v["score_n"])}


def _finish_card(c):
    a, r = c["audit"], c["rounds"]
    return {"harness": c["harness"], **({"sub_h": c["sub_h"]} if c.get("sub_h") else {}),
            "model": c["model"], "dispatches": c["dispatches"], "workspaces": len(c["workspaces"]),
            "retries": c["retries"],
            "audit": {"n": a["n"], "pass_rate": _ratio(a["pass"], a["n"]), "first_n": a["first_n"],
                      "first_pass_rate": _ratio(a["first_pass"], a["first_n"])},
            "verify": _finish_verify(c["verify"]), "rounds": {"n": r["n"], "avg": _avg(r["sum"], r["n"])},
            "turns": c["turns"], "in_tokens": c["in_tokens"], "out_tokens": c["out_tokens"],
            "cost_cents": c["cost_cents"], "cost_n": c["cost_n"]}


def _finish_step(s):
    return {"harness": s["harness"], **({"sub_h": s["sub_h"]} if s.get("sub_h") else {}),
            "step": s["step"], "repo_h": s["repo_h"], "dispatches": s["dispatches"],
            "workspaces": len(s["workspaces"]), "retries": s["retries"],
            "audit": {"n": s["audit"]["n"], "pass_rate": _ratio(s["audit"]["pass"], s["audit"]["n"])},
            "verify": _finish_verify(s["verify"])}


def scorecard(events, ds, spend_rows):
    """(per-harness/model cards, per-harness/step/repo rows)."""
    idx = Index(ds)
    cards: dict[tuple, dict[str, Any]] = {}
    steps: dict[tuple, dict[str, Any]] = {}
    _add_dispatches(cards, steps, ds)
    _add_audits(cards, steps, events, idx)
    _add_verifies(cards, steps, events, idx)
    _add_rounds(cards, events, idx)
    _add_tokens(cards, spend_rows)
    out = sorted(map(_finish_card, cards.values()), key=lambda c: (-c["dispatches"], -c["turns"], c["harness"], c["model"]))
    rows = sorted(map(_finish_step, steps.values()), key=lambda s: (-s["dispatches"], s["harness"], s["step"]))
    return out, rows


# ---- dwell and hotspots

def dwell(events, decisions):
    """Per step: how long workspaces sat in it (from step_move), and the questions asked there (decisions.jsonl)."""
    secs: dict[str, list[float]] = {}
    by_repo: dict[tuple, list[float]] = {}
    asks: dict[str, int] = {}
    waits: dict[str, list[float]] = {}
    for e in events:
        s = _num(e.get("secs"))
        if e.get("kind") == "step_move" and e.get("step") and s is not None and s >= 0:
            secs.setdefault(e["step"], []).append(s)
            by_repo.setdefault((e["step"], e.get("repo_h")), []).append(s)
    for d in decisions:
        if not d.get("in_window", True):
            continue
        k = d["step"] or "unknown"
        asks[k] = asks.get(k, 0) + 1
        if d["wait"] is not None:
            waits.setdefault(k, []).append(d["wait"])
    steps = sorted(set(secs) | set(asks), key=lambda k: -(diag.pct(secs[k], .95) if k in secs else -1))
    return {"steps": [{"step": k, **_spread(secs.get(k, [])), "asks": asks.get(k, 0), "answer": _spread(waits.get(k, []))} for k in steps],
            "by_repo": sorted(({"step": k[0], "repo_h": k[1], **_spread(v)} for k, v in by_repo.items()),
                              key=lambda r: -(r["p95"] or 0))[:TOP * 2]}


def hotspots(ds):
    """Steps dispatched more than once on the same workspace, by (step, repo_h, harness): most retries first."""
    spots: dict[tuple, dict[str, Any]] = {}
    for (ws, step), grp in _retry_groups(ds).items():
        if not ws or len(grp) < 2:
            continue
        last = grp[-1]
        sub_h = _sub_h(last)
        k = (step, last["repo_h"], last["harness"], sub_h)
        s = spots.setdefault(k, {"step": step, "repo_h": last["repo_h"], "harness": last["harness"],
                                 **({"sub_h": sub_h} if sub_h else {}), "retries": 0,
                                 "workspaces": 0, "worst": 0})
        s["retries"] += len(grp) - 1
        s["workspaces"] += 1
        s["worst"] = max(s["worst"], len(grp))
    return sorted(spots.values(), key=lambda s: (-s["retries"], -s["worst"], s["step"]))[:TOP]


def repeats(decisions):
    """Per kind: pings deduped into an existing record (`deduped`) and situations that came back after an answer (`reasked`).
    Sorted most repeats first."""
    by: dict[str, dict[str, Any]] = {}
    for d in decisions:
        k = d["kind"]
        row = by.setdefault(k, {"kind": k, "asks": 0, "deduped": 0, "reasked": 0, "repeats": 0, "max_asked": 1, "max_repeat": 0})
        row["asks"] += 1
        deduped = max(0, d["asked"] - 1)
        reasked = 1 if d["repeat"] > 0 else 0
        row["deduped"] += deduped
        row["reasked"] += reasked
        row["repeats"] += deduped + reasked
        row["max_asked"] = max(row["max_asked"], d["asked"])
        row["max_repeat"] = max(row["max_repeat"], d["repeat"])
    return sorted((r for r in by.values() if r["repeats"] > 0),
                  key=lambda r: (-r["repeats"], -r["reasked"], -r["deduped"], r["kind"]))


def _outcome_row(field, key):
    return {field: key, "n": 0, "known": 0, "good": 0, **dict.fromkeys(decisions_mod.OUTCOMES, 0)}


def _decision_harness(r, idx):
    """The harness of the latest dispatch on the decision's worktree (by path, whatever it was called then; else by name in
    the same repo) at or before its answer, else "unknown". A decision about several workspaces: theirs, when they agree."""
    members = [m for m in r["workspaces"] if isinstance(m, dict)] if isinstance(r.get("workspaces"), list) and r["workspaces"] else []
    if members:
        got = {_member_harness({k: m.get(k) if m.get(k) is not None else r.get(k) for k in ("workspace", "worktree_id", "repo", "mr")}
                               | {"answered": r.get("answered"), "ts": r.get("ts")}, idx) for m in members}
        return got.pop() if len(got) == 1 else "unknown"
    return _member_harness(r, idx)


def _member_harness(r, idx):
    ws, path = r.get("workspace"), decisions_mod.worktree_path(r.get("worktree_id"))
    repo = r.get("repo") if isinstance(r.get("repo"), str) and r["repo"] else None
    if repo is None and isinstance(r.get("mr"), str):  # a qualified ref names the project (acme/widgets#7)
        ident = decisions_mod._mr_ident(r["mr"])
        repo = ident["project"] if isinstance(ident, dict) else None
    repo_h = _safe_h(repo) if repo else None
    if repo and repo_h is None:
        return "unknown"
    try:
        wt_h = _safe_h(os.path.realpath(path)) if path else None
    except ValueError:  # a NUL in a damaged journal's path: attributed by name alone
        wt_h = None
    t = _num(r.get("answered")) or _num(r.get("ts"))  # whole seconds; a dispatch's ts isn't: + 1 below
    if t is None:
        return "unknown"
    for key in (("wt_h", wt_h), ("ws_h", _safe_h(ws))):
        for d in reversed(idx.by.get(key) or () if key[1] else ()):
            if d["ts"] < t + 1 and not (repo_h and d.get("repo_h") and d["repo_h"] != repo_h) \
                    and not (wt_h and d.get("wt_h") and d["wt_h"] != wt_h):
                return d["harness"]
    return "unknown"


def outcomes(after, ds):
    """+24 h outcomes of the decisions answered since `after`, per kind (a custom one as "custom") and per harness: counts of
    each outcome and `rate` = (advanced + merged) / known (every outcome but unknown), None when nothing is known.
    The harness comes from the dispatches in the window (ds)."""
    idx = Index(ds)
    by_kind: dict[str, dict[str, Any]] = {}
    by_harness: dict[str, dict[str, Any]] = {}
    for r in decisions_mod._jsonl_records(diag.home() / "decisions.jsonl"):  # not _jsonl: a record without ts can still be scored
        o = r.get("outcome")
        when = _num(r.get("answered")) or _num(r.get("ts"))
        if o not in decisions_mod.OUTCOMES or when is None or when < after:
            continue
        kind = r["kind"] if isinstance(r.get("kind"), str) and r["kind"] in diag.KNOWN_KINDS else "custom"
        for row in (by_kind.setdefault(kind, _outcome_row("kind", kind)),
                    by_harness.setdefault(h := _decision_harness(r, idx), _outcome_row("harness", h))):
            row["n"] += 1
            row[o] += 1
            row["known"] += o in decisions_mod.KNOWN_OUTCOMES
            row["good"] += o in decisions_mod.GOOD_OUTCOMES

    def done(rows):
        return sorted(({**r, "rate": _ratio(r["good"], r["known"])} for r in rows.values()), key=lambda r: (-r["n"], r.get("kind") or r.get("harness")))
    return {"by_kind": done(by_kind), "by_harness": done(by_harness)}


def _flow_spans(events, after, now):
    """Carry an open wait across the left edge and project it once, even if no tick ran in the window."""
    latest = {}
    for e in events:
        if e.get("kind") != "flow" or e["ts"] > now:
            continue
        if ws := _tok(e.get("ws_h")):
            latest[ws] = e
        if e["ts"] >= after:
            yield e
    for ws, e in latest.items():
        if e.get("to") == "done" or not e.get("live"):
            continue
        elapsed = now - e["ts"]
        age = _num(e.get("publication_age"))
        yield {"ts": now, "ws_h": ws, "state": e.get("to"), "secs": elapsed,
               "unpublished_secs": elapsed if e.get("local") else 0, "publication_age": None if age is None else age + elapsed}


def _latency(xs):
    return {**_spread(xs), "p90": diag.pct(xs, .9) if xs else None}


def _handoffs(events, now):
    """Membership bounds a generation. A done flow alone says nothing about a forge merge."""
    enrolled = set()
    departures: dict = {}
    observed: dict = {}
    ready: dict = {}
    verifies: Counter = Counter()
    for e in events:
        gen = _tok(e.get("generation_h"))
        if not gen or e["ts"] > now:
            continue
        if e.get("kind") == "full_send":
            if e.get("did") == "on":
                enrolled.add(gen)
            else:
                departures[gen] = e
        elif e.get("kind") == "flow":
            observed.setdefault(gen, _num(e.get("observed")) or e["ts"])
            if e.get("ready"):
                if (at := _num(e.get("ready_at"))) is not None:
                    ready[gen] = at
                else:
                    ready.setdefault(gen, e["ts"])
            elif e.get("to") != "done":
                ready.pop(gen, None)
            if e.get("reason"):
                verifies[gen] += 1
    return departures, observed, ready, verifies, enrolled


_UNSET: Any = object()


def _trail_start(now: float | None = None, base: Path | None = None) -> float | None:
    """Oldest finite event timestamp retained in the backend trail (events.jsonl and its rotated copies)."""
    base = diag.path() if base is None else base
    oldest: float | None = None
    for f in [Path(f"{base}.{i}") for i in range(diag.KEEP, 0, -1)] + [base]:
        with contextlib.suppress(OSError), open(f, errors="replace") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    r = json.loads(line)
                    if isinstance(r, dict) and (ts := _num(r.get("ts"))) is not None and (now is None or ts <= now):
                        oldest = ts if oldest is None or ts < oldest else oldest
    return oldest


def _covered_days(events, after, now, trail_start):
    if trail_start is _UNSET:
        trail_start = min((ts for e in events if (ts := _num(e.get("ts"))) is not None and ts <= now), default=None)
    covered_from = max(after or 0, trail_start) if trail_start is not None else None
    return (now - covered_from) / 86400 if covered_from is not None and now > covered_from else None


def _assignments(events, after, now, trail_start=_UNSET):
    departures, observed, ready, verifies, enrolled = _handoffs(events, now)
    # Live membership outlasts rotated enrollment records. Never emit identifiers from the snapshot.
    ages = [now - start for m in fullsend.members().values() if not m.get("joining")
            and (start := _num(m.get("since"))) is not None and 0 <= start <= now]
    durations, first, waits, retries = [], [], [], []
    partial = 0
    missing = withdrawn = merged = closed = 0
    for gen, e in departures.items():
        start, end = _num(e.get("enrolled")), _num(e.get("merged"))
        if end is None or start is None or not start <= end <= now:
            if e["ts"] >= after:
                if e.get("result") == "withdrawn":
                    withdrawn += 1
                elif e.get("result") in ("closed", "replaced"):
                    closed += 1
                else:
                    missing += 1
        elif end >= after:
            merged += 1
            durations.append(end - start)
            if start <= observed.get(gen, math.inf) <= end:
                first.append(end - observed[gen])
            if start <= ready.get(gen, math.inf) <= end:
                waits.append(end - ready[gen])
            if gen not in enrolled:  # Earlier launches may have rotated out with the enrollment.
                partial += 1
            elif verifies[gen]:
                retries.append(verifies[gen] - 1)
    days = _covered_days(events, after, now, trail_start)
    return {"merged": merged, "covered_days": round(days, 3) if days else None,
            "merges_per_day": round(merged / days, 3) if days else None,
            "merges_per_hour": round(merged / (24 * days), 4) if days else None,
            "enrollment_to_merge_secs": _latency(durations), "observed_to_merge_secs": _latency(first),
            "ready_to_merge_secs": _latency(waits), "open_age_secs": _latency(ages),
            "closed": closed, "withdrawn": withdrawn, "missing_evidence": missing, "verify_retries": _spread(retries),
            "single_verify_merges": retries.count(0), "partial_histories": partial}


def _wall_time(intervals):
    total = right = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(right, start))
        right = max(right, end)
    return round(total, 3)


def _infrastructure(events, after, now):
    """Fleet-wide job timings. Slot waits can overlap other jobs, so report wall time separately."""
    waits, runs, intervals, audits = [], [], [], []
    gates: Counter = Counter()
    for e in events:
        if not after <= e["ts"] <= now:
            continue
        secs = _num(e.get("secs"))
        if secs is None or secs < 0:
            continue
        if e.get("kind") == "audit" and e.get("op") == "gate":
            audits.append(secs)
        if e.get("kind") == "local_gate" and e.get("cached") is False and e.get("tree_h"):
            if (tree := _tok(e.get("tree_h"))) and (name := _tok(e.get("name_h"))):
                gates[(tree, name)] += 1
        if e.get("kind") == "tryout" and e.get("op") == "run":
            intervals.append((max(after, e["ts"] - secs), e["ts"]))
            wait = _num(e.get("wait_secs"))
            if wait is not None and 0 <= wait <= secs + .05:
                waits.append(wait)
                runs.append(max(0, secs - wait))
    return {"queue_secs": _latency(waits), "non_queue_secs": _latency(runs), "tryout_wall_secs": _wall_time(intervals),
            "audit_gate_secs": _spread(audits), "repeated_local_gates": sum(n - 1 for n in gates.values())}


def full_send(events, after, now, *, trail_start=_UNSET):
    """Split the first observed interval at the window boundary. A job can remain unpublished while it waits."""
    seconds: dict[str, float] = {}
    rounds: dict[str, int] = {}
    ages = {}
    attempts: Counter = Counter()
    repeats: Counter = Counter()
    unpublished = 0
    for e in _flow_spans(events, after, now):
        elapsed = max(0, _num(e.get("secs")) or 0)
        span = max(0, min(elapsed, e["ts"] - after))
        tail = min(span, max(0, _num(e.get("tail_secs")) or 0))
        for owner, secs in ((e.get("state"), span - tail), (e.get("to"), tail)):
            if secs and _tok(owner) in diag.FLOW_STATES:
                seconds[owner] = seconds.get(owner, 0) + secs
        unpublished += max(0, (_num(e.get("unpublished_secs")) or 0) - (elapsed - span))
        # A refund may belong to a launch before the reporting window.
        key = (_tok(e.get("ws_h")), _tok(e.get("recovery_h")))
        attempts[key] += _num(e.get("attempts")) or 0
        repeats[key] += _num(e.get("repeats")) or 0
        if reason := _tok(e.get("reason")):
            rounds[reason] = rounds.get(reason, 0) + 1
        if ws := _tok(e.get("ws_h")):
            ages[ws] = _num(e.get("publication_age"))
    return {"assignments": _assignments(events, after, now, trail_start=trail_start), "fleet": _infrastructure(events, after, now),
            "workspaces": len(ages), "elapsed_secs": sum(seconds.values()), "seconds": seconds, "unpublished_secs": unpublished,
            "decision_secs": seconds.get("human", 0) + seconds.get("approval", 0),
            "attempts": sum((+attempts).values()), "repeats": sum((+repeats).values()),
            "rounds": rounds, "publication_age_secs": _spread([age for age in ages.values() if age is not None])}


def compute(after, now=None):
    """The whole bench payload since `after` (epoch seconds). Hashed and enum-like only, like the trail it reads."""
    now = round(time.time(), 3) if now is None else now  # match the trail timestamp precision
    trail = [e for e in diag.read(after, include_flow=True) if _num(e.get("ts")) is not None]
    events = [e for e in trail if e["ts"] >= after]
    runs, decisions = automation_runs(after), decision_records(after)
    ds = dispatches(events)
    sp = spend(events, runs)
    cards, steps = scorecard(events, ds, sp["rows"])
    return {"since": round(after), "until": round(now), "days": round((now - after) / 86400, 1) if after else None,
            "sources": {"events": len(events), "runs": len(runs), "decisions": sum(d["in_window"] for d in decisions), "dispatches": len(ds)},
            "spend": sp, "scorecard": cards, "steps": steps, "dwell": dwell(events, decisions), "hotspots": hotspots(ds),
            "repeats": repeats(decisions),
            "outcomes": outcomes(after, ds),
            "full_send": full_send(trail, after, now, trail_start=_trail_start(now=now)),
            "notes": {"cost": "cost_cents is the harness's own figure, reported by Claude only; other harnesses show tokens, never a price",
                      "n": "every rate and average sits beside its sample count; read a small n as a hint, not a result"}}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="bench.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default="30d")
    a = ap.parse_args(argv)
    with diag.span("bench"):
        out = compute(diag.since(a.since))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    diag.install("bench")
    main()
