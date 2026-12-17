"""Focused unit tests for Cluster A Full Send / orchestrator / conflict_radar fixes."""
from pathlib import Path
from unittest import mock

import conflict_radar as cr
import fullsend
import greenlight
import orchestrate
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


# ---- Fix 2: conflict_radar merge deferral + sibling wakeup


def test_merging_pr_not_deferred_behind_earlier_stage_working_sibling():
    merge_pr = _merge_row("ready-merge", 1, at="5.1", overlaps=[_hunk_overlap("early-wip")])
    for step in ("freeform", "mr_open", "reviewed", "ci_green", "threads"):
        wip = _row("early-wip", 2, step=step, owner="working", at="2.2", overlaps=[_hunk_overlap("ready-merge")])
        d = cr.deferrals([wip, merge_pr])
        assert "id-ready-merge" not in d, f"merge PR should not defer behind {step}/working"

    # Still defers behind an actively verifying sibling.
    ver = _row("verifying", 3, step="verified", owner="working", at="4.1", overlaps=[_hunk_overlap("ready-merge")])
    merge_pr["overlaps"] = [_hunk_overlap("verifying")]
    d = cr.deferrals([ver, merge_pr])
    assert "id-ready-merge" in d


def test_wake_deferred_siblings_on_merge_and_finished_turn(gl_home, monkeypatch):
    lead = _merge_row("lead", 1, overlaps=[_hunk_overlap("sib-fs"), _hunk_overlap("sib-plain")])
    sib_fs = _row("sib-fs", 2, step="no_conflicts", owner="agent", overlaps=[_hunk_overlap("lead")])
    sib_plain = _row("sib-plain", 3, step="no_conflicts", owner="agent", overlaps=[_hunk_overlap("lead")])
    unrelated = _row("unrelated", 4, step="no_conflicts", owner="agent")
    fullsend.set_member(sib_fs["path"], sib_fs["name"], sib_fs["card"], True, wid=sib_fs["id"], branch=sib_fs["branch"])

    woken_fs, woken_chain = [], []
    monkeypatch.setattr(fullsend, "wake", lambda r, *a, **kw: woken_fs.append(r["name"]))
    monkeypatch.setattr(orchestrate, "chain_step", lambda r, reason="step": woken_chain.append((r["name"], reason)))

    woke = orchestrate._wake_deferred_siblings(lead, [lead, sib_fs, sib_plain, unrelated])
    assert woke == ["sib-fs", "sib-plain"]
    assert woken_fs == ["sib-fs"]
    assert woken_chain == [("sib-plain", "sibling")]

    # With only_waiting=True (turn finished without merge), only siblings marked waiting are woken.
    woken_fs.clear()
    woken_chain.clear()
    c_fs = ws_state.load("sib-fs")
    c_fs["full_send_wait"] = {"state": "sibling"}
    ws_state.save(c_fs)
    woke_waiting = orchestrate._wake_deferred_siblings(lead, [lead, sib_fs, sib_plain], only_waiting=True)
    assert woke_waiting == ["sib-fs"]
    assert woken_fs == ["sib-fs"] and woken_chain == []


# ---- Fix 3: re-review stop rule in lifecycles/greenlight.md


def test_greenlight_lifecycle_allows_third_rereview_on_distinct_new_findings():
    text = (Path(__file__).resolve().parents[1] / "lifecycles" / "greenlight.md").read_text()
    assert "distinct new localized findings" in text
    assert "Never start a fourth" in text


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


def test_ready_step_not_blocked_by_working_agent_when_fresh_verify_pass(gl_home):
    r = _row("v", 1, step="ready", owner="greenlight",
             agent={"state": "working", "type": "codex"},
             nxt={"cmd": ["gh", "pr", "ready", "1"]},
             mrx={"sha": "head1", "verify": {"verdict": "pass", "sha": "head1", "stale": False}})
    fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])

    res, _ = orchestrate._before_nonagent(r, ws_state.blank("v"), r["next"], [])
    assert res is None
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"]}):
        acts = orchestrate.plan([r], {}, judge=False)
    assert acts[0]["do"] == "cmd" and acts[0]["cmd"] == ["gh", "pr", "ready", "1"]

    # Stale or mismatched SHA verdict still waits for the working agent.
    r_stale = _row("v", 1, step="ready", owner="greenlight",
                   agent={"state": "working", "type": "codex"},
                   nxt={"cmd": ["gh", "pr", "ready", "1"]},
                   mrx={"sha": "head1", "verify": {"verdict": "pass", "sha": "oldsha", "stale": False}})
    res_stale, _ = orchestrate._before_nonagent(r_stale, ws_state.blank("v"), r_stale["next"], [])
    assert res_stale == {"do": "skip", "why": "Agent is still working"}

    # Merge step still waits for a working agent even with a pass verdict.
    r_merge = _merge_row("v", 1, agent={"state": "working", "type": "codex"},
                         mrx={"sha": "head1", "verify": {"verdict": "pass", "sha": "head1", "stale": False}})
    res_merge, _ = orchestrate._before_nonagent(r_merge, ws_state.blank("v"), r_merge["next"], [])
    assert res_merge == {"do": "skip", "why": "Agent is still working"}
