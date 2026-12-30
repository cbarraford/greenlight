"""Focused unit tests for Cluster A Full Send / orchestrator / conflict_radar fixes."""
import json
from pathlib import Path
from unittest import mock

import conflict_radar as cr
import fullsend
import greenlight
import orchestrate
import pytest
import ws_state


def _row(name, iid=1, step="ci_green", owner="agent", **kw):
    return {
        "id": f"id-{name}",
        "name": name,
        "card": name,
        "path": f"/tmp/{name}",
        "branch": name,
        "forge": "github",
        "project": "octo/app",
        "repo_id": "repo-1",
        "goal": f"Merge #{iid}: {name}",
        "comment": "",
        "linked_mr": iid,
        "agent": {"state": "none", "type": None, "last": ""},
        "life": {"at": kw.pop("at", "2.1")},
        "next": {"step": step, "owner": owner, "action": f"{step} {name}", **kw.pop("nxt", {})},
        "mr": {
            "iid": iid, "ref": f"#{iid}", "title": name, "state": "opened", "role": "author",
            "sha": "abc123", "target_branch": "main", "source_branch": name,
            "pipeline": "success", "conflicts": False, "threads": 0,
            "failed_jobs": [], "todo_threads": [], **kw.pop("mrx", {}),
        },
    } | kw


def _hunk_overlap(sib):
    return {
        "ws": sib, "card": sib, "id": f"id-{sib}", "branch": sib, "mr": "#9",
        "step": "verified", "severity": cr.HUNK, "n_files": 1, "n_hunk_files": 1,
        "files": [{"path": "a.py", "severity": cr.HUNK, "lines": [[10, 12]], "sibling_lines": [[11, 13]], "context": []}],
    }


def _merge_row(name, iid, at="5.1", **kw):
    return _row(name, iid, step="merge", owner="greenlight", at=at,
                nxt={"cmd": ["gh", "pr", "merge", str(iid), "--squash"]}, **kw)


# ---- Fix 1: starvation loop (_review_paused, _steward_plan_guard, _wait_state, _priority_blocked)


def test_review_paused_does_not_block_on_sibling_deferral():
    r = _row("a", 1, step="verified", owner="agent", _deferred="deferred: hunk conflict with sibling b")
    assert not orchestrate._review_paused(r)
    assert orchestrate._review_paused(_row("a", 1, step="verified", owner="me"))
    assert orchestrate._review_paused(_row("a", 1, step="verified", owner="working"))
    assert orchestrate._review_paused(_row("a", 1, step="verified", owner="agent", _watchdog=True))


def test_steward_plan_guard_skips_rereview_on_conflicted_no_conflicts(gl_home):
    r = _row("a", 1, step="no_conflicts", owner="agent", mrx={"conflicts": True, "sha": "sha1"})
    card = ws_state.load("a")
    card["steward"] = True
    card["steward_head"] = "sha1"
    card["steward_target"] = "main"
    card["steward_pending_rereview_sha"] = "sha1"
    assert orchestrate._steward_plan_guard(r, card, records=[]) is None

    # Once conflicts are resolved (or on another step), diff re-review is scheduled as usual.
    r_clean = _row("a", 1, step="no_conflicts", owner="agent", mrx={"conflicts": False, "sha": "sha1"})
    assert orchestrate._steward_plan_guard(r_clean, card, records=[])["do"] == "rereview"


def test_wait_state_never_misclassifies_sibling_or_ci_as_audit():
    deferred = "deferred: hunk conflict with sibling lead (#1) while it is merging."
    r_sib = _row("a", 1, step="verified", owner="agent", _deferred=deferred)
    state, why = orchestrate._wait_state(r_sib, {"do": "skip", "why": deferred})
    assert state == "sibling" and "hunk conflict" in why

    r_ci = _row("a", 1, step="ci_green", owner="ci")
    state_ci, _ = orchestrate._wait_state(r_ci, {"do": "rereview"})
    assert state_ci == "ci"

    # Paused re-review message falls through to the underlying workspace state, not "audit".
    r_me = _row("a", 1, step="verified", owner="me")
    state_me, _ = orchestrate._wait_state(r_me, {"do": "skip", "why": "diff re-review waits for the workspace to resume"})
    assert state_me == "human"


def test_priority_blocked_does_not_starve_on_transient_or_completed_rereview(gl_home):
    r = _row("a", 1, step="verified", owner="agent", mrx={"sha": "sha1"})
    fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])
    gen = fullsend.generation(r)

    # Scheduled rereview wait is transient, not a blocking hold.
    card_sched = ws_state.blank("a") | {
        "full_send_wait": {"state": "audit", "why": "Checking published changes · Awaiting the audit",
                           "sha": "sha1", "step": "verified", "generation": gen},
    }
    assert not orchestrate._priority_blocked(r, card_sched, gen, [], False)

    # Completed rereview for the same SHA must not keep blocking priority.
    card_done = ws_state.blank("a") | {
        "steward_reviewed_sha": "sha1",
        "full_send_wait": {"state": "audit", "why": "Audit blocked · diff re-review awaits a retry",
                           "sha": "sha1", "step": "verified", "generation": gen},
    }
    assert not orchestrate._priority_blocked(r, card_done, gen, [], False)

    # A genuine open audit block still releases priority so siblings aren't stuck behind it.
    card_blocked = ws_state.blank("a") | {
        "rereview_hold": {"sha": "sha1", "target": "main"},
        "full_send_wait": {"state": "audit", "why": "Audit blocked · diff re-review awaits a retry",
                           "sha": "sha1", "step": "verified", "generation": gen},
    }
    assert orchestrate._priority_blocked(r, card_blocked, gen, [], False)

    # Publication audit unavailable / blocked waits must release priority even after steward_reviewed_sha == sha.
    for pub_why in (
        "Publication blocked · Scope audit failed",
        "Publication audit unavailable · Retry after backoff",
        "Publication audit unavailable · Restore access and retry the audit",
    ):
        card_pub = ws_state.blank("a") | {
            "steward_reviewed_sha": "sha1",
            "full_send_wait": {"state": "audit", "why": pub_why,
                               "sha": "sha1", "step": "verified", "generation": gen},
        }
        assert orchestrate._priority_blocked(r, card_pub, gen, [], False), pub_why


def test_rereview_dispatch_fix_respects_sibling_deferral_and_closed_verdict(gl_home, monkeypatch):
    """A failed diff re-review on a deferred sibling must not dispatch a builder over its blocker; closed PRs never escalate."""
    r_def = _row("a", 1, step="verified", owner="agent", _deferred="deferred: hunk conflict with sibling lead")
    dispatched = []
    monkeypatch.setattr(orchestrate, "dispatch", lambda *a, **kw: dispatched.append(a) or ("claude", ""))
    res = orchestrate._rereview_dispatch_fix(r_def, "a", "abc123", "main", "contract failed", [])
    assert res == ["left a: deferred: hunk conflict with sibling lead"]
    assert dispatched == []

    # _act_rereview handles closed=True cleanly without failing closed or pinging the user.
    import audit
    r_open = _row("b", 2, step="verified", owner="agent", path=str(gl_home / "b"))
    monkeypatch.setattr(orchestrate, "local_gate_failure", lambda *a, **kw: None)
    monkeypatch.setattr(audit, "merge_audit", lambda *a, **kw: {"ok": False, "failed": [], "closed": True})
    pings = []
    monkeypatch.setattr(greenlight, "ping", lambda *a, **kw: pings.append(a))
    out = orchestrate._act_rereview(r_open, "b", {"sha": "abc123", "target": "main"})
    assert out == ["left b: already merged or closed"]
    assert not ws_state.load("b").get("rereview_hold")
    assert pings == []


# ---- Fix 2: conflict_radar merge deferral + sibling wakeup


def test_merging_pr_not_deferred_behind_earlier_stage_working_sibling():
    merge_pr = _merge_row("ready-merge", 1, at="5.1", overlaps=[_hunk_overlap("early-wip")])
    for step in ("freeform", "mr_open", "reviewed", "ci_green", "threads"):
        wip = _row("early-wip", 2, step=step, owner="working", at="2.2", overlaps=[_hunk_overlap("ready-merge")])
        d = cr.deferrals([wip, merge_pr])
        assert "id-ready-merge" not in d, f"merge PR should not defer behind {step}/working"

    # Hunk overlaps are advisory/ordering-only and never defer a ready-to-merge PR.
    ver = _row("verifying", 3, step="verified", owner="working", at="4.1", overlaps=[_hunk_overlap("ready-merge")])
    merge_pr["overlaps"] = [_hunk_overlap("verifying")]
    d = cr.deferrals([ver, merge_pr])
    assert "id-ready-merge" not in d


def test_wake_deferred_siblings_on_merge_and_finished_turn(gl_home, tmp_path, monkeypatch):
    """Real microtick queue path: sibling wakes record 'sibling' (bounded by CHAIN_MAX) and _wake_after_microtick avoids ping-pong."""
    import microtick
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    p_lead = tmp_path / "lead"
    p_fs = tmp_path / "sib-fs"
    p_plain = tmp_path / "sib-plain"
    p_unrel = tmp_path / "unrelated"
    for d in (p_lead, p_fs, p_plain, p_unrel):
        d.mkdir()
        (d / ".git").mkdir()

    lead = _merge_row("lead", 1, path=str(p_lead), overlaps=[_hunk_overlap("sib-fs"), _hunk_overlap("sib-plain")])
    sib_fs = _row("sib-fs", 2, step="no_conflicts", owner="agent", path=str(p_fs), overlaps=[_hunk_overlap("lead")])
    sib_plain = _row("sib-plain", 3, step="no_conflicts", owner="agent", path=str(p_plain), overlaps=[_hunk_overlap("lead")])
    unrelated = _row("unrelated", 4, step="no_conflicts", owner="agent", path=str(p_unrel))
    fullsend.set_member(sib_fs["path"], sib_fs["name"], sib_fs["card"], True, wid=sib_fs["id"], branch=sib_fs["branch"])

    woke = orchestrate._wake_deferred_siblings(lead, [lead, sib_fs, sib_plain, unrelated])
    assert woke == ["sib-fs", "sib-plain"]
    entries = {e["path"]: e for e in microtick.entries()}
    assert "recheck" in entries[str(p_fs.resolve())]["reasons"]
    assert "sibling" in entries[str(p_plain.resolve())]["reasons"]
    assert "manual" not in entries[str(p_plain.resolve())]["reasons"]

    # Non-fullsend "sibling" wakes are bounded by microtick.CHAIN_MAX.
    for _ in range(microtick.CHAIN_MAX):
        microtick.enqueue(str(p_plain), reason="sibling")
    assert microtick.enqueue(str(p_plain), reason="sibling") is None

    # Ping-pong guard: two waiting siblings B and C both overlapping working blocker A must NOT wake each other.
    p_a = tmp_path / "blk-a"
    p_b = tmp_path / "wait-b"
    p_c = tmp_path / "wait-c"
    for d in (p_a, p_b, p_c):
        d.mkdir()
        (d / ".git").mkdir()
    a_blk = _row("blk-a", 10, step="verified", owner="working", at="4.1", path=str(p_a),
                 overlaps=[_hunk_overlap("wait-b"), _hunk_overlap("wait-c")])
    b_wait = _row("wait-b", 11, step="verified", owner="agent", at="4.1", path=str(p_b),
                  _deferred="deferred: hunk conflict with sibling blk-a",
                  overlaps=[_hunk_overlap("blk-a"), _hunk_overlap("wait-c")])
    c_wait = _row("wait-c", 12, step="verified", owner="agent", at="4.1", path=str(p_c),
                  overlaps=[_hunk_overlap("blk-a"), _hunk_overlap("wait-b")])
    for sib in (b_wait, c_wait):
        fullsend.set_member(sib["path"], sib["name"], sib["card"], True, wid=sib["id"], branch=sib["branch"])
        card = ws_state.load(sib["card"])
        card["full_send_wait"] = {"state": "sibling"}
        ws_state.save(card)
    assert orchestrate._wake_after_microtick(str(p_b), False, [b_wait], [a_blk, b_wait, c_wait], [], {}) == []

    # Once blocker A moves to human-held (yielding priority), A's microtick wakes unblocked waiting sibling B.
    a_held = _row("blk-a", 10, step="verified", owner="me", at="4.1", path=str(p_a),
                  overlaps=[_hunk_overlap("wait-b")])
    woke_unblocked = orchestrate._wake_after_microtick(str(p_a), False, [a_held], [a_held, b_wait], [], {})
    assert woke_unblocked == ["wait-b"]


# ---- Fix 3: re-review stop rule in .greenlight/lifecycle.md


def test_greenlight_lifecycle_review_limit_never_asks_for_another_round_or_a_push():
    text = (Path(__file__).resolve().parents[1] / ".greenlight" / "lifecycle.md").read_text()
    step = next(line for line in text.splitlines() if line.startswith("2. `reviewed`"))
    assert "never ask the user for another one" in step
    assert "Never ask whether to push a tested fix" in step
    assert "if the third still confirms one, ask the user" not in step


# ---- Fix 4: duplicate concurrent pings (agent-waiting + @stuck:...:publish)


def test_waiting_publish_suppresses_ahead_duplicate_when_agent_waiting_open(gl_home, monkeypatch):
    r = _row("w", 1, step="reviewed", owner="me",
             agent={"state": "waiting", "type": "claude", "asking": {"kind": "reply", "text": "Start a 3rd review?"}})
    hold = {"do": "skip", "why": "Push the commits made here?", "local_hold": "@stuck:w:publish@abc:ahead",
            "hold": {"status": "ahead", "head": "abc", "tried": 0, "waiting": True, "human": False}}
    monkeypatch.setattr(orchestrate, "_recover_local", lambda *a, **kw: hold)

    # Without an open agent-waiting ping, waiting_publish returns the hold.
    assert orchestrate.waiting_publish(r, ws_state.blank("w")) == hold

    # Once an agent-waiting ping is open for r["id"], ahead publish hold is suppressed.
    greenlight.ping("Agent is waiting: Start a 3rd review?", r["id"], [r["id"]], "agent-waiting")
    assert orchestrate.waiting_publish(r, ws_state.blank("w")) is None

    # A diverged (rewritten) branch still emits its publish hold so rewrite approval works.
    div_hold = {**hold, "hold": {**hold["hold"], "status": "diverged"}}
    monkeypatch.setattr(orchestrate, "_recover_local", lambda *a, **kw: div_hold)
    assert orchestrate.waiting_publish(r, ws_state.blank("w")) == div_hold


# ---- Fix 5: ready step with fresh verifier PASS verdict


def test_ready_step_not_blocked_by_working_agent_when_fresh_verify_pass(gl_home, monkeypatch):
    r = _row("v", 1, step="ready", owner="greenlight",
             agent={"state": "working", "type": "codex", "pane_key": "mc-1:%1", "created": 1_000_000},
             nxt={"cmd": ["gh", "pr", "ready", "1"]},
             mrx={"sha": "head1", "verify": {"verdict": "pass", "sha": "head1", "stale": False, "ts": 2000}})
    fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])

    res, _ = orchestrate._before_nonagent(r, ws_state.blank("v"), r["next"], [])
    assert res is None
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan([r], {}, judge=False)
    assert acts[0]["do"] == "cmd" and acts[0]["cmd"] == ["gh", "pr", "ready", "1"]

    # Open question or unpublished local work is NOT bypassed by the ready pass exception.
    greenlight.remember_ask(r["id"], "Need input")
    res_q, _ = orchestrate._before_nonagent(r, ws_state.blank("v"), r["next"], None)
    assert res_q and res_q["do"] == "skip"
    greenlight._forget_ask(r)
    with mock.patch.object(orchestrate, "_recover_local", return_value={"do": "dispatch", "why": "push"}):
        res_loc, _ = orchestrate._before_nonagent(r, ws_state.blank("v"), r["next"], [])
    assert res_loc == {"do": "skip", "why": "Agent is still working"}

    # Stale, mismatched SHA, or earlier-session verdict still waits for the working agent.
    for mutate_v in (
        {"verdict": "pass", "sha": "oldsha", "stale": False, "ts": 2000},
        {"verdict": "pass", "sha": "head1", "stale": False, "ts": 500},  # predates agent created=1_000_000 ms
    ):
        r_bad = _row("v", 1, step="ready", owner="greenlight",
                     agent={"state": "working", "type": "codex", "pane_key": "mc-1:%1", "created": 1_000_000},
                     nxt={"cmd": ["gh", "pr", "ready", "1"]},
                     mrx={"sha": "head1", "verify": mutate_v})
        res_bad, _ = orchestrate._before_nonagent(r_bad, ws_state.blank("v"), r_bad["next"], [])
        assert res_bad == {"do": "skip", "why": "Agent is still working"}

    # Merge step still waits for a working agent even with an in-session pass verdict.
    r_merge = _merge_row("v", 1,
                         agent={"state": "working", "type": "codex", "pane_key": "mc-1:%1", "created": 1_000_000},
                         mrx={"sha": "head1", "verify": {"verdict": "pass", "sha": "head1", "stale": False, "ts": 2000}})
    res_merge, _ = orchestrate._before_nonagent(r_merge, ws_state.blank("v"), r_merge["next"], [])
    assert res_merge == {"do": "skip", "why": "Agent is still working"}

    # End-to-end execution guard: guard_merge allows `gh pr ready` while the same verifier pane wraps up,
    # while still blocking `gh pr merge` and blocking when screen shows waiting_for_user.
    live_wt = {
        "worktreeId": r["id"], "repoId": "repo-1", "branch": r["branch"], "comment": "",
        "linkedPR": 1, "agents": [{"state": "working", "agentType": "codex", "paneKey": "mc-1:%1"}],
    }
    monkeypatch.setattr(orchestrate, "live_worktree", lambda peer, snapshot=None: live_wt)
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda peer: orchestrate.scanned_mr_state(peer))
    monkeypatch.setattr(orchestrate, "_terminals_for", lambda peer: [{"handle": "%1"}])
    monkeypatch.setattr(greenlight, "screen", lambda peer, terms: {"state": "working", "prob": 0.9, "idle_prompt": False})
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": [live_wt]})
    monkeypatch.setattr(fullsend, "relation", lambda peer: "synchronized")
    cmd, err = orchestrate.guard_merge(r, ["gh", "pr", "ready", "1"], peers=[r])
    assert err is None and cmd == ["gh", "pr", "ready", "1"]

    # Waiting prompt, unreadable screen, or screen error on the same pane blocks ready (fail-closed).
    monkeypatch.setattr(greenlight, "screen", lambda peer, terms: {"state": "waiting_for_user", "prob": 0.95, "idle_prompt": False})
    _, err_wait = orchestrate.guard_merge(r, ["gh", "pr", "ready", "1"], peers=[r])
    assert err_wait and "still working" in err_wait
    monkeypatch.setattr(greenlight, "screen", lambda peer, terms: None)
    _, err_none = orchestrate.guard_merge(r, ["gh", "pr", "ready", "1"], peers=[r])
    assert err_none and "still working" in err_none
    monkeypatch.setattr(greenlight, "screen", lambda peer, terms: (_ for _ in ()).throw(RuntimeError("tmux down")))
    _, err_exc = orchestrate.guard_merge(r, ["gh", "pr", "ready", "1"], peers=[r])
    assert err_exc and "still working" in err_exc

    # Merge still blocks even while verifier is merely wrapping up.
    monkeypatch.setattr(greenlight, "screen", lambda peer, terms: {"state": "working", "prob": 0.9, "idle_prompt": False})
    _, err_m = orchestrate.guard_merge(r_merge, ["gh", "pr", "merge", "1", "--squash"], peers=[r_merge])
    assert err_m and "still working" in err_m


def test_busy_worktree_refusal_is_rejected_without_fallback_or_orphan_pending(gl_home, monkeypatch):
    """ade_basement's busy-worktree RuntimeError is recognized by _launch_rejected (even on timeout/eof paths), stops fallback, and clears pending."""
    err_msg = "agy is already working in /tmp/fix-ask-timeout-eof (%42): no second agent beside it"
    assert orchestrate._launch_rejected(err_msg)

    r = _row("w", 1, step="ci_green", owner="agent")
    card = ws_state.load("w")
    ws_state.save(card)
    calls = []

    def fake_launch(agent, wid, prompt, **kw):
        calls.append(agent)
        raise RuntimeError(err_msg)

    monkeypatch.setattr(orchestrate, "_dispatch_candidates", lambda *a, **kw: ([("agy", "m1"), ("claude", "m2")], ""))
    monkeypatch.setattr(orchestrate, "brief", lambda *a, **kw: "prompt")
    monkeypatch.setattr(orchestrate, "launch", fake_launch)
    agent, err = orchestrate.dispatch(r, card)
    assert agent is None and err.startswith("rejected:") and "already working" in err
    assert calls == ["agy"]  # did NOT fall back to claude

    # _launch_and_record_dispatch clears pending immediately on this refusal.
    s = orchestrate.sig(r)
    live_idle = {"worktreeId": r["id"], "repoId": "repo-1", "branch": r["branch"], "comment": "", "linkedPR": 1, "agents": []}
    monkeypatch.setattr(orchestrate, "live_worktree", lambda peer, snapshot=None: live_idle)
    monkeypatch.setattr(orchestrate, "dispatch", lambda *a, **kw: (None, err))
    monkeypatch.setattr(orchestrate, "log", lambda *a, **kw: None)
    out = orchestrate._launch_and_record_dispatch(
        r, "w", {"sig": s, "do": "dispatch"}, "w", "#1", card, None, "", {}, False, None, False, [], [r],
    )
    assert any("already working" in line for line in out)
    assert not any(d.get("pending") for d in ws_state.load("w")["dispatches"])

    # _rereview_dispatch_fix leaves quietly without failing closed when an agent is already working.
    monkeypatch.setattr(orchestrate, "_rereview_live_ready", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrate, "launch_hold", lambda *a, **kw: None)
    pings = []
    monkeypatch.setattr(greenlight, "ping", lambda *a, **kw: pings.append(a))
    rr_out = orchestrate._rereview_dispatch_fix(r, "w", "abc123", "main", "contract failed", [r])
    assert rr_out == [f"left w: {err}"]
    assert not ws_state.load("w").get("rereview_hold")
    assert not any(d.get("pending") for d in ws_state.load("w")["dispatches"])
    assert pings == []


# ---- Fix 7: clean fast-forward in rebase/ci/threads prompts & independent verifier fallback on quota cap


def test_prompts_allow_clean_fast_forward():
    root = Path(__file__).resolve().parents[1] / "prompts"
    for name in ("conflicts.md", "ci.md", "threads.md"):
        text = (root / name).read_text()
        assert "git merge-base --is-ancestor HEAD {sha}" in text
        assert "git merge --ff-only {sha}" in text
        assert "HEAD has diverged from {sha}" in text


def test_verifier_fallback_picks_independent_model_when_other_harnesses_capped(gl_home, monkeypatch):
    import harness  # noqa: PLC0415

    r = _row("fs-ver", 7, step="verified", owner="agent", at="3.4",
             mrx={"pipeline": "success", "failed_jobs": [], "labels": ["reviewed"]})
    fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])
    monkeypatch.setattr(fullsend, "route", lambda: ("agy", "gemini-4-neon-medium", "medium"))
    monkeypatch.setattr(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude", "codex", "agy"]})
    monkeypatch.setattr(harness, "models", lambda: [
        {"id": "gemini-4-neon-high", "harness": "agy"},
        {"id": "gemini-4-neon-medium", "harness": "agy"},
        {"id": "gemini-4-carbon-high", "harness": "agy"},
    ])

    # When claude/codex are NOT capped, cross-harness order is untouched and agy is not added.
    monkeypatch.setattr(harness, "split_capped", lambda order, now=None: (list(order), []))
    order_open = orchestrate.route_order(r, ws_state.blank("fs-ver"))
    assert order_open == [("claude", None), ("codex", None)]

    # When claude and codex are BOTH quota-capped, route_order appends an independent agy model (not a neon effort variant).
    future = 2_000_000_000

    def fake_split(order, now=None):
        ready = [p for p in order if harness.canonical(p[0]) == "agy"]
        capped = [(p[0], p[1], future) for p in order if harness.canonical(p[0]) != "agy"]
        return ready, capped

    monkeypatch.setattr(harness, "split_capped", fake_split)
    order_capped = orchestrate.route_order(r, ws_state.blank("fs-ver"))
    assert order_capped[-1] == ("agy", "gemini-4-carbon-high")
    assert fullsend.verifier_candidates(r, [order_capped[-1]]) == [("agy", "gemini-4-carbon-high")]
    assert orchestrate.launch_hold(r, ws_state.blank("fs-ver")) is None

    # When agy itself is also capped, verifier_fallback returns None and launch_hold defers.
    monkeypatch.setattr(harness, "split_capped", lambda order, now=None: ([], [(p[0], p[1], future) for p in order]))
    assert fullsend.verifier_fallback(r, [("claude", None), ("codex", None), ("agy", None)]) is None
    assert orchestrate.route_order(r, ws_state.blank("fs-ver")) == [("claude", None), ("codex", None)]
    assert orchestrate.launch_hold(r, ws_state.blank("fs-ver")) is not None


# ---- Post-merge forge state verification (_act_cmd, act_one, _merge_after_ready, tick)


def _fullsend_off_events(home: Path) -> list[dict]:
    diag_file = home / "diag" / "events.jsonl"
    if not diag_file.exists():
        return []
    return [
        ev for line in diag_file.read_text().splitlines() if line
        if (ev := json.loads(line)).get("kind") == "full_send" and ev.get("did") == "off"
    ]


def _patch_merge_cmd(monkeypatch, forge_state, stopped, *, run_cmd=None, stop_ret=None):
    monkeypatch.setattr(orchestrate, "guard_merge", lambda _r, cmd, *_a: (cmd, None))
    monkeypatch.setattr(orchestrate, "run_cmd", run_cmd or (lambda _cmd: (True, "ok")))
    if callable(forge_state):
        monkeypatch.setattr(orchestrate, "task_forge_state", forge_state)
    else:
        monkeypatch.setattr(orchestrate, "task_forge_state", lambda *_a: forge_state)
    monkeypatch.setattr(
        orchestrate, "_stop_merged_agents",
        lambda rows, **kw: (stopped.append((rows, kw)), stop_ret)[1],
    )
    monkeypatch.setattr(greenlight, "note", lambda *_a, **_kw: None)


@pytest.mark.parametrize(
    ("forge_state", "want_merged_now", "want_stopped", "want_in_fs", "want_outcome", "want_has_ts"),
    [
        (("merged", "2026-12-30T01:02:03Z"), True, True, False, "merged", True),
        (("merged", None), True, True, False, "merged", False),
        ("opened", False, False, True, None, False),
        (None, False, False, True, None, False),
        ("closed", False, False, False, "closed", False),
    ],
)
def test_act_cmd_post_merge_verifies_forge_state(
    gl_home, tmp_path, monkeypatch,
    forge_state, want_merged_now, want_stopped, want_in_fs, want_outcome, want_has_ts,
):
    wt = tmp_path / "wt-merge"
    wt.mkdir()
    fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch="ws1")
    r = _merge_row("ws1", 42, path=str(wt))
    stopped = []
    _patch_merge_cmd(monkeypatch, forge_state, stopped, run_cmd=lambda _cmd: (True, "Added to merge queue"))

    out = orchestrate._act_cmd(r, "ws1", {"cmd": ["gh", "pr", "merge", "42"], "action": "merge"}, "ws1", "#42", {}, [])
    assert out == ["ran ws1: merge"]
    assert bool(r.get("_merged_now")) is want_merged_now
    assert bool(stopped) is want_stopped
    if want_stopped:
        assert stopped == [([r], {"force_attached": True})]
    assert bool(fullsend.member(str(wt), wid="id-ws1")) is want_in_fs
    offs = _fullsend_off_events(gl_home)
    if want_outcome is None:
        assert offs == []
    else:
        assert len(offs) == 1
        assert offs[0]["result"] == want_outcome
        assert ("merged" in offs[0]) is want_has_ts


@pytest.mark.parametrize(
    ("forge_state", "want_merged_now"),
    [
        (("merged", "2026-12-30T01:02:03Z"), True),
        ("opened", False),
        (None, False),
        ("closed", False),
    ],
)
def test_act_cmd_post_merge_non_fullsend_still_verifies_forge_state(gl_home, tmp_path, monkeypatch, forge_state, want_merged_now):
    wt = tmp_path / "wt-plain"
    wt.mkdir()
    r = _merge_row("plain", 7, path=str(wt))
    stopped = []
    _patch_merge_cmd(monkeypatch, forge_state, stopped)

    orchestrate._act_cmd(r, "plain", {"cmd": ["gh", "pr", "merge", "7"], "action": "merge"}, "plain", "#7", {}, [])
    assert bool(r.get("_merged_now")) is want_merged_now
    assert bool(stopped) is want_merged_now


@pytest.mark.parametrize("case", ["raise", "no_iid", "no_project", "no_forge"])
def test_act_cmd_post_merge_fails_closed_on_forge_error_or_missing_metadata(gl_home, tmp_path, monkeypatch, case):
    wt = tmp_path / f"wt-{case}"
    wt.mkdir()
    fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch="ws1")
    r = _merge_row("ws1", 42, path=str(wt))
    if case == "no_iid":
        r["mr"] = {**r["mr"], "iid": None}
    elif case == "no_project":
        r["project"] = ""
    elif case == "no_forge":
        r["forge"] = ""

    def _boom(*_a):
        raise RuntimeError("transient forge failure")

    stopped = []
    _patch_merge_cmd(monkeypatch, _boom if case == "raise" else ("merged", "2026-12-30T01:02:03Z"), stopped)

    out = orchestrate._act_cmd(r, "ws1", {"cmd": ["gh", "pr", "merge", "42"], "action": "merge"}, "ws1", "#42", {}, [])
    assert out == ["ran ws1: merge"]
    assert not r.get("_merged_now")
    assert stopped == []
    assert fullsend.member(str(wt), wid="id-ws1") is not None
    assert _fullsend_off_events(gl_home) == []


@pytest.mark.parametrize("when", ["during_forge_lookup", "during_run_cmd", "new_enrollment_non_fs", "different_branch", "stale_generation"])
def test_act_cmd_post_merge_preserves_concurrent_or_other_fullsend_membership(gl_home, tmp_path, monkeypatch, when):
    wt = tmp_path / f"wt-{when}"
    wt.mkdir()
    r = _merge_row("ws1", 42, path=str(wt))
    replaced: dict[str, dict] = {}

    def _replace_with_gen_b(branch="ws1"):
        fullsend.set_member(str(wt), "ws1", "ws1", False)
        entry_b, _ = fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch=branch)
        replaced["entry"] = entry_b

    if when in ("during_forge_lookup", "during_run_cmd", "stale_generation"):
        entry_a, _ = fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch="ws1")
        if when == "stale_generation":
            r["_fs_generation"] = entry_a["generation"]
            _replace_with_gen_b()
    elif when == "different_branch":
        entry_b, _ = fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch="feat-2")
        replaced["entry"] = entry_b

    def _run_cmd(_cmd):
        if when == "during_run_cmd":
            _replace_with_gen_b()
        elif when == "new_enrollment_non_fs":
            entry_b, _ = fullsend.set_member(str(wt), "ws1", "ws1", True, wid="id-ws1", branch="ws1")
            replaced["entry"] = entry_b
        return True, "ok"

    def _forge_state(*_a):
        if when == "during_forge_lookup":
            _replace_with_gen_b()
        return ("merged", "2026-12-30T01:02:03Z")

    stopped = []
    _patch_merge_cmd(monkeypatch, _forge_state, stopped, run_cmd=_run_cmd)

    out = orchestrate._act_cmd(r, "ws1", {"cmd": ["gh", "pr", "merge", "42"], "action": "merge"}, "ws1", "#42", {}, [])
    assert out == ["ran ws1: merge"]
    assert r.get("_merged_now") is True
    assert stopped == [([r], {"force_attached": True})]
    live = fullsend.member(str(wt), wid="id-ws1")
    assert live == replaced["entry"]
    assert all(ev.get("result") != "merged" for ev in _fullsend_off_events(gl_home))


@pytest.mark.parametrize("forge_state", ["opened", ("merged", "2026-12-30T01:02:03Z")])
def test_merge_after_ready_real_act_one_propagates_merged_now(gl_home, tmp_path, monkeypatch, forge_state):
    wt = tmp_path / "wt-ready-merge"
    wt.mkdir()
    entry, _ = fullsend.set_member(str(wt), "lead", "lead", True, wid="id-lead", branch="lead")
    gen = entry["generation"]
    r = _merge_row("lead", 10, path=str(wt))
    live = {"draft": False, "sha": "abc123", "target_branch": "main", "source_branch": "lead"}
    cmd = ["python3", "scripts/audit.py", "checked-merge", "10"]
    nxt = {"step": "merge", "owner": "greenlight", "cmd": cmd, "action": "merge #10 (semantic audit passed)"}

    stopped = []
    _patch_merge_cmd(monkeypatch, forge_state, stopped, stop_ret=[])
    monkeypatch.setattr(greenlight, "mr_details", lambda *_a: dict(live))
    monkeypatch.setattr(greenlight, "evaluate", lambda *_a: dict(nxt))
    monkeypatch.setattr(
        orchestrate, "plan",
        lambda rows, cards, judge=True: [{"do": "cmd", "id": "id-lead", "ws": "lead", "cmd": cmd, "action": nxt["action"], "generation": gen}],
    )

    out = orchestrate._merge_after_ready(r, gen, [])
    is_merged = isinstance(forge_state, tuple) and forge_state[0] == "merged"
    assert out == [f"ran lead: {nxt['action']}"]
    assert bool(r.get("_merged_now")) is is_merged
    assert bool(stopped) is is_merged
    assert bool(fullsend.member(str(wt), wid="id-lead")) is (not is_merged)


@pytest.mark.parametrize("forge_state", ["opened", None, "closed", ("merged", "2026-12-30T01:02:03Z")])
def test_act_and_tick_post_merge_propagation_and_side_effects(gl_home, tmp_path, monkeypatch, forge_state):
    import peers as peers_mod  # noqa: PLC0415

    wt = tmp_path / "wt-fs"
    wt.mkdir()
    entry, _ = fullsend.set_member(str(wt), "lead", "lead", True, wid="id-lead", branch="lead")
    gen = entry["generation"]
    lead = _merge_row("lead", 10, path=str(wt))
    sib = _row("sib", 11, path=str(tmp_path / "wt-sib"), overlaps=[_hunk_overlap("lead")])
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [lead, sib]}))

    woke_fs, chained, scripts, poked, stopped = [], [], [], [], []
    _patch_merge_cmd(monkeypatch, forge_state, stopped, stop_ret=[])
    monkeypatch.setattr(fullsend, "wake", lambda r, *a, **kw: woke_fs.append(r["id"]))
    monkeypatch.setattr(orchestrate, "chain_step", lambda r, reason="step": chained.append((r["id"], reason)))
    monkeypatch.setattr(orchestrate, "script", lambda name, *a, **kw: (scripts.append((name, a)), (0, "ok"))[1])
    monkeypatch.setattr(orchestrate, "cleanup_ran_lately", lambda: True)
    monkeypatch.setattr(orchestrate, "phase_me", lambda *_a, **_kw: [])
    monkeypatch.setattr(orchestrate, "phase_ci", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(orchestrate, "phase_tasks", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(orchestrate, "_stop_outdated_verifiers", lambda *_a, **_kw: [])
    monkeypatch.setattr(peers_mod, "poke_cleanup", lambda: (poked.append(1), ["box"])[1])
    monkeypatch.setattr(greenlight, "orca", lambda *_a: {"worktrees": []})
    monkeypatch.setattr(
        orchestrate, "plan_tick",
        lambda rows, cards, peers=None: [
            {"do": "cmd", "id": "id-lead", "ws": "lead", "cmd": ["gh", "pr", "merge", "10"], "action": "merge", "generation": gen},
        ],
    )

    orchestrate.tick(workspace=str(wt))
    is_merged = isinstance(forge_state, tuple) and forge_state[0] == "merged"
    assert (("id-sib", "sibling") in chained) is is_merged
    assert (("id-lead", "step") in chained) is (not is_merged)
    assert (("cleanup.py", ("apply",)) in scripts) is is_merged
    assert (poked == [1]) is is_merged
    assert any(kw.get("force_attached") for _, kw in stopped) is is_merged
    assert bool(fullsend.member(str(wt), wid="id-lead")) is (forge_state in ("opened", None))
    assert woke_fs == []

