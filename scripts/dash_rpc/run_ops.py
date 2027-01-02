"""Workspace agent launch (``run``, ``run_fresh``), ``park``, and stage-attempt RPCs."""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import Any

from dash_rpc.page_design import _clear_suggest_cache
from dash_rpc.source import DashDataSource, _scanned_row_for, resolve, same_path
from orch.briefs import with_test_rig_safety
from prompt_store import KINDS, PUSH_RULE, filled_prompt, launch_flags, moves, prompt_agent


def _default_live_agents() -> dict[str, Any]:
    from dash_rpc.snapshot import live_agents  # noqa: PLC0415

    return live_agents()


def _default_launch_chain(*args: Any, **kwargs: Any) -> Any:
    from dash_rpc.trees import _launch_chain  # noqa: PLC0415

    return _launch_chain(*args, **kwargs)


def _default_launch_with_login(*args: Any, **kwargs: Any) -> Any:
    from dash_rpc.trees import _launch_with_login  # noqa: PLC0415

    return _launch_with_login(*args, **kwargs)


def park(
    name: str,
    on: bool,
    worktree_id: str | None = None,
    *,
    path: str | None = None,
    expected: dict[str, Any] | None = None,
    why: str = "from the dashboard dock",
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import parking  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    live_fn = resolve("live_agents", _default_live_agents, source=source)
    with ws_state.lock() if expected is not None else contextlib.nullcontext():
        live = live_fn()
        matches = [
            w
            for w, _ in live.values()
            if (
                w["worktreeId"] == worktree_id
                if worktree_id
                else w["displayName"] == name and (not path or same_path(w.get("path"), path))
            )
        ]
        if len(matches) > 1:
            return {"error": f"ambiguous workspace {name!r}: pass --path"}
        w = matches[0] if matches else None
        if not w:
            import peers  # noqa: PLC0415

            return {"error": f"no workspace {name}{peers.hint(name)}"}
        if not on and not greenlight.PARKED_RE.search(w.get("comment") or ""):
            return {"error": f"{name} has no (parked) in its goal: nothing to unpark (one greenlight parked while it waits comes back by itself)"}
        goal = " ".join(greenlight.PARKED_RE.sub("", w.get("comment") or "").split())
        goal = f"{goal} (parked)".strip() if on else goal
        if expected is not None:
            import asks  # noqa: PLC0415

            if greenlight._branch_name(w) != greenlight._branch_name(expected):
                raise asks.StaleAnswer("its live branch changed since you were asked")
            asks._still_current(expected)
            if (w.get("comment") or "").strip() != (expected.get("goal") or "").strip():
                raise asks.StaleAnswer("its live goal changed since you were asked")
        with parking.changing(w["worktreeId"], w.get("comment"), goal, again=on, live=live):
            greenlight.orca("worktree", "set", "--worktree", f"id:{w['worktreeId']}", "--comment", goal)
    if on and w.get("path"):
        if cur := fullsend.member(w["path"], wid=w.get("worktreeId")):
            fullsend.remove_if_same(w["path"], cur, withdrawn=True)
    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    with hf.open("a") as h:
        h.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {'parked' if on else 'unparked'} {why}\n")
    return {"ok": True, "goal": goal}


def _saved_prompt(
    row: dict[str, Any],
    name: str,
    kind: str,
    extra: str,
    unattended: bool = False,
    *,
    source: DashDataSource | None = None,
) -> tuple[str, str | None]:
    import fullsend  # noqa: PLC0415

    mr = row.get("mr") or {}
    if kind not in KINDS:
        return "", f"--saved needs --kind {'|'.join(KINDS)}"
    if mr.get("state") != "opened" or not row.get("project"):
        return "", f"no saved {kind} prompt to fill: {name} has no open MR in the last scan"
    if kind == "verify" and isinstance(v := mr.get("verify"), dict) and v.get("phase") == "fix":
        return "", "the verifier's defects go back to the builder: dispatch the fix, not another verifier"
    if kind == "conflicts" and (row.get("next") or {}).get("cascade"):
        return "", f"{name} is a stack cascade: dispatch next.action's own rebase brief, not the conflicts prompt"
    if kind in ("ci", "conflicts", "threads") and fullsend.is_member(row):
        unattended = True
    if unattended:
        import orchestrate  # noqa: PLC0415

        moves_fn = resolve("moves", moves, source=source)
        m = next((m for m in moves_fn(row, full_send=fullsend.is_member(row)) if m["kind"] == kind), None)
        if not m:
            return "", f"no {kind} move on {name} now: an unattended dispatch sends only the card's own"
        if fullsend.is_member(row) and kind in ("ci", "conflicts", "threads"):
            if kind == "ci" and (hold := orchestrate.ci_intel.saved_hold(row)):
                return "", hold["why"]
            if not m.get("auto") or orchestrate.held(row) or row.get("_stale_forge"):
                return "", "Full send cannot authorize this fix right now. Refresh the workspace and check its holds."
        text = orchestrate._fix_prompt(row, m)
    else:
        text = filled_prompt(row, kind)[0]
    return "\n\n".join(x for x in (text, extra) if x), None


def _attempt_step(row: dict[str, Any], kind: str, saved: bool) -> str | None:
    step = (row.get("next") or {}).get("step")
    if step and saved:
        import orchestrate  # noqa: PLC0415

        return step if orchestrate.FIX_KIND.get(step, step) == kind else None
    return step


def verify_sig(row: dict[str, Any], kind: str, step: str) -> str:
    import ws_state  # noqa: PLC0415

    if kind == "verify" and step == "verified":
        import orchestrate  # noqa: PLC0415

        row = orchestrate.as_fresh_verifier(row)
    return ws_state.attempt_sig(row)


def _saved_fix_peers() -> list[dict[str, Any]] | None:
    """Validated peer rows from ``last.json``, [] when no scan exists, or None when ``last.json`` is damaged."""
    import greenlight  # noqa: PLC0415

    p = greenlight.STATE / "last.json"
    try:
        snap = json.loads(p.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    rows = snap.get("rows") if isinstance(snap, dict) else None
    if not isinstance(rows, list):
        return None
    for r in rows:
        nxt = r.get("next") if isinstance(r, dict) else None
        if (
            not isinstance(r, dict)
            or not (isinstance(r.get("id"), str) and r["id"])
            or not isinstance(r.get("mr"), dict | None)
            or not isinstance(r.get("card"), str | None)
            or (nxt is not None and not (isinstance(nxt, dict) and isinstance(nxt.get("step"), str)))
        ):
            return None
    return rows


def _check_saved_fix(row: dict[str, Any], w: dict[str, Any]) -> str:
    import fullsend  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    if (
        orchestrate.branch_changed(row, w)
        or orchestrate.link_changed(row, w)
        or (w.get("comment") or "").strip() != (row.get("comment") or "").strip()
    ):
        return "Workspace changed since the last scan. Refresh before starting a fix."
    mr = row.get("mr") or {}
    if not mr.get("sha") or not mr.get("iid") or mr.get("role") != "author":
        return "Refresh the author request before starting a Full send fix."
    if fullsend.relation(row) in ("dirty", "diverged", "rebase", "merging", "unknown"):
        return "Inspect local work before starting a Full send fix."
    if row.get("card") and orchestrate.parked(row, {}, ws_state.decision_records()):
        return "Answer the pending decision before starting a Full send fix."
    if orchestrate.target_unconfirmed(row):
        return "Confirm the request's new target branch before starting a Full send fix."
    peers = _saved_fix_peers()
    if peers is None:
        return "Could not confirm peer workspaces. Refresh before starting a fix."
    try:
        peer_left = orchestrate.peer_left_push(row, peers)
    except (AttributeError, KeyError, TypeError, ValueError):
        return "Could not confirm peer workspaces. Refresh before starting a fix."
    if peer_left:
        return "Another workspace has your decision about this request. Answer it there first."
    try:
        if orchestrate.current_mr_state(row) != orchestrate.scanned_mr_state(row):
            return "The request changed. Refresh before starting a fix."
    except (RuntimeError, OSError, ValueError, KeyError):
        return "Could not confirm the current request. Refresh before starting a fix."
    return ""


def _run_trust_result(w: dict[str, Any], name: str, agent: str, result: dict[str, Any]) -> dict[str, Any]:
    """Build the trust-prompt response for ``dash.run`` and surface if launch didn't already."""
    import ade_basement  # noqa: PLC0415
    import greenlight  # noqa: PLC0415

    ask = result.get("asking") if isinstance(result.get("asking"), dict) else {}
    term = result.get("terminal") if isinstance(result.get("terminal"), dict) else None
    if f"@trust:{w['worktreeId']}" not in greenlight.pinged():
        ade_basement.surface_trust_prompt(
            w.get("path") or w["worktreeId"],
            agent,
            ask,
            session=term.get("session") if term else None,
            name=name,
            wid=w["worktreeId"],
        )
    out: dict[str, Any] = {
        "ok": False,
        "status": result.get("status") or ade_basement.TRUST_STATUS,
        "waiting": "trust",
        "agent": agent,
    }
    if ask:
        out["asking"] = ask
    if term:
        out["terminal"] = term
    return out


BUSY_WORKING_ERR = "an agent in this worktree is still working (the view may be stale); wait for it to finish"
BUSY_SETTLING_ERR = "an agent in this worktree just finished a turn and is still settling; wait a moment and refresh before launching another"
BUSY_PANE_ERRORS = frozenset({BUSY_WORKING_ERR, BUSY_SETTLING_ERR})


def _active_pane_error(w: dict[str, Any], ag: dict[str, Any] | None = None, *, now_ms: int | None = None) -> str:
    """Return a user-facing error if ANY pane in worktree ``w`` is working, waiting, or settling."""
    import ade_basement  # noqa: PLC0415

    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    grace_ms = ade_basement.RUN_IDLE_GRACE_MS
    agents = [a for a in (w.get("agents") or ()) if isinstance(a, dict)]
    if isinstance(ag, dict) and ag and all(a is not ag for a in agents):
        agents.append(ag)
    if any(a.get("state") == "working" or a.get("settling") for a in agents):
        return BUSY_WORKING_ERR
    if any(a.get("state") == "waiting" for a in agents):
        return "an agent in this worktree is waiting on an answer; answer it in its workspace or the chat"
    for a in agents:
        recent = a.get("recentActiveAt")
        if type(recent) is int and 0 <= now_ms - recent < grace_ms:
            return BUSY_SETTLING_ERR
    run_starts = ade_basement._load_run_starts()
    if run_starts:
        for a in agents:
            sess, handle = a.get("session"), a.get("handle")
            if sess and handle and ade_basement._recent_active_at(f"{sess}:{handle}", run_starts, now_ms) is not None:
                return BUSY_SETTLING_ERR
    return ""


def _prepare_run(
    name: str,
    prompt: str,
    worktree_id: str | None,
    kind: str,
    saved: bool,
    unattended: bool,
    path: str | None = None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """Validate live worktree/agent state and build the launch context for ``run()``."""
    import fullsend  # noqa: PLC0415

    live_fn = resolve("live_agents", _default_live_agents, source=source)
    pane_err_fn = resolve("_active_pane_error", _active_pane_error, source=source)
    scan_row_fn = resolve("_scanned_row_for", _scanned_row_for, source=source)
    saved_fn = resolve("_saved_prompt", _saved_prompt, source=source)
    live = live_fn()
    w, ag = next(
        (
            (w, ag)
            for w, ag in live.values()
            if (w["worktreeId"] == worktree_id if worktree_id else w["displayName"] == name and (not path or w.get("path") == path))
        ),
        (None, None),
    )
    if not w:
        import peers  # noqa: PLC0415

        return {"error": f"no workspace {name}{peers.hint(worktree_id or name)}"}
    if err := pane_err_fn(w, ag):
        return {"error": err, **({"busy": True} if err in BUSY_PANE_ERRORS else {})}
    row = scan_row_fn(worktree_id=w["worktreeId"])
    if row.get("rebase") or (not w.get("branch") and fullsend.interrupted(w.get("path"), w["worktreeId"])):
        return {"error": "Resolve the interrupted rebase before launching another agent."}
    generation = fullsend.generation(row) if saved and kind in ("ci", "conflicts", "threads") else ""
    push_rule = PUSH_RULE
    if generation:
        import orchestrate  # noqa: PLC0415

        if error := _check_saved_fix(row, w):
            return {"error": error}
        push_rule = orchestrate._pin_push(row, PUSH_RULE)
    if saved:
        prompt, err = saved_fn(row, name, kind, prompt, unattended)
        if err:
            return {"error": err}
        if generation:
            import orchestrate  # noqa: PLC0415

            prompt += orchestrate._lost_question(row, any_state=True)
    mr_state = str(((row or {}).get("mr") or {}).get("state") or "").strip().lower()
    if mr_state in ("merged", "closed") and kind != "recovery":
        return {"error": f"MR is already {mr_state}; discard or branch off local work before launching another agent"}
    return {"w": w, "row": row, "prompt": prompt, "push_rule": push_rule, "generation": generation}


def _record_run_launch(
    w: dict[str, Any],
    row: dict[str, Any],
    name: str,
    prompt: str,
    kind: str,
    source: str,
    saved: bool,
    card_key: str,
    agent: str,
    result: Any,
    sub: str | None,
    *,
    data_source: DashDataSource | None = None,
) -> dict[str, Any]:
    import greenlight  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    if step := _attempt_step(row, kind, saved):
        mr_row = row.get("mr") or {}
        ws_state.record_attempt(
            card_key,
            step=step,
            sig=verify_sig(row, kind, step),
            agent=agent,
            source=source,
            kind=kind,
            sha=mr_row.get("sha") or "",
            mr_iid=mr_row.get("iid"),
            subscription=sub,
        )
    elif kind in ws_state.BUILD_KINDS and (row.get("next") or {}).get("step") == "verified":
        ws_state.record_activity(
            card_key,
            ws_state.started_line(kind, agent, source, sub),
            kind="attempt",
            step="verified",
            sha=(row.get("mr") or {}).get("sha") or "",
            agent=agent,
            role="build",
            subscription=sub,
        )
    resolve("_clear_suggest_cache", _clear_suggest_cache, source=data_source)(name, w.get("path") or row.get("path"))
    trust_wait = isinstance(result, dict) and result.get("waiting") == "trust"
    mr = f"{row['mr'].get('ref') or '!' + str(row['mr']['iid'])} " if row.get("mr") else ""
    hf = greenlight.history_file(name)
    hf.parent.mkdir(parents=True, exist_ok=True)
    suffix = f" ({result.get('status') or 'sent, waiting on a trust prompt'})" if trust_wait else ""
    with hf.open("a") as h:
        h.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {mr}console → launched {agent}{suffix}: {' '.join(prompt.split())[:300]}\n")
    if trust_wait:
        return _run_trust_result(w, name, agent, result)
    return {"ok": True, "agent": agent}


def run(
    name: str,
    prompt: str,
    worktree_id: str | None = None,
    kind: str = "",
    source: str = "center",
    saved: bool = False,
    unattended: bool = False,
    path: str | None = None,
    *,
    data_source: DashDataSource | None = None,
) -> dict[str, Any]:
    """Launch an agent in the workspace with ``prompt``."""
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    prep = _prepare_run(name, prompt, worktree_id, kind, saved, unattended, path=path, source=data_source)
    if prep.get("error"):
        return prep
    w, row, prompt, push_rule, generation = prep["w"], prep["row"], prep["prompt"], prep["push_rule"], prep["generation"]
    card_key = row.get("card") or name
    if row and "Prior attempt failed" not in prompt and (not saved or _attempt_step(row, kind, saved)):
        card = ws_state.load(card_key)
        if note := ws_state.retry_context(card, ws_state.stage_attempts(card, row, check_local=True, live_agents=w.get("agents"))):
            prompt = f"{prompt}\n\n{note}"
    pick = (
        fullsend.route()
        if (saved and kind != "verify" or source == "ask") and fullsend.is_member(row)
        else prompt_agent(row["project"].rsplit("/", 1)[-1], kind, row["project"])
        if kind in KINDS and row.get("project")
        else None
    )
    rest, scan_pick = greenlight.CONFIG["agents"], (row.get("next") or {}).get("agent")
    builder = None
    if kind == "verify":
        import orchestrate  # noqa: PLC0415

        card = ws_state.load(card_key)
        rest, scan_pick = orchestrate.verifier_order(row, card, rest), None
        builder = harness.canonical(
            orchestrate.last_builder(orchestrate.as_fresh_verifier(row), card, {*harness.H, *greenlight.CONFIG["agents"]})
        )
    agent = (pick or (None,))[0] or scan_pick or rest[0]
    live_fn = resolve("live_agents", _default_live_agents, source=data_source)
    pane_err_fn = resolve("_active_pane_error", _active_pane_error, source=data_source)

    def launch(engine: str, model: Any, effort: Any, *, retry: bool, subscription: str | None = None) -> Any:
        if generation and fullsend.generation(row) != generation:
            raise RuntimeError("Full send assignment changed before launch")
        if retry:
            fresh, active = next(((item, worker) for item, worker in live_fn().values() if item["worktreeId"] == w["worktreeId"]), (None, None))
            if (
                not fresh
                or any(fresh.get(k) != w.get(k) for k in ("branch", "comment", "linkedPR", "linkedGitLabMR"))
                or bool(pane_err_fn(fresh, active))
            ):
                raise RuntimeError("The workspace changed before the fallback could start")
        return greenlight.orca(
            "agent", "launch", "--agent", engine, "--worktree", f"id:{w['worktreeId']}",
            "--prompt", with_test_rig_safety(prompt + push_rule), *launch_flags((engine, model, effort)),
            *(["--subscription", subscription] if subscription else []),
        )

    launch_fn = resolve("_launch_with_login", _default_launch_with_login, source=data_source)
    a, result, sub = launch_fn(
        launch, agent, pick,
        fallback_order=rest if kind == "verify" else None,
        defer_agent=builder,
        verifier=row if kind == "verify" else None,
        local=greenlight.is_local(w),
    )
    if a is None:
        return result
    return _record_run_launch(w, row, name, prompt, kind, source, saved, card_key, a, result, sub, data_source=data_source)


def fresh_order(row: dict[str, Any], card: dict[str, Any], avoid: str | None) -> tuple[list[str], str | None]:
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    import orchestrate  # noqa: PLC0415

    agents = greenlight.CONFIG["agents"]
    if not orchestrate.fresh_verifier(row):
        canon = list(dict.fromkeys(c for a in agents if (c := harness.canonical(a))))
        return sorted(canon, key=lambda a: a == avoid), None
    builder = harness.canonical(orchestrate.last_builder(orchestrate.as_fresh_verifier(row), card, {*harness.H, *agents})) or ""
    return sorted(orchestrate.verifier_order(row, card, agents), key=lambda a: (a == builder, a == avoid)), builder


def fresh_candidate(row: dict[str, Any], card: dict[str, Any], avoid: str | None) -> str | None:
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    import subscriptions  # noqa: PLC0415

    order, builder = fresh_order(row, card, avoid)
    if not order:
        return None
    chain = _default_launch_chain(order[0], None, order, builder or avoid, row if builder is not None else None)
    ready, _ = harness.subscription_eligible(chain, local=greenlight.is_local(row))
    return subscriptions.split(ready[0][0])[0] if ready else None


def _record_fresh_launch(
    w: dict[str, Any],
    row: dict[str, Any],
    name: str,
    prompt: str,
    avoid: str | None,
    a: str,
    result: Any,
    sub: str | None,
    *,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    import diag  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    mr = row.get("mr") or {}
    try:
        ws_state.record_attempt(
            row.get("card") or name,
            step=(row.get("next") or {}).get("step"),
            sig=ws_state.attempt_sig(row),
            agent=a,
            source="ask",
            sha=mr.get("sha") or "",
            mr_iid=mr.get("iid"),
            subscription=sub,
        )
    except Exception as e:  # noqa: BLE001
        diag.event("guard", guard="loop", did="unrecorded", err=type(e).__name__)
    resolve("_clear_suggest_cache", _clear_suggest_cache, source=source)(name, w.get("path") or row.get("path"))
    trust_wait = isinstance(result, dict) and result.get("waiting") == "trust"
    hf = greenlight.history_file(name)
    with contextlib.suppress(OSError):
        hf.parent.mkdir(parents=True, exist_ok=True)
        with hf.open("a") as h:
            ref = f"{mr.get('ref') or '!' + str(mr['iid'])} " if mr.get("iid") else ""
            not_avoid = f" (not {avoid})" if avoid and harness.canonical(a) != avoid else ""
            wait_s = " (waiting on a trust prompt)" if trust_wait else ""
            h.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {ref}loop breaker → launched {a}{not_avoid}{wait_s}: {' '.join(prompt.split())[:300]}\n")
    if trust_wait:
        return _run_trust_result(w, name, a, result)
    return {"ok": True, "agent": a}


def run_fresh(
    name: str,
    prompt: str,
    worktree_id: str,
    avoid_agent: str | None,
    *,
    expected: dict[str, Any] | None = None,
    source: DashDataSource | None = None,
) -> dict[str, Any]:
    """The loop breaker's "Try another harness or model" answer."""
    import asks  # noqa: PLC0415
    import fullsend  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import harness  # noqa: PLC0415
    import ws_state  # noqa: PLC0415

    live_fn = resolve("live_agents", _default_live_agents, source=source)
    pane_err_fn = resolve("_active_pane_error", _active_pane_error, source=source)
    scan_row_fn = resolve("_scanned_row_for", _scanned_row_for, source=source)
    w, ag = next(((w, ag) for w, ag in live_fn().values() if w["worktreeId"] == worktree_id), (None, None))
    if not w:
        return {"error": f"no workspace {name}"}
    if err := pane_err_fn(w, ag):
        return {"error": err}
    row = scan_row_fn(worktree_id=worktree_id)
    if expected is not None and row.get("rebase"):
        raise asks.StaleAnswer("a rebase is in progress")
    if row.get("rebase") or (not w.get("branch") and fullsend.interrupted(w.get("path"), worktree_id)):
        return {"error": "Resolve the interrupted rebase before launching another agent."}
    avoid = harness.canonical(avoid_agent)
    order, builder = fresh_order(row, ws_state.load(row.get("card") or name), avoid)
    if not order:
        return {"error": "No agents configured"}
    verifier = row if builder is not None else None

    def launch(engine: str, model: Any, effort: Any, *, retry: bool, subscription: str | None = None) -> Any:
        with ws_state.lock():
            fresh, active = next(((item, worker) for item, worker in live_fn().values() if item["worktreeId"] == worktree_id), (None, None))
            if fresh and expected is not None:
                if greenlight._branch_name(fresh) != greenlight._branch_name(expected):
                    raise asks.StaleAnswer("its live branch changed since you were asked")
                scanned = expected.get("comment", expected.get("goal"))
                if (fresh.get("comment") or "").strip() != (scanned or "").strip():
                    raise asks.StaleAnswer("its live goal changed since you were asked")
            if (
                not fresh
                or any(fresh.get(k) != w.get(k) for k in ("branch", "comment", "linkedPR", "linkedGitLabMR"))
                or bool(pane_err_fn(fresh, active))
            ):
                raise RuntimeError("The workspace changed before the fallback could start" if retry else "The workspace changed before launch")
            current = asks._still_current(expected if expected is not None else row)
            action = (current.get("next") or {}).get("action") or "move the workspace past this step"
            return greenlight.orca(
                "agent", "launch", "--agent", engine, "--worktree", f"id:{worktree_id}",
                "--prompt", with_test_rig_safety(prompt + f"\n\nNext step: {action}" + PUSH_RULE), *launch_flags((engine, model, effort)),
                *(["--subscription", subscription] if subscription else []),
            )

    launch_fn = resolve("_launch_with_login", _default_launch_with_login, source=source)
    a, result, sub = launch_fn(
        launch, order[0], None, fallback_order=order, defer_agent=builder or avoid, verifier=verifier, local=greenlight.is_local(w),
    )
    if a is None:
        return result
    return _record_fresh_launch(w, row, name, prompt, avoid, a, result, sub, source=source)


def tree_attempt(path: str, raw: str = "", *, source: DashDataSource | None = None) -> dict[str, Any]:
    """Record a Basement or auto-run stage attempt against this worktree's unified ws_state card."""
    import ws_state  # noqa: PLC0415

    try:
        info = json.loads(raw) if raw and raw.strip() else {}
    except ValueError:
        info = {}
    if not isinstance(info, dict):
        info = {}
    row = resolve("_scanned_row_for", _scanned_row_for, source=source)(path=path)
    if not row:
        return {"ok": False, "error": "workspace not in latest scan"}
    step = (row.get("next") or {}).get("step") or ""
    if not step:
        return {"ok": False, "error": "no active stage"}
    mr = row.get("mr") or {}
    card_key = row.get("card") or row["name"]
    c = ws_state.record_attempt(
        card_key,
        step=step,
        sig=verify_sig(row, str(info.get("kind") or ""), step),
        agent=str(info.get("agent") or "agent")[:40],
        source=str(info.get("source") or "basement")[:24],
        kind=str(info.get("kind") or "")[:32],
        sha=mr.get("sha") or "",
        mr_iid=mr.get("iid"),
    )
    resolve("_clear_suggest_cache", _clear_suggest_cache, source=source)(row.get("name"), row.get("path") or path)
    return {"ok": True, "attempts": ws_state.stage_attempts(c, row)}


def tree_reset_attempts(path: str, *, source: DashDataSource | None = None) -> dict[str, Any]:
    """Clear recorded stage attempts for the workspace at ``path``."""
    import ws_state  # noqa: PLC0415

    row = resolve("_scanned_row_for", _scanned_row_for, source=source)(path=path)
    card_key = row.get("card") or row.get("name") or Path(path).name
    ws_state.reset_attempts(card_key, step=(row.get("next") or {}).get("step") or None)
    resolve("_clear_suggest_cache", _clear_suggest_cache, source=source)(row.get("name") or Path(path).name, row.get("path") or path)
    return {"ok": True}
