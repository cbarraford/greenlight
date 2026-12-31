"""Workspace page facts, AI layout design, and next-step suggestion domain module."""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from _gl.state_io import write_json_atomic as _write_json
from dash_rpc.source import (
    HIST_RE,
    DashDataSource,
    _read_cached_json_file,
    bind_source,
    dash_dir,
    resolve,
    safe,
    same_path,
)

# Puck states, most urgent first. Size in the overview follows this order.
STATES = ["needs", "crashed", "raised", "working", "queued", "quiet", "done"]

CATALOG = {
    # widget: (props, when to use). P = also fits inside a puck.
    "text": ('{"text": str}', "P one short line of what is happening"),
    "stat": ('{"value": str, "label": str}', "P one big number or value"),
    "bar": ('{"done": num, "total": num, "label": str}', "P done out of total"),
    "stack": ('{"parts": [{"label": str, "value": num, "tone": tone}]}', "P parts of a whole"),
    "grid": ('{"cells": [tone], "cols": int}', "P many small pass/fail results"),
    "steps": ('{"steps": [str], "current": int}', "P a sequence with a current step (0-based)"),
    "meter": ('{"value": 0-100, "label": str}', "P a level against a target"),
    "spark": ('{"points": [num], "label": str}', "P a trend over time"),
    "kv": ('{"rows": [[str, str]]}', "labelled facts"),
    "list": ('{"items": [{"text": str, "detail": str, "tone": tone}]}', "a short list of things"),
    "ranked": ('{"items": [{"label": str, "value": 0-100}]}', "options or hypotheses ranked by weight"),
    "timeline": ('{"items": [{"ts": "YYYY-MM-DD HH:MM", "text": str, "tone": tone}]}', "dated events, newest first"),
    "files": ('{"files": [{"path": str, "add": int, "del": int}]}', "files changed"),
    "log": ('{"lines": [str]}', "raw output or transcript lines"),
    "checklist": ('{"items": [{"text": str, "done": bool}]}', "things to do with done state"),
    "links": ('{"links": [{"label": str, "url": str}]}', "where to go: MR, pipeline, docs"),
    "callout": ('{"text": str, "tone": tone}', "the one thing that matters most right now"),
    "heatmap": ('{"rows": [{"label": str, "cells": [tone]}]}', "results per item over runs"),
    "table": ('{"columns": [str], "rows": [[str]]}', "small comparisons"),
    "note": ('{"text": str}', "a paragraph of explanation"),
}
TONES = "ok | warn | bad | info | idle"
TILES = ("stat", "meter", "bar", "spark", "grid", "stack", "note")
WIDE = ("files", "list")
PAGE_V = 2  # bump when the layout shape changes so cached pages are redesigned

SUGGEST_PUCK = ("name", "goal", "state", "why", "step", "owner", "action", "advice", "blocking", "steps", "step_index", "attempts", "branch")
SUGGEST_LIFE = ("stage_name", "sub_name", "holder", "pile", "by", "why", "do")
SUGGEST_MR = (
    "iid", "ref", "title", "draft", "state", "pipeline", "conflicts", "threads", "threads_total", "approvals",
    "approvals_required", "mergeable", "source_branch", "target_branch", "labels", "milestone", "approved_by",
)
SUGGEST_VERIFY = ("verdict", "phase", "round", "max_rounds", "stale", "summary", "defects", "unproven")
SUGGEST_FACTS_MAX = 12000

SIG_FIELDS = ("state", "step", "owner", "agent", "mr", "verdict", "stale", "round", "attempts", "stuck")
PAGE_FIELDS = ("step", "mr", "verdict", "stale", "round", "attempts", "stuck")
_PAGE_OF_SIG = tuple(SIG_FIELDS.index(k) for k in PAGE_FIELDS)
PAGE_LOCK_WAIT = 240  # seconds a page run waits for another run designing the same workspace


def _default_snapshot(*, full: bool = False, only_name: str | None = None) -> dict[str, Any]:
    from dash_rpc.snapshot import snapshot  # noqa: PLC0415

    return snapshot(full=full, only_name=only_name)


def _quick_snapshot(name: str, *, path: str | None = None, source: DashDataSource | None = None) -> dict[str, Any] | None:
    from dash_rpc import snapshot as snap_mod  # noqa: PLC0415

    snap_fn = resolve("snapshot", _default_snapshot, source=source)
    if snap_fn not in (_default_snapshot, snap_mod.snapshot):
        return None
    return snap_mod.quick_puck_snapshot(name, path=path, source=source)


def _default_verify_thumbs(path: str, vs: dict[str, Any]) -> list[Any]:
    from dash_rpc.trees import _verify_thumbs  # noqa: PLC0415

    return _verify_thumbs(path, vs)


def record(pucks: list[dict[str, Any]], *, source: DashDataSource | None = None) -> None:
    """Append a history line per puck whose (state, step, owner) moved since the last tick."""
    d = dash_dir(source=source)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "state.json"
    loaded = _read_cached_json_file(f)
    prev = loaded if isinstance(loaded, dict) else {}
    cur: dict[str, Any] = {}
    for p in pucks:
        p_sig = [p["state"], p["step"], p["owner"]]
        cur[p["name"]] = p_sig
        prev_sig = prev.get(p["name"])
        if isinstance(prev_sig, list) and len(prev_sig) == 3 and prev_sig != p_sig:
            with open(d / f"{safe(p['name'])}.jsonl", "a") as h:
                h.write(json.dumps({"ts": int(time.time()), "from": prev_sig, "to": p_sig, "action": p["action"][:200]}) + "\n")
    if loaded is None or prev != cur:
        _write_json(f, cur)


def history(name: str, *, source: DashDataSource | None = None) -> list[dict[str, Any]]:
    import greenlight  # noqa: PLC0415

    hf = greenlight.history_file(name)
    try:
        hlines = hf.read_text().splitlines() if hf.exists() else []
    except OSError:
        hlines = []
    notes = [{"ts": m[1], "text": m[2]} for line in hlines if (m := HIST_RE.match(line))]
    moves: list[dict[str, Any]] = []
    jf = dash_dir(source=source) / f"{safe(name)}.jsonl"
    try:
        jlines = jf.read_text().splitlines() if jf.exists() else []
    except OSError:
        jlines = []
    for line in jlines:
        try:
            e = json.loads(line)
            moves.append({
                "ts": time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"])),
                "text": f"{e['from'][0]} → {e['to'][0]} ({e['to'][1]}/{e['to'][2]}): {e['action']}",
                "state": e["to"][0],
            })
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    return sorted(notes + moves, key=lambda e: e["ts"], reverse=True)[:60]


def git_facts(path: str, *, with_files: bool = True) -> dict[str, Any]:
    cmd = ["git", "-C", path, "-c", "core.quotepath=false", "log", "-15", "--format=@%h\t%cI\t%s"]
    if with_files:
        cmd.append("--numstat")
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    commits: list[dict[str, Any]] = []
    files: dict[str, dict[str, Any]] = {}
    for line in out.splitlines():
        if line.startswith("@"):
            h, ts, subj = line[1:].split("\t", 2)
            commits.append({"sha": h, "ts": ts[:16].replace("T", " "), "subject": subj})
        elif with_files and line.count("\t") == 2:
            a, d, p = line.split("\t")
            f = files.setdefault(p, {"path": p, "add": 0, "del": 0})
            f["add"] += int(a) if a.isdigit() else 0
            f["del"] += int(d) if d.isdigit() else 0
    return {"commits": commits, "files": sorted(files.values(), key=lambda f: -(f["add"] + f["del"]))[:12]}


def _cached_mr_facts(mr: dict[str, Any]) -> dict[str, Any]:
    """Cached projection of ``mr_facts()`` from ``last.json``'s MR summary, without a live forge call."""
    return {
        "pipeline": mr.get("pipeline"),
        "pipeline_url": mr.get("pipeline_url"),
        "jobs": [],
        "unresolved": mr.get("threads"),
        "approved_by": list(mr.get("approved_by") or []),
        "conflicts": mr.get("conflicts"),
        "milestone": mr.get("milestone"),
        "updated": mr.get("updated_at"),
        "labels": list(mr.get("labels") or []),
    }


def mr_facts(project: str, iid: Any, forge: str = "gitlab") -> dict[str, Any]:
    import greenlight  # noqa: PLC0415

    try:
        mr = greenlight.mr_details(project, iid, forge)
        jobs = [{k: c[k] for k in ("name", "stage", "status")} for c in mr.get("_checks", [])]
        if (pl := mr.get("head_pipeline")) and pl.get("id"):
            jobs = [
                {"name": j["name"], "stage": j["stage"], "status": j["status"]}
                for j in greenlight.gl_all(
                    f"projects/{greenlight.pid(project)}/pipelines/{pl['id']}/jobs"
                    "?scope[]=failed&scope[]=success&scope[]=running&scope[]=pending"
                )
            ]
        return {
            "pipeline": (mr.get("head_pipeline") or {}).get("status"),
            "pipeline_url": (mr.get("head_pipeline") or {}).get("web_url"),
            "jobs": jobs[:60],
            "unresolved": len(greenlight.unresolved(mr)),
            "approved_by": mr.get("_approved_by", []),
            "conflicts": mr.get("has_conflicts"),
            "milestone": (mr.get("milestone") or {}).get("title"),
            "updated": mr.get("updated_at"),
            "labels": mr.get("labels", []),
        }
    except Exception as e:
        return {"error": str(e)[:200]}


def _failed_approaches(name: str, detail: dict[str, Any] | None = None) -> list[Any] | None:
    """Use the card resolved alongside this row. Standalone callers may only have a puck."""
    import ws_state  # noqa: PLC0415

    if detail is None or "failed_approaches" not in detail:
        try:
            detail = ws_state.load(ws_state.current_key(name))
        except (OSError, ValueError, SystemExit):
            return None
    failed = detail.get("failed_approaches")
    return failed if isinstance(failed, list) else None


def _verify_with_thumbs(p: dict[str, Any], *, source: DashDataSource | None = None) -> Any:
    import greenlight  # noqa: PLC0415

    mr = p["mr"]
    vs = greenlight.verify_status(p["project"], mr["iid"], mr.get("sha"))
    if isinstance(vs, dict):
        thumbs = resolve("_verify_thumbs", _default_verify_thumbs, source=source)(p.get("path") or "", vs)
        if thumbs:
            vs = {**vs, "thumbs": thumbs}
    return vs


def facts(
    name: str,
    *,
    path: str | None = None,
    quick: bool = False,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    hist_fn = resolve("history", history, source=source)
    git_fn = resolve("git_facts", git_facts, source=source)
    if quick:
        return _quick_facts(name, path=path, hist_fn=hist_fn, git_fn=git_fn, source=source)
    snap = resolve("snapshot", _default_snapshot, source=source)(full=True, only_name=name)
    same = [p for p in snap["pucks"] if p["name"] == name]
    p = next((p for p in same if path and p["path"] == path), same[0] if len(same) == 1 or same and not path else None)
    if not p:
        raise SystemExit(json.dumps({"error": f"no workspace {name}"}))
    mr = p.get("mr") if isinstance(p.get("mr"), dict) else None
    has_mr = bool(mr and mr.get("iid"))
    want_mr = bool(has_mr and mr and mr.get("state") == "opened")
    mr_fn = resolve("mr_facts", mr_facts, source=source)
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_hist = pool.submit(contextvars.copy_context().run, hist_fn, name)
        f_git = pool.submit(contextvars.copy_context().run, git_fn, p["path"])
        f_mr = (
            pool.submit(contextvars.copy_context().run, mr_fn, p["project"], mr["iid"], mr.get("forge") or "gitlab")
            if want_mr and mr is not None
            else None
        )
        f_ver = pool.submit(contextvars.copy_context().run, _verify_with_thumbs, p, source=source) if has_mr else None
        f: dict[str, Any] = {"puck": p, "history": f_hist.result(), "git": f_git.result()}
        if failed := _failed_approaches(name, snap):
            f["failed_approaches"] = failed[:5]
        if f_mr is not None:
            f["mr_live"] = f_mr.result()
        if f_ver is not None:
            f["verify"] = f_ver.result()
    return f


def _quick_facts(
    name: str,
    *,
    path: str | None,
    hist_fn: Any,
    git_fn: Any,
    source: DashDataSource | None,
) -> dict[str, Any]:
    prefetch_git = bool(path and git_fn is git_facts and os.path.isdir(path))
    with ThreadPoolExecutor(max_workers=1) if prefetch_git else contextlib.nullcontext() as pool:
        f_git = pool.submit(git_facts, path, with_files=False) if pool is not None and path else None
        snap = _quick_snapshot(name, path=path, source=source)
        if snap is None:
            snap = resolve("snapshot", _default_snapshot, source=source)(full=True, only_name=name)
        same = [p for p in snap["pucks"] if p["name"] == name]
        p = next((p for p in same if path and p["path"] == path), same[0] if len(same) == 1 or same and not path else None)
        if not p:
            if f_git is not None:
                f_git.result()
            raise SystemExit(json.dumps({"error": f"no workspace {name}"}))
        if f_git is not None and p["path"] == path:
            git_data = f_git.result()
        else:
            if f_git is not None:
                f_git.result()
            git_data = git_facts(p["path"], with_files=False) if git_fn is git_facts else git_fn(p["path"])
    f: dict[str, Any] = {"puck": p, "history": hist_fn(name), "git": git_data}
    if failed := _failed_approaches(name, snap):
        f["failed_approaches"] = failed[:5]
    mr = p.get("mr") if isinstance(p.get("mr"), dict) else None
    if mr and mr.get("iid") and mr.get("state") == "opened":
        f["mr_live"] = _cached_mr_facts(mr)
    if mr and mr.get("iid"):
        f["verify"] = _verify_with_thumbs(p, source=source)
    return f


def design(
    f: dict[str, Any],
    model: str | None = None,
    effort: str = "low",
    fallbacks: Any = None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    if isinstance(ag := (f.get("puck") or {}).get("agent"), dict):  # a long message mustn't push the MR, git and history out of the prompt
        f = {**f, "puck": {**f["puck"], "agent": {**ag, "last": (ag.get("last") or "")[-6000:]}}}
    pick = lambda ks: "\n".join(f"- {k} {CATALOG[k][0]}: {CATALOG[k][1].removeprefix('P ')}" for k in ks)
    prompt = (
        "You pick the Insights for one workspace's page in a developer's Mac app. The page already shows, as fixed parts: "
        "the MR title and goal, the current step and next action, all lifecycle steps, the agent and its last message, "
        "pipeline status, conflicts, unresolved threads, approvals, milestone, labels, links, history and commits. "
        "NEVER repeat any of those. Insights add what they don't say: e.g. CI jobs as a grid, where the diff is as a stack, "
        f"commit cadence as a spark, one non-obvious finding as a note. Tone is one of {TONES}.\n"
        f"Tile widgets:\n{pick(TILES)}\nWide panel widgets:\n{pick(WIDE)}\n"
        f"Puck widgets (fit inside a small hex on the overview):\n{pick(k for k, v in CATALOG.items() if v[1].startswith('P '))}\n\n"
        'Return ONLY JSON, no prose: {"puck": {"widget": w, "props": {...}}, '
        '"tiles": [{"widget": w, "title": 2-4 words, "props": {...}}], "wide": {"widget": w, "title": 2-4 words, "props": {...}} or null}.\n'
        "0 to 3 tiles, most useful first. Fewer is better than filler. Build every value from the facts; never invent data.\n\nFacts:\n"
        + json.dumps(f)[:30000]
    )
    ask_fn = resolve("ask", ask, source=source)
    answer_text = ask_fn(prompt, model, effort, fallbacks=fallbacks, slot="page")
    m = re.search(r"\{.*\}", answer_text, re.S)
    if not m:
        raise ValueError("designer returned no layout")
    return validate(json.loads(m[0]))


def ask(
    prompt: str,
    model: str | None,
    effort: str,
    fallbacks: Any = None,
    slot: str | None = None,
    timing: dict[str, Any] | None = None,
) -> str:
    """One headless answer from the harness ``model`` names."""
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415

    return harness.ask(
        prompt,
        model=model,
        effort=effort,
        default=greenlight.CONFIG["llm_harness"],
        fallbacks=fallbacks,
        slot=slot,
        **({"timing": timing} if timing is not None else {}),
    )


def _suggest_cache_id(name: str, ws_path: str | None = None, *, shared: bool = False) -> str:
    """Cache slot for a workspace suggestion: ``name@digest(path)`` when duplicate names share a host, else ``name``."""
    if shared and ws_path:
        import ws_state  # noqa: PLC0415

        return f"{name}@{ws_state.digest(ws_path)}"
    return name


def _fast_cached_suggest(
    name: str,
    cached: dict[str, Any] | None = None,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any] | None:
    """Validate a cached suggestion directly against last.json before running a live worktree/ps/tmux snapshot."""
    import blocking  # noqa: PLC0415
    import ws_state  # noqa: PLC0415
    from dash_rpc.source import _load_last_json  # noqa: PLC0415
    from dashboard_rows import _normalize_row, advice, state_of  # noqa: PLC0415

    try:
        snap = resolve("_load_last_json", _load_last_json, source=source)(copy_data=False)
    except (OSError, ValueError):
        return None
    raw_rows = snap.get("rows") if isinstance(snap, dict) else None
    if not isinstance(raw_rows, list):
        return None
    all_same = [r for r in raw_rows if isinstance(r, dict) and r.get("name") == name]
    matches = [r for r in all_same if not path or same_path(r.get("path"), path)]
    if len(matches) != 1:
        return None
    r = dict(matches[0])
    ws_path = r.get("path")
    if not isinstance(ws_path, str) or not ws_path or not os.path.exists(ws_path):
        return None
    cache_id = _suggest_cache_id(name, ws_path, shared=len(all_same) > 1)
    if cached is None or cache_id != name:
        cached = resolve("cached_suggest", cached_suggest, source=source)(cache_id)
    if not isinstance(cached, dict) or "key" not in cached:
        return None
    if cached.get("path") and not same_path(cached.get("path"), ws_path):
        return None
    prompt = cached.get("prompt")
    if not (isinstance(prompt, str) and prompt.strip() and not cached.get("stale") and not cached.get("error")):
        return None
    if "label" not in cached or not (bool(cached["label"]) or cached.get("ok") is True):
        return None
    _normalize_row(r)
    blk = blocking.cached()
    card_key = r.get("card")
    if not card_key:
        keyed = ws_state.keyed([r], migrate=False)
        card_key = keyed[0].get("card") if keyed else None
    card = ws_state.load(card_key) if card_key else ws_state.blank(name)
    att = ws_state.stage_attempts(card, r, check_local=True)
    adv = advice(r, attempts=att)
    key = suggest_key(r, att, adv, blk)
    if cached.get("key") != key or (adv is None and "advice" not in cached) or not _suggest_identity_matches(cached, r):
        return None
    st, _ = state_of(r, blk)
    sig_val = sig(
        {"state": st, "step": r["next"]["step"], "owner": r["next"]["owner"], "agent": r.get("agent") or {}, "mr": r.get("mr"), "attempts": att},
        source=source,
    )
    out = {k: v for k, v in cached.items() if k != "path"} | {"sig": sig_val, "key": key}
    return out | ({"path": ws_path} if path else {})


def suggest(
    name: str,
    model: str | None = None,
    effort: str = "low",
    fallbacks: Any = None,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """The console drawer's ghost prompt: greenlight's next step, written as a task for an agent."""
    import diag  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    with bind_source(source), diag.span("suggest", ws_h=diag.h(name)) as sp:
        snap_fn = resolve("snapshot", _default_snapshot, source=source)
        cached_fn = resolve("cached_suggest", cached_suggest, source=source)
        facts_fn = resolve("suggest_facts", suggest_facts, source=source)
        ask_fn = resolve("ask", ask, source=source)
        t = time.monotonic()
        if (fast := _fast_cached_suggest(name, None, path=path, source=source)) is not None:
            sp["snap_secs"] = time.monotonic() - t
            sp["op"] = "hit"
            return fast
        detail = snap_fn(full=True, only_name=name)
        same_name = [p for p in detail["pucks"] if p["name"] == name]
        matches = [p for p in same_name if not path or same_path(p.get("path"), path)]
        sp["snap_secs"] = time.monotonic() - t
        if len(matches) > 1:
            sp["op"] = "ambiguous"
            return {"name": name, "error": f"ambiguous workspace {name!r}: pass --path"}
        p = matches[0] if matches else None
        if not p:
            sp["op"] = "gone"
            return {"name": name, "error": f"no workspace {name}"}
        cache_id = p.get("page_id") or _suggest_cache_id(name, p.get("path"), shared=len(same_name) > 1)
        cached = cached_fn(cache_id)
        cache, s, key = dash_dir(source=source) / "suggest" / f"{safe(cache_id)}.json", p["sig"], p.get("suggest_key") or p["sig"]
        meta = {k: p[k] for k in ("path", "project") if p.get(k)}
        if usable_suggest(cached, p):
            sp["op"] = "hit"
            if "key" not in cached and p.get("suggest_key"):
                with contextlib.suppress(OSError):
                    _write_json(cache, cached | {"key": key})
            hit = {k: v for k, v in cached.items() if k != "path"} | {"sig": s, "key": key}
            return hit | ({"path": p["path"]} if path and p.get("path") else {})
        t = time.monotonic()
        prompt = suggest_prompt(p, facts_fn(p, detail))
        sp["facts_secs"], sp["prompt_chars"] = time.monotonic() - t, len(prompt)
        timing: dict[str, Any] = {}
        t = time.monotonic()
        label, text = split_label(ask_fn(prompt, model, effort, fallbacks=fallbacks, slot="suggest", timing=timing))
        sp.update(timing, ask_secs=time.monotonic() - t)
        if not text:
            sp["op"] = "failed"
            return {
                "name": name,
                "sig": s,
                "key": key,
                "error": f"{model or greenlight.CONFIG['llm_harness']} gave no answer (a usage limit, or a model this host can't run)",
            }
        sp["op"] = "asked"
        tip, text = split_advice(text)
        out = {
            "name": name,
            "sig": s,
            "key": key,
            "prompt": text[:1000],
            "label": label,
            "advice": tip[:300],
            **({"path": p["path"]} if path and p.get("path") else {}),
        }
        _write_json(cache, out | meta | {"ok": True})
        return out


def suggest_prompt(p: dict[str, Any], f: dict[str, Any]) -> str:
    """``suggest``'s instructions for this puck, then its facts."""
    import greenlight  # noqa: PLC0415

    want = p.get("advice") is None
    retry_hint = (
        "Prior attempt(s) on this stage failed (see puck.attempts and failed_approaches); do not repeat the same approach — "
        "diagnose the blocker or suggest a different concrete step. "
    ) if p.get("attempts") else ""
    return (
        f"You are {greenlight.CONFIG['name']}, a developer's agent manager. Write the ONE prompt the developer should send to a fresh coding agent "
        "working in this workspace so it does the next thing toward the workspace goal. Ground it on greenlight's next step "
        "(puck.step, puck.owner, puck.action) and on the move the lifecycle calls for: puck.life says where the change is and who holds it, "
        "and puck.life.do says in plain words what has to happen now, so the prompt must carry out or prepare exactly that move and "
        "nothing else; be concrete (MR number, failing job, file, thread) using only the facts. "
        "If the next move is the developer's own (a review, an approval, an answer), the prompt prepares it for them "
        "(e.g. summarize the diff and open threads, draft a reply) and must not approve, comment or push. "
        + retry_hint
        + "Rules: don't suggest merging (greenlight merges). "
        + "".join(f"{r.rstrip('.')}. " for r in greenlight.CONFIG["suggest_rules"])
        + "Reply with a 1 to 4 word button label for the step on the first line (imperative, e.g. Fix failing lint job), "
        + (
            "then a line starting `Advice:` with one sentence telling the developer what to do next themselves (don't restate "
            "puck.action, they see it), "
            if want
            else ""
        )
        + "then the prompt on the next line: 1 to 3 imperative sentences, no quotes, no preamble.\n\nFacts:\n"
        + json.dumps(f)[:SUGGEST_FACTS_MAX]
    )


def _clip(v: Any, n: int = 300) -> Any:
    """A fact cut to size: strings to n chars, lists to their first 6 (each clipped), dicts by value."""
    if isinstance(v, str):
        return v[:n]
    if isinstance(v, list):
        return [_clip(x, n) for x in v[:6]]
    if isinstance(v, dict):
        return {k: _clip(x, n) for k, x in v.items()}
    return v


def suggest_puck(p: dict[str, Any]) -> dict[str, Any]:
    """The puck as suggest's prompt sees it: its step and move, MR and agent, no page furniture."""
    out: dict[str, Any] = {k: _clip(p[k]) for k in SUGGEST_PUCK if p.get(k) not in (None, "", [], {})}
    if isinstance(p.get("life"), dict):
        out["life"] = {k: _clip(p["life"][k], 600) for k in SUGGEST_LIFE if p["life"].get(k)}
    if isinstance(p.get("step_meta"), dict) and p.get("step") in p["step_meta"]:
        out["step_meta"] = _clip(p["step_meta"][p["step"]])
    ag = p.get("agent") or {}
    out["agent"] = {"type": ag.get("type"), "state": ag.get("state"), "last": (ag.get("last") or "")[-6000:]}
    if mr := p.get("mr"):
        out["mr"] = {k: _clip(mr[k]) for k in SUGGEST_MR if mr.get(k) not in (None, "", [])}
    return out


def suggest_extras(hist: Any, git: Any, failed: Any, mr_live: Any, verify: Any) -> dict[str, Any]:
    """``facts()``'s other parts cut to what suggest reads."""
    f: dict[str, Any] = {"history": [_clip(e, 200) for e in (hist or [])[:8]]}
    if git:
        f["git"] = {
            "commits": [{"sha": c.get("sha"), "subject": _clip(c.get("subject"), 120)} for c in (git.get("commits") or [])[:5]],
            "files": (git.get("files") or [])[:6],
        }
    if failed:
        f["failed_approaches"] = _clip(failed[:5])
    if isinstance(mr_live, dict):
        jobs = [j for j in mr_live.get("jobs") or [] if isinstance(j, dict) and j.get("status") != "success"]
        f["mr_live"] = {
            **{k: mr_live[k] for k in ("pipeline", "unresolved", "conflicts", "approved_by", "error") if k in mr_live},
            "jobs": jobs[:12],
            "jobs_passed": sum(1 for j in mr_live.get("jobs") or [] if isinstance(j, dict) and j.get("status") == "success"),
        }
    if isinstance(verify, dict):
        f["verify"] = {k: _clip(verify[k]) for k in SUGGEST_VERIFY if k in verify}
    return f


def suggest_facts(p: dict[str, Any], detail: dict[str, Any] | None = None, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """``facts()`` for suggest, built on the puck already in hand."""
    import greenlight  # noqa: PLC0415

    name, mr = p["name"], p.get("mr") or {}
    failed = _failed_approaches(name, detail)
    mr_fn = resolve("mr_facts", mr_facts, source=source)
    hist_fn = resolve("history", history, source=source)
    git_fn = resolve("git_facts", git_facts, source=source)
    want_mr = bool(mr.get("iid") and mr.get("state") == "opened")
    want_verify = bool(mr.get("iid"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_hist = pool.submit(contextvars.copy_context().run, hist_fn, name)
        f_git = pool.submit(contextvars.copy_context().run, git_fn, p["path"])
        f_mr = pool.submit(contextvars.copy_context().run, mr_fn, p["project"], mr["iid"], mr.get("forge") or "gitlab") if want_mr else None
        f_ver = pool.submit(contextvars.copy_context().run, greenlight.verify_status, p["project"], mr["iid"], mr.get("sha")) if want_verify else None
        hist = f_hist.result()
        git = f_git.result()
        mr_live = f_mr.result() if f_mr is not None else None
        verify = f_ver.result() if f_ver is not None else None
    return {"puck": suggest_puck(p), **suggest_extras(hist, git, failed, mr_live, verify)}


def cached_suggest(name: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    return _read_cached_json_file(dash_dir(source=source) / "suggest" / f"{safe(name)}.json") or {}


def _suggest_identity_matches(sg: dict[str, Any], p: dict[str, Any]) -> bool:
    """Reject cached suggestions whose recorded path or project belongs to another workspace."""
    sg_path, p_path = sg.get("path"), p.get("path")
    if sg_path and p_path and not same_path(sg_path, p_path):
        return False
    sg_proj = sg.get("project") or sg.get("repo")
    p_proj = p.get("project") or p.get("repo")
    return not (sg_proj and p_proj and sg_proj != p_proj)


def fresh_suggest(sg: dict[str, Any], p: dict[str, Any]) -> bool:
    """The cached suggestion is complete for this state."""
    if not _suggest_identity_matches(sg, p):
        return False
    key = p.get("suggest_key")
    same = sg.get("key") == key if key and "key" in sg else sg.get("sig") is not None and sg.get("sig") == p.get("sig")
    return (
        same
        and "label" in sg
        and (bool(sg["label"]) or sg.get("ok") is True)
        and (p.get("advice") is not None or "advice" in sg)
    )


def usable_suggest(sg: dict[str, Any], p: dict[str, Any]) -> bool:
    """Both the snapshot and a direct reply must have a current, runnable prompt."""
    if sg.get("path") and p.get("path") and not same_path(sg.get("path"), p.get("path")):
        return False
    prompt = sg.get("prompt")
    return isinstance(prompt, str) and bool(prompt.strip()) and not sg.get("stale") and not sg.get("error") and fresh_suggest(sg, p)


def suggest_key(r: dict[str, Any], att: dict[str, Any] | None = None, adv: Any = None, blk: Any = None) -> str:
    """Hash of the state inputs that determine a workspace's next-step suggestion."""
    import lifestage  # noqa: PLC0415

    nx, mr = (r["next"] if isinstance(r.get("next"), dict) else {}), (r["mr"] if isinstance(r.get("mr"), dict) else {})
    raw_life, att = (r["life"] if isinstance(r.get("life"), dict) else {}), (att if isinstance(att, dict) else {})
    v, life = (mr["verify"] if isinstance(mr.get("verify"), dict) else {}), ({**raw_life, **was} if isinstance(was := raw_life.get("_was"), dict) else raw_life)
    failed = mr.get("pipeline") == "failed"
    jobs = sorted(str(j.get("name")) for j in fj if isinstance(j, dict)) if failed and isinstance(fj := mr.get("failed_jobs"), list) else ([] if failed else None)
    return hashlib.sha1(
        json.dumps(
            [
                r.get("project") or r.get("repo"),
                r.get("path"),
                nx.get("step"),
                nx.get("owner"),
                "logged out" in (nx.get("action") or ""),
                life.get("at"),
                life.get("by"),
                (lifestage.block_of(r, blk) or {}).get("reason"),
                (r.get("goal") or "").strip(),
                mr.get("iid"),
                mr.get("state"),
                mr.get("draft"),
                failed,
                jobs,
                bool(mr.get("conflicts")),
                bool(mr.get("threads")),
                *([mr.get("sha"), mr.get("target_branch"), mr.get("approvals_required"), mr.get("approvals")] if failed else []),
                mr.get("threads_fingerprint") if mr.get("threads") else None,
                v.get("verdict"),
                v.get("stale"),
                v.get("round"),
                att.get("count", 0),
                bool(att.get("stuck")),
                adv is None,
            ],
            default=str,
        ).encode()
    ).hexdigest()[:12]


def suggestion_fields(
    name: str,
    r: dict[str, Any],
    att: Any,
    adv: Any,
    blk: Any,
    s: str | None = None,
    *,
    frame: Any = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """A card's next step as cached: ``suggestion`` while current, else ``suggestion_stale``."""
    key = suggest_key(r, att, adv, blk)
    if frame is not None and not frame.has_suggestions:
        return {"suggest_key": key, "suggestion": None}
    cached_fn = resolve("cached_suggest", cached_suggest, source=source)
    if frame is None:
        sg = cached_fn(name)
    else:
        if name not in frame.suggestions:
            frame.suggestions[name] = cached_fn(name)
        sg = frame.suggestions[name]
    out: dict[str, Any] = {"suggest_key": key, "suggestion": None}
    target = {"sig": s, "suggest_key": key, "advice": adv, "path": r.get("path"), "project": r.get("project") or r.get("repo")}
    if usable_suggest(sg, target):
        out["suggestion"] = {"label": sg["label"], "prompt": sg["prompt"], "advice": sg.get("advice") or ""}
        return out
    for old in _stale_candidates(name, sg, frame, source=source):
        if not _suggest_identity_matches(old, target):
            continue
        if isinstance(old.get("prompt"), str) and old["prompt"] and (old.get("label") or old.get("ok") is True):
            out["suggestion_stale"] = {"label": old.get("label") or "", "prompt": old["prompt"]}
            break
    return out


def _stale_candidates(name: str, current: dict[str, Any], frame: Any, *, source: DashDataSource | None = None):
    yield current
    previous = frame.previous if frame is not None else {}
    if name not in previous:
        previous[name] = _read_cached_json_file(dash_dir(source=source) / "suggest" / "prev" / f"{safe(name)}.json") or {}
    yield previous[name]


def _clear_suggest_cache(name: str, path: str | None = None, *, source: DashDataSource | None = None) -> None:
    """Move a workspace's cached suggestion to ``suggest/prev/`` so cards show it greyed out."""
    if not name:
        return
    d = dash_dir(source=source)
    files: list[Any] = []
    if path:
        files.append(d / "suggest" / f"{safe(_suggest_cache_id(name, path, shared=True))}.json")
        base_file = d / "suggest" / f"{safe(name)}.json"
        base = _read_cached_json_file(base_file) or {}
        if not base.get("path") or same_path(base.get("path"), path):
            files.append(base_file)
    else:
        sdir = d / "suggest"
        files.append(sdir / f"{safe(name)}.json")
        with contextlib.suppress(OSError):
            files.extend(sdir.glob(f"{safe(name)}@*.json"))
    for f in dict.fromkeys(files):
        with contextlib.suppress(OSError):
            (d / "suggest" / "prev").mkdir(parents=True, exist_ok=True)
            os.replace(f, d / "suggest" / "prev" / f.name)
        with contextlib.suppress(OSError):
            f.unlink(missing_ok=True)


def split_advice(text: str) -> tuple[str, str]:
    """An optional ``Advice: ...`` line ahead of the prompt -> ``(advice, prompt)``."""
    head, _, rest = text.strip().partition("\n")
    if re.match(r"\W*advice:", head, re.I) and rest.strip():
        return re.sub(r"^\W*advice:\W*", "", head, flags=re.I).strip().rstrip("*").strip(), rest.strip()
    return "", text


def split_label(text: str) -> tuple[str, str]:
    """``suggest``'s reply: a 1-4 word label line, then the prompt."""
    head, _, rest = text.strip().partition("\n")
    if not rest.strip():
        return "", head.strip().strip('"')
    return " ".join(head.strip().strip('"*').split()[:4]).rstrip("."), rest.strip().strip('"')


def validate(layout: dict[str, Any]) -> dict[str, Any]:
    """Keep only allowed widgets with dict props, at most 3 tiles and 1 wide panel."""

    def ok(w: Any, allowed: Any) -> bool:
        return isinstance(w, dict) and w.get("widget") in allowed and isinstance(w.get("props"), dict)

    def card(w: dict[str, Any]) -> dict[str, Any]:
        return {"widget": w["widget"], "title": str(w.get("title") or "")[:40], "props": w["props"]}

    tiles = [card(t) for t in layout.get("tiles") or [] if ok(t, TILES)][:3]
    wide = layout.get("wide")
    raw_puck = layout.get("puck")
    puck = raw_puck if isinstance(raw_puck, dict) and ok(raw_puck, CATALOG) and CATALOG[raw_puck["widget"]][1].startswith("P ") else None
    return {
        "puck": {"widget": puck["widget"], "props": puck["props"]} if puck is not None else None,
        "tiles": tiles,
        "wide": card(wide) if isinstance(wide, dict) and ok(wide, WIDE) else None,
    }


def sig_parts(p: dict[str, Any]) -> list[Any]:
    mr = p["mr"] if isinstance(p.get("mr"), dict) else {}
    v = mr["verify"] if isinstance(mr.get("verify"), dict) else {}
    att = p["attempts"] if isinstance(p.get("attempts"), dict) else {}
    return [
        p["state"],
        p["step"],
        p["owner"],
        p["agent"]["state"],
        mr.get("state"),
        v.get("verdict"),
        v.get("stale"),
        v.get("round"),
        att.get("count", 0),
        bool(att.get("stuck")),
    ]


def _digest(parts: list[Any]) -> str:
    return hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:12]


def sig(p: dict[str, Any], *, source: DashDataSource | None = None) -> str:
    return _digest(resolve("sig_parts", sig_parts, source=source)(p))


def page_parts(p: dict[str, Any], *, source: DashDataSource | None = None) -> list[Any]:
    parts = resolve("sig_parts", sig_parts, source=source)(p)
    return [parts[i] for i in _PAGE_OF_SIG]


def page_key(p: dict[str, Any], *, source: DashDataSource | None = None) -> str:
    """The cached layout's key: a hash of ``page_parts`` (``PAGE_FIELDS``)."""
    return _digest(page_parts(p, source=source))


def page_sigs(p: dict[str, Any], *, source: DashDataSource | None = None) -> tuple[str, list[Any], str]:
    """``(page_key, page_parts, sig)`` of puck ``p``, from one ``sig_parts()``."""
    whole = resolve("sig_parts", sig_parts, source=source)(p)
    parts = [whole[i] for i in _PAGE_OF_SIG]
    return _digest(parts), parts, _digest(whole)


def cached_page(name: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    return _read_cached_json_file(dash_dir(source=source) / "pages" / f"{safe(name)}.json") or {}


def _cached_parts(cached: dict[str, Any]) -> list[Any] | None:
    old = cached.get("parts")
    if not isinstance(old, list):
        return None
    if "key" in cached:
        return old if len(old) == len(PAGE_FIELDS) else None
    return [old[i] for i in _PAGE_OF_SIG] if len(old) == len(SIG_FIELDS) else None


def _legacy_hit(cached: dict[str, Any], parts: list[Any], whole: str | None) -> bool:
    old = _cached_parts(cached)
    return old == parts if old is not None else whole is not None and cached.get("sig") == whole


def page_change(
    cached: dict[str, Any],
    key: str,
    parts: list[Any],
    fresh: bool = False,
    whole: str | None = None,
) -> tuple[str, str | None]:
    """Why ``page()`` would design again, as ``(op, changed)``."""
    if not fresh and cached.get("v") == PAGE_V and (cached.get("key") == key if "key" in cached else _legacy_hit(cached, parts, whole)):
        return "hit", None
    if not isinstance(cached.get("layout"), dict):
        return "miss", "none"
    if fresh:
        return "stale", "fresh"
    if cached.get("v") != PAGE_V:
        return "stale", "v"
    old = _cached_parts(cached)
    if old is None:
        return "stale", "unknown"
    return "stale", "+".join(k for k, a, b in zip(PAGE_FIELDS, old, parts, strict=True) if a != b) or "unknown"


@contextlib.contextmanager
def _page_lock(name: str, wait: float | None = None, *, source: DashDataSource | None = None):
    """Single flight per workspace so two designers never run concurrently for the same workspace."""
    path = dash_dir(source=source) / "pages" / f"{safe(name)}.lock"
    lock_wait = resolve("PAGE_LOCK_WAIT", PAGE_LOCK_WAIT, source=source) if wait is None else wait
    end = time.monotonic() + lock_wait
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a")
    except OSError:
        yield True
        return
    with fh:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.25)
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _hold_signal(signum: int, frame: Any) -> None:
    """``_outlive_cancel``'s handler: drops the signal."""


@contextlib.contextmanager
def _outlive_cancel():
    """The design and its cache write outlive the app cancelling this RPC."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {n: signal.signal(n, _hold_signal) for n in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for n, h in old.items():
            signal.signal(n, h)


def _redesign(
    slot: str,
    f: dict[str, Any],
    at: float,
    fresh: bool,
    sp: dict[str, Any],
    designer: dict[str, Any],
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    key, parts, whole = page_sigs(f["puck"], source=source)
    lock_fn = resolve("_page_lock", _page_lock, source=source)
    cached_fn = resolve("cached_page", cached_page, source=source)
    design_fn = resolve("design", design, source=source)
    t = time.monotonic()
    with lock_fn(slot) as held:
        sp["lock_secs"] = time.monotonic() - t
        cached = cached_fn(slot)
        if not held:
            sp["result"] = "busy"
            return cached | {"stale": True}
        newer = isinstance(cached.get("at"), int | float) and cached["at"] > at and isinstance(cached.get("layout"), dict)
        if not fresh and (newer or page_change(cached, key, parts, whole=whole)[0] == "hit"):
            sp["result"] = "shared"
            return cached
        t = time.monotonic()
        try:
            with _outlive_cancel():
                cached = {
                    "v": PAGE_V,
                    "key": key,
                    "parts": parts,
                    "at": at,
                    "designed": int(time.time()),
                    "layout": design_fn(f, **designer),
                }
                _write_json(dash_dir(source=source) / "pages" / f"{safe(slot)}.json", cached)
        except Exception as e:
            sp["result"] = "failed"
            cached = cached | {"error": f"designer failed: {str(e)[:200]}"}
        sp["design_secs"] = time.monotonic() - t
    return cached


def page(
    name: str,
    fresh: bool = False,
    quick: bool = False,
    *,
    path: str | None = None,
    source: DashDataSource | None = None,
    **designer: Any,
) -> dict[str, Any]:
    """``facts`` + the page's layout, designed again when its ``page_key`` or ``PAGE_V`` moved."""
    import diag  # noqa: PLC0415

    with bind_source(source), diag.span("page", ws_h=diag.h(name)) as sp:
        facts_fn = resolve("facts", facts, source=source)
        cached_fn = resolve("cached_page", cached_page, source=source)
        t, at = time.monotonic(), time.time()
        if facts_fn is facts:
            f = facts(name, path=path, quick=quick, source=source)
        else:
            f = facts_fn(name, path=path) if path else facts_fn(name)
        slot = f["puck"].get("page_id") or name
        sp["facts_secs"] = time.monotonic() - t
        cached = cached_fn(slot)
        key, parts, whole = page_sigs(f["puck"], source=source)
        sp["op"], sp["changed"] = page_change(cached, key, parts, fresh, whole=whole)
        stale = sp["op"] != "hit" and quick
        if stale:
            sp["result"] = "deferred"
        elif sp["op"] != "hit":
            cached = _redesign(slot, f, at, fresh, sp, designer, source=source)
        out = {"name": name, "facts": f, **{k: v for k, v in cached.items() if k not in ("parts", "at")}}
        return (out | {"stale": True}) if stale else out
