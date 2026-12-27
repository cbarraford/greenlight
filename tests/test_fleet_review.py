"""Fixture and integration tests for weekly fleet review (scripts/fleet_review.py, bench.py review, diag.py review)."""
import datetime
import json
import os
import stat
import subprocess
import time

import pytest

import autonomy
import bench
import dash
import decisions
import diag
import fleet_review
import greenlight
import guardrails
import intake
import ws_state

NOW = 1_800_000_000.0
DAY = 86400


def _ev(age_secs, kind, **fields):
    return {"ts": NOW - age_secs, "v": "abc1234", "comp": "t", "pid": 1, "kind": kind, **fields}


def _dispatch(age_secs, ws_name, step, harness_name, *, repo="acme/app", mr_id=None):
    mr_h = diag.h(f"{repo}#{mr_id}") if mr_id is not None else None
    return _ev(
        age_secs,
        "orch",
        did="dispatched",
        ws_h=diag.h(ws_name),
        wt_h=diag.h(os.path.realpath(f"/tmp/{ws_name}")),
        mrid_h=mr_h,
        repo_h=diag.h(repo),
        step=step,
        harness=harness_name,
    )


def _row(name, *, step="ci_green", owner="agent", project="acme/app", mr_state="opened", iid=1,
         goal="Merge #1", comment="", agent_state="idle", life_stage=None, merged_at=None, path=None):
    r = {
        "id": f"wt-{name}",
        "name": name,
        "path": path or f"/tmp/{name}",
        "branch": f"feat-{name}",
        "project": project,
        "forge": "github",
        "goal": goal,
        "comment": comment,
        "agent": {"state": agent_state, "type": "codex", "last": ""},
        "next": {"step": step, "owner": owner, "action": f"work on {step}"},
        "life": {"stage": life_stage or "verify", "sub": "pipeline-running"},
    }
    if iid is not None:
        r["mr"] = {
            "iid": iid,
            "ref": f"#{iid}",
            "state": mr_state,
            "web_url": f"https://github.com/{project}/pull/{iid}",
            **({"merged_at": merged_at} if merged_at is not None else {}),
        }
    return r


def _write_jsonl(path, items):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in items), encoding="utf-8")


def _write_card(home, name, **fields):
    f = home / "state" / f"{ws_state.safe(name)}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"id": f"wt-{name}", "ws": name, **fields}), encoding="utf-8")


@pytest.fixture()
def home(gl_home, monkeypatch):
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    monkeypatch.setattr(diag, "_leak", False)
    return gl_home


# ---- Zombie detection ----------------------------------------------------------------------------------------

def test_zombie_detection_boundaries_and_exclusions(home):
    rows = [
        _row("zombie-old", step="ci_green", iid=10),
        _row("zombie-exact", step="threads", iid=11),
        _row("zombie-same-step", step="ci_green", owner="me", iid=12),
        _row("fresh-6d", step="ci_green", iid=13),
        _row("moved-in-trail", step="threads", iid=14),
        _row("fallback-dispatch", step="no_conflicts", iid=15),
        _row("brand-new", step="mr_open", iid=16),
        _row("already-parked", step="ci_green", owner="parked", goal="Merge #17 (parked)", iid=17),
        _row("already-done", step="done", owner="done", mr_state="merged", iid=18),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_card(home, "zombie-old", transitions=[{"ts": NOW - 12 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    _write_card(home, "zombie-exact", transitions=[{"ts": NOW - 7 * DAY, "from": "2.1 ci_green/agent", "to": "4.1 threads/agent"}])
    # Owner changed 1 day ago, but step stayed ci_green for 9 days -> still a zombie!
    _write_card(home, "zombie-same-step", transitions=[
        {"ts": NOW - 1 * DAY, "from": "2.1 ci_green/ci", "to": "2.2 ci_green/me"},
        {"ts": NOW - 9 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/ci"},
    ])
    _write_card(home, "fresh-6d", transitions=[{"ts": NOW - 6.9 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    _write_card(home, "moved-in-trail", transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "4.1 threads/agent"}])
    _write_card(home, "fallback-dispatch", transitions=[], dispatches=[{"ts": NOW - 8.5 * DAY, "step": "no_conflicts", "agent": "codex"}])
    _write_card(home, "already-parked", transitions=[{"ts": NOW - 14 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    _write_card(home, "already-done", transitions=[{"ts": NOW - 14 * DAY, "from": "4.1 threads/agent", "to": "5.3 done/done"}])

    # step_move in diag trail 2 days ago saves moved-in-trail from being a zombie.
    _write_jsonl(diag.path(), [
        _ev(2 * DAY, "step_move", ws_h=diag.h("moved-in-trail"), repo_h=diag.h("acme/app"), step="ci_green", to="threads", secs=600),
    ])

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW, zombie_days=7)
    names = [z["name"] for z in rev["zombies"]]
    assert names == ["zombie-old", "zombie-same-step", "fallback-dispatch", "zombie-exact"]
    assert rev["zombies"][0]["stale_days"] == 12.0
    assert rev["zombies"][1]["stale_days"] == 9.0
    assert rev["zombies"][-1]["stale_days"] == 7.0
    # Proposal defaults to park and does not mutate workspaces.
    zp = next(p for p in rev["proposals"] if p["kind"] == "zombies")
    assert zp["mode"] == "park"
    assert [t["name"] for t in zp["targets"]] == names


# ---- Looper detection ----------------------------------------------------------------------------------------

def test_looper_detection_dispatches_asks_and_step_move_reset(home):
    rows = [
        _row("heavy-looper", step="verified", iid=21),
        _row("ask-looper", step="threads", iid=22),
        _row("recovered-ws", step="threads", iid=23),
        _row("quota-victim", step="ci_green", iid=24),
        _row("single-try", step="ci_green", iid=25),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_card(home, "heavy-looper", transitions=[{"ts": NOW - 5 * DAY, "from": "2.1 ci_green/agent", "to": "3.1 verified/agent"}])
    _write_card(home, "ask-looper", transitions=[{"ts": NOW - 4 * DAY, "from": "2.1 ci_green/agent", "to": "4.1 threads/agent"}])
    _write_card(home, "recovered-ws", transitions=[{"ts": NOW - 1 * DAY, "from": "2.1 ci_green/agent", "to": "4.1 threads/agent"}])
    _write_card(home, "quota-victim", transitions=[{"ts": NOW - 3 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}],
                dispatches=[{"ts": NOW - 2 * DAY, "step": "ci_green", "agent": "claude", "quota": True},
                            {"ts": NOW - 1 * DAY, "step": "ci_green", "agent": "claude", "quota": True},
                            {"ts": NOW - 12 * 3600, "step": "ci_green", "agent": "claude", "pending": True}])
    _write_card(home, "single-try", transitions=[{"ts": NOW - 2 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])

    events = [
        # heavy-looper: 4 dispatches on verified with no step change
        *[_dispatch((4 - i) * DAY + 3600, "heavy-looper", "verified", "codex", mr_id=21) for i in range(4)],
        # recovered-ws: 4 dispatches on ci_green BEFORE step_move, then 1 dispatch on threads -> NOT a looper
        *[_dispatch(5 * DAY - i * 3600, "recovered-ws", "ci_green", "codex", mr_id=23) for i in range(4)],
        _ev(1 * DAY, "step_move", ws_h=diag.h("recovered-ws"), repo_h=diag.h("acme/app"), step="ci_green", to="threads", secs=7200),
        _dispatch(12 * 3600, "recovered-ws", "threads", "claude", mr_id=23),
        # single-try: 1 dispatch
        _dispatch(1 * DAY, "single-try", "ci_green", "claude", mr_id=25),
    ]
    _write_jsonl(diag.path(), events)

    decs = [
        # heavy-looper: 3 stuck asks
        *[{"id": f"hl-{i}", "ts": NOW - (3 - i) * DAY, "workspace": "heavy-looper", "worktree_id": "wt-heavy-looper",
           "step": "verified", "kind": "agent-stuck"} for i in range(3)],
        # ask-looper: 2 stuck asks, 0 dispatches
        {"id": "al-1", "ts": NOW - 2 * DAY, "workspace": "ask-looper", "worktree_id": "wt-ask-looper", "step": "threads", "kind": "agent-stuck"},
        {"id": "al-2", "ts": NOW - 1 * DAY, "workspace": "ask-looper", "worktree_id": "wt-ask-looper", "step": "threads", "kind": "agent-stalled"},
        # single-try: 1 stuck ask (1 dispatch + 1 stuck ask -> below threshold of >= 2 on either)
        {"id": "st-1", "ts": NOW - 12 * 3600, "workspace": "single-try", "worktree_id": "wt-single-try", "step": "ci_green", "kind": "agent-stuck"},
        # unlisted open looper from decisions.jsonl
        {"id": "ul-1", "ts": NOW - 2 * DAY, "workspace": "ghost-looper", "step": "ci_green", "kind": "agent-stuck"},
        {"id": "ul-2", "ts": NOW - 1 * DAY, "workspace": "ghost-looper", "step": "ci_green", "kind": "agent-stuck"},
        # unlisted merged workspace must be excluded
        {"id": "mg-1", "ts": NOW - 2 * DAY, "workspace": "merged-ws", "step": "ci_green", "kind": "agent-stuck", "outcome": "merged"},
        {"id": "mg-2", "ts": NOW - 1 * DAY, "workspace": "merged-ws", "step": "ci_green", "kind": "agent-stuck"},
    ]
    _write_jsonl(home / "decisions.jsonl", decs)

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert [x["name"] for x in rev["loopers"]] == ["heavy-looper", "ask-looper", "ghost-looper"]
    assert rev["loopers"][0]["dispatches"] == 4 and rev["loopers"][0]["stuck_asks"] == 3
    assert rev["loopers"][1]["dispatches"] == 0 and rev["loopers"][1]["stuck_asks"] == 2
    assert rev["loopers"][2]["active"] is False


# ---- n >= 20 rule, harness-by-step pass rate & rounds, throughput -------------------------------------------

def _verify_events(harness_name, n_pass, n_fail, *, start_id=100, step="verified"):
    evs = []
    total = n_pass + n_fail
    for i in range(total):
        mr = start_id + i
        ws = f"ws-{harness_name}-{mr}"
        age = 6 * DAY - i * 1000
        evs.append(_dispatch(age + 500, ws, step, harness_name, mr_id=mr))
        verdict = "pass" if i < n_pass else "fail"
        evs.append(_ev(age, "verify", mr_h=diag.h(f"acme/app#{mr}"), repo_h=diag.h("acme/app"), verdict=verdict, round=0 if verdict == "pass" else 1))
    return evs


def test_n_gte_20_rule_both_sides_enforced(home):
    (home / "config.json").write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    # Case 1: challenger has n=19 (< 20), incumbent has n=25 -> NO routing proposal
    _write_jsonl(diag.path(), _verify_events("codex", 7, 18, start_id=100) + _verify_events("agy", 19, 0, start_id=200))
    rev1 = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" for p in rev1["proposals"])

    # Case 2: challenger has n=25, incumbent has n=19 (< 20) -> NO routing proposal
    _write_jsonl(diag.path(), _verify_events("codex", 4, 15, start_id=100) + _verify_events("agy", 20, 5, start_id=200))
    rev2 = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" for p in rev2["proposals"])

    # Case 3: both have n=20, but delta < 10pp (55% vs 50%) -> NO routing proposal
    _write_jsonl(diag.path(), _verify_events("codex", 10, 10, start_id=100) + _verify_events("agy", 11, 9, start_id=200))
    rev3 = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" for p in rev3["proposals"])

    # Case 4: both have n >= 20 and delta >= 10pp (agy 75% n=24 vs codex 30% n=30) -> routing proposal!
    _write_jsonl(diag.path(), _verify_events("codex", 9, 21, start_id=100) + _verify_events("agy", 18, 6, start_id=200))
    rev4 = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    rp = [p for p in rev4["proposals"] if p["kind"] == "routing"]
    assert len(rp) == 1
    assert rp[0]["step"] == "verified"
    assert rp[0]["to_harness"] == "agy"
    assert rp[0]["from_harness"] == "codex"
    assert rp[0]["route"] == ["agy", "codex"]
    assert rp[0]["best"]["n"] == 24 and rp[0]["incumbent"]["n"] == 30


def test_harness_by_step_rounds_and_throughput(home):
    # 2 workspaces on ci_green with codex taking 3 rounds each, 1 with claude taking 1 round; 2 merges in 7d.
    events = [
        _dispatch(5 * DAY, "w1", "ci_green", "codex"),
        _dispatch(4.5 * DAY, "w1", "ci_green", "codex"),
        _dispatch(4 * DAY, "w1", "ci_green", "codex"),
        _ev(3.9 * DAY, "step_move", ws_h=diag.h("w1"), step="ci_green", to="ready", secs=3600),
        _ev(3.5 * DAY, "step_move", ws_h=diag.h("w1"), step="ready", to="done", secs=600),
        _dispatch(3 * DAY, "w2", "ci_green", "claude"),
        _ev(2.9 * DAY, "step_move", ws_h=diag.h("w2"), step="ci_green", to="done", secs=600),
    ]
    _write_jsonl(diag.path(), events)
    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    by = {(r["step"], r["harness"]): r for r in rev["by_step"]}
    assert by[("ci_green", "codex")]["n"] == 3
    assert by[("ci_green", "codex")]["pass_rate"] == 0.333
    assert by[("ci_green", "codex")]["rounds"] == 3.0
    assert by[("ci_green", "claude")]["n"] == 1
    assert by[("ci_green", "claude")]["pass_rate"] == 1.0
    assert by[("ci_green", "claude")]["rounds"] == 1.0
    tp = rev["throughput"]
    assert tp["merges"] == 2 and tp["dispatches"] == 4
    assert tp["merges_per_day"] == round(2 / 7, 2)
    assert tp["dispatches_per_merge"] == 2.0


def test_proposals_strictly_capped_at_three(home):
    (home / "config.json").write_text(json.dumps({
        "agents": ["codex", "claude", "agy"],
        "intake": {"enabled": True},
    }), encoding="utf-8")
    rows = [
        _row("z1", step="ci_green", iid=1),
        _row("land-1", step="merge", life_stage="land", iid=2),
        _row("land-2", step="merge", life_stage="land", iid=3),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_card(home, "z1", transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    # Two qualifying routing steps (verified + ci_green) + zombie + finish-first = 4 candidates -> capped at 3
    events = _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200)
    for i in range(20):
        events.append(_dispatch(5 * DAY - i * 1000, f"cx-ci-{i}", "ci_green", "codex"))
        if i < 5:
            events.append(_ev(5 * DAY - i * 1000 - 100, "step_move", ws_h=diag.h(f"cx-ci-{i}"), step="ci_green", to="ready", secs=100))
        events.append(_dispatch(4 * DAY - i * 1000, f"cl-ci-{i}", "ci_green", "claude"))
        if i < 18:
            events.append(_ev(4 * DAY - i * 1000 - 100, "step_move", ws_h=diag.h(f"cl-ci-{i}"), step="ci_green", to="ready", secs=100))
    _write_jsonl(diag.path(), events)

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert len(rev["proposals"]) == 3
    assert [p["kind"] for p in rev["proposals"]] == ["routing", "zombies", "finish_first"]


# ---- Apply and Undo: routing, finish-first, park/kill zombies ------------------------------------------------

def test_apply_routing_writes_config_and_can_be_undone(home):
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({"agents": ["codex", "agy"], "owner_key": "keep-me"}), encoding="utf-8")
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    rp = next(p for p in out["proposals"] if p["kind"] == "routing")
    res = fleet_review.apply_proposal(rp["id"])
    assert res["ok"] is True

    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert written["owner_key"] == "keep-me"
    assert written["routing"]["steps"]["verified"] == ["agy", "codex"]
    # guardrails reads the updated config immediately
    assert guardrails.candidates({"project": "acme/app", "next": {"step": "verified"}}) == ([("agy", None), ("codex", None)], "step")
    # Re-running compute now sees verified already routed to agy -> no duplicate proposal
    rev_after = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" and p["step"] == "verified" for p in rev_after["proposals"])

    # Undo restores exact prior state (removes routing key that wasn't there before)
    undone = fleet_review.undo_action(res["action_id"])
    assert undone["ok"] is True
    restored = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert restored == {"agents": ["codex", "agy"], "owner_key": "keep-me"}
    # Double undo fails cleanly
    assert fleet_review.undo_action(res["action_id"])["ok"] is False


def test_apply_routing_undo_restores_prior_step_route(home):
    cfg_path = home / "config.json"
    orig = {"agents": ["codex", "agy"], "routing": {"steps": {"verified": ["codex", "claude"], "threads": ["claude"]}}}
    cfg_path.write_text(json.dumps(orig), encoding="utf-8")
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    rp = next(p for p in out["proposals"] if p["kind"] == "routing")
    res = fleet_review.apply_proposal(rp["id"])
    assert res["ok"] is True
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["verified"][0] == "agy"
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["threads"] == ["claude"]

    assert fleet_review.undo_action(res["action_id"])["ok"] is True
    assert json.loads(cfg_path.read_text()) == orig


def test_finish_first_holds_intake_until_land_queue_drains_and_undoes(home, monkeypatch):
    cfg_path = home / "config.json"
    intake_cfg = {
        "enabled": True,
        "cap": 2,
        "max_active": 4,
        "sources": [{"kind": "github", "repo": "acme/app", "label": "greenlight", "allowed_authors": ["alice"]}],
    }
    cfg_path.write_text(json.dumps({"intake": intake_cfg}), encoding="utf-8")
    greenlight.CONFIG["intake"] = dict(intake_cfg)
    rows = [
        _row("land-1", step="merge", life_stage="land", iid=1),
        _row("land-2", step="merge", life_stage="land", iid=2),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    ff = next(p for p in out["proposals"] if p["kind"] == "finish_first")
    res = fleet_review.apply_proposal(ff["id"])
    assert res["ok"] is True
    assert json.loads(cfg_path.read_text())["intake"]["finish_first"] is True

    monkeypatch.setattr(intake, "fetch", lambda src: [
        {"kind": "github", "id": "99", "key": "github:acme/app#99", "title": "New task", "body": "", "author": "alice", "url": "https://github.com/acme/app/issues/99"},
    ])
    monkeypatch.setattr(intake.adopt, "repo_map", lambda: {"acme/app": {"id": "r1", "path": str(home)}})

    # With 2 items in land queue -> intake is held
    p_held = intake.plan(rows=rows)
    assert p_held["held"] is True
    assert p_held["create"] == []
    assert p_held["items"][0]["verdict"] == "deferred"
    assert "finish-first hold" in p_held["items"][0]["reason"]

    # Once land queue drains (rows are merged/done) -> intake resumes automatically!
    drained = [_row("land-1", step="done", owner="done", mr_state="merged", iid=1)]
    p_open = intake.plan(rows=drained)
    assert p_open["held"] is False
    assert len(p_open["create"]) == 1

    # Undo removes finish_first cleanly
    assert fleet_review.undo_action(res["action_id"])["ok"] is True
    assert "finish_first" not in json.loads(cfg_path.read_text())["intake"]


def test_apply_zombies_park_and_undo_and_safe_kill(home, tmp_path, monkeypatch):
    dirty_repo = tmp_path / "dirty-ws"
    clean_repo = tmp_path / "clean-ws"
    for d in (dirty_repo, clean_repo):
        d.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (dirty_repo / "untracked.txt").write_text("do not lose me", encoding="utf-8")

    rows = [
        _row("z-dirty", step="ci_green", iid=1, path=str(dirty_repo)),
        _row("z-clean", step="ci_green", iid=2, path=str(clean_repo)),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_card(home, "z-dirty", transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    _write_card(home, "z-clean", transitions=[{"ts": NOW - 8 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    zp = next(p for p in out["proposals"] if p["kind"] == "zombies")
    assert zp["mode"] == "park"

    park_calls = []
    monkeypatch.setattr(dash, "park", lambda name, on, worktree_id=None: (park_calls.append((name, on, worktree_id)), {"ok": True})[1])
    res_park = fleet_review.apply_proposal(zp["id"])
    assert res_park["ok"] is True
    assert [(n, on) for n, on, _ in park_calls] == [("z-dirty", True), ("z-clean", True)]
    assert fleet_review.undo_action(res_park["action_id"])["ok"] is True
    assert [(n, on) for n, on, _ in park_calls[2:]] == [("z-dirty", False), ("z-clean", False)]

    # Explicit kill refuses dirty worktree and only removes clean worktree; kill cannot be undone
    rm_calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: rm_calls.append(a) or ({"worktrees": []} if a[:2] == ("worktree", "ps") else {"ok": True}))
    res_kill = fleet_review.apply_proposal(zp["id"], mode="kill")
    assert res_kill["ok"] is True
    assert [k["name"] for k in res_kill["killed"]] == ["z-clean"]
    assert [s["name"] for s in res_kill["skipped"]] == ["z-dirty"]
    assert [c for c in rm_calls if c[:2] == ("worktree", "rm")] == [("worktree", "rm", "--worktree", "id:wt-z-clean")]
    assert fleet_review.undo_action(res_kill["action_id"])["ok"] is False


# ---- Private HTML report, brand tokens, Desk one-tap, CLI ----------------------------------------------------

def test_private_html_report_uses_brand_tokens_and_escapes_xss(home):
    xss_name = 'ws-<script>alert(1)</script>'
    rows = [_row(xss_name, step="ci_green", iid=5)]
    rows[0]["mr"]["web_url"] = "javascript:alert(1)"
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_card(home, xss_name, transitions=[{"ts": NOW - 9 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    html_path = home / "reports" / f"weekly-{out['date']}.html"
    assert str(html_path) == out["html_path"]
    assert html_path.is_file()
    assert stat.S_IMODE(html_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(html_path.stat().st_mode) == 0o600

    body = html_path.read_text(encoding="utf-8")
    assert '<style id="ds-tokens">' in body
    assert "--ds-bg-canvas" in body and "--ds-status-needs-bg" in body
    assert "default-src 'none'" in body
    assert "<script>alert(1)</script>" not in body
    assert "javascript:alert(1)" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


def test_desk_item_counts_one_as_one(home):
    out = fleet_review.run(since="7d", now=NOW, desk=False)
    fleet_review.post_desk_item({**out, "zombies": [{}], "loopers": [{}, {}]}, home / "r.html")
    assert "merges), 1 zombie, 2 loopers." in decisions.load()[0]["question"].splitlines()[0]


def test_desk_item_delivery_and_one_tap_execution(home):
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))

    assert autonomy.delivery_policy("fleet-review") == "desk"
    assert "fleet-review" in diag.KNOWN_KINDS

    out = fleet_review.run(since="7d", now=NOW, desk=True)
    outbox = [json.loads(line) for line in (home / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(outbox) == 1
    assert outbox[0]["delivery"] == "desk"
    assert outbox[0]["kind"] == "fleet-review"

    recs = decisions.load()
    assert len(recs) == 1
    q = recs[0]["question"]
    assert q.startswith("Weekly fleet review (") and "merges), 0 zombies, 0 loopers." in q.splitlines()[0]
    tap_label = out["proposals"][0]["label"]

    # One-tap execution via decisions.deliver applies routing immediately without Chief
    msg = f'(Replying to your question: "{q}")\n{tap_label}'
    d1 = decisions.deliver(msg)
    assert d1["did"] == "tick" and d1["agent"] is False
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["verified"][0] == "agy"

    # Idempotent retry does not re-apply or error
    d2 = decisions.deliver(msg)
    assert d2["did"] == "tick" and d2["id"] == d1["id"]
    actions = [json.loads(ln) for ln in (home / "reports" / "actions.jsonl").read_text().splitlines() if ln.strip()]
    assert len(actions) == 1


def test_desk_dismiss_and_freeform_reply_fallback(home):
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))
    (home / "config.json").write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    fleet_review.run(since="7d", now=NOW, desk=True)
    q = decisions.load()[0]["question"]

    res_dismiss = decisions.deliver(f'(Replying to your question: "{q}")\nDismiss')
    assert res_dismiss["did"] == "tick" and res_dismiss["said"] == "Dismissed."
    assert "routing" not in json.loads((home / "config.json").read_text())

    # Fresh review + free-form reply falls through to Chief
    (home / "decisions.jsonl").unlink()
    fleet_review.run(since="7d", now=NOW, desk=True)
    q2 = decisions.load()[0]["question"]
    res_chief = decisions.deliver(f'(Replying to your question: "{q2}")\nTell me more about Codex failures first')
    assert res_chief["did"] == "chief"


def test_cli_bench_and_diag_review_apply_undo(home, capsys):
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    now = int(os.environ.get("FAKE_NOW") or 0) or int(time.time())
    evs = []
    for i in range(20):
        for h, ok in (("codex", i < 5), ("agy", i < 16)):
            mr = f"acme/app#{1000 + i if h == 'codex' else 2000 + i}"
            evs.append({"ts": now - 3600 - i * 10, "v": "abc", "comp": "t", "pid": 1, "kind": "verify",
                        "mr_h": diag.h(mr), "repo_h": diag.h("acme/app"), "harness": h, "verdict": "pass" if ok else "fail", "round": 0})
    _write_jsonl(diag.path(), evs)

    bench.main(["review", "--since", "7d", "--no-desk", "--json"])
    out_bench = json.loads(capsys.readouterr().out)
    assert out_bench["proposals"][0]["id"].startswith("route-verified-agy-")

    diag.main(["review", "--since", "7d", "--no-desk", "--json"])
    out_diag = json.loads(capsys.readouterr().out)
    assert out_diag["proposals"][0]["id"] == out_bench["proposals"][0]["id"]

    # Proposals subcommand lists current proposals and recorded actions
    bench.main(["review", "proposals", "--json"])
    listed = json.loads(capsys.readouterr().out)
    assert listed["proposals"][0]["id"] == out_bench["proposals"][0]["id"]
    assert listed["actions"] == []

    # CLI shorthand prefix matches the unique latest proposal
    bench.main(["review", "apply", "route-verified-agy", "--json"])
    applied = json.loads(capsys.readouterr().out)
    assert applied["ok"] is True
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["verified"] == ["agy", "codex"]

    diag.main(["review", "undo", applied["action_id"], "--json"])
    undone = json.loads(capsys.readouterr().out)
    assert undone["ok"] is True
    assert "routing" not in json.loads(cfg_path.read_text())


def test_three_harnesses_incumbent_under_20_blocks_routing_and_preserves_model_specs(home):
    # Finding 1: incumbent codex has n=19 (< 20) with 95% pass rate; agy (76%, n=25) vs claude (40%, n=25) must NOT demote codex.
    (home / "config.json").write_text(json.dumps({"agents": ["codex", "agy", "claude"]}), encoding="utf-8")
    evs = (
        _verify_events("codex", 18, 1, start_id=100)
        + _verify_events("agy", 19, 6, start_id=200)
        + _verify_events("claude", 10, 15, start_id=300)
    )
    _write_jsonl(diag.path(), evs)
    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" for p in rev["proposals"])

    # Finding 4: existing :model specs on fallback entries are preserved when promoting the challenger.
    (home / "config.json").write_text(
        json.dumps({"agents": ["codex", "agy", "claude"], "routing": {"steps": {"verified": ["codex:gpt-5", "claude:opus"]}}}),
        encoding="utf-8",
    )
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))
    rev2 = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    rp = next(p for p in rev2["proposals"] if p["kind"] == "routing")
    assert rp["route"] == ["agy", "codex:gpt-5", "claude:opus"]


def test_all_skipped_zombies_no_empty_action_and_custom_out_preserves_dir_mode(home, tmp_path):
    # Finding 2: all-skipped zombie apply returns error and writes NO empty action to actions.jsonl.
    dirty_repo = tmp_path / "dirty-only"
    dirty_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=dirty_repo, check=True)
    (dirty_repo / "draft.txt").write_text("untracked", encoding="utf-8")
    (home / "last.json").write_text(json.dumps({"rows": [_row("z-only", step="ci_green", iid=1, path=str(dirty_repo))]}), encoding="utf-8")
    _write_card(home, "z-only", transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])

    # Finding 3: custom --out must NOT chmod 0700 the user's parent directory.
    out_dir = tmp_path / "user-dir"
    out_dir.mkdir(mode=0o755)
    os.chmod(out_dir, 0o755)
    out_file = out_dir / "review.html"
    out = fleet_review.run(since="7d", now=NOW, desk=False, out_path=out_file)
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600

    zp = next(p for p in out["proposals"] if p["kind"] == "zombies")
    res = fleet_review.apply_proposal(zp["id"], mode="kill")
    assert res["ok"] is False
    assert "action_id" not in res
    assert "z-only" in res["error"]
    assert not (home / "reports" / "actions.jsonl").exists()


# ---- Regression tests from independent review round 1 --------------------------------------------------------

def test_corrupt_config_fails_closed_without_wiping(home):
    cfg_path = home / "config.json"
    bad_text = '{"me": "alice", "agents": ["codex",],}'  # trailing comma syntax error
    cfg_path.write_text(bad_text, encoding="utf-8")

    prop = {"id": "route-verified-agy-111111", "kind": "routing", "step": "verified", "route": ["agy", "codex"]}
    res = fleet_review.apply_proposal(prop)
    assert res["ok"] is False
    assert cfg_path.read_text(encoding="utf-8") == bad_text

    ff_prop = {"id": "finish-first-intake-111111", "kind": "finish_first"}
    res_ff = fleet_review.apply_proposal(ff_prop)
    assert res_ff["ok"] is False
    assert cfg_path.read_text(encoding="utf-8") == bad_text


def test_land_queue_excludes_draft_and_unapproved_prs(home):
    rows = [
        _row("draft-pr", step="ready", life_stage="review", iid=1),
        _row("awaiting-review", step="approved", life_stage="review", iid=2),
        _row("in-land-stage", step="merge", life_stage="land", iid=3),
        _row("merge-step-only", step="merge", life_stage="verify", iid=4),
        {"id": "wt-malformed", "name": "malformed", "next": "bad", "mr": "bad", "life": "bad"},
    ]
    assert [r["name"] for r in intake.land_queue(rows)] == ["in-land-stage", "merge-step-only"]
    (home / "config.json").write_text(json.dumps({"intake": {"enabled": True}}), encoding="utf-8")
    (home / "last.json").write_text(json.dumps({"rows": rows[:2]}), encoding="utf-8")
    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert rev["land_queue"] == []
    assert not any(p["kind"] == "finish_first" for p in rev["proposals"])


def test_scoped_proposal_ids_preserve_stale_desk_targets(home, monkeypatch):
    # Week 1: Desk card offers to park alpha, beta
    rows_w1 = [_row("alpha", step="ci_green", iid=1), _row("beta", step="ci_green", iid=2)]
    (home / "last.json").write_text(json.dumps({"rows": rows_w1}), encoding="utf-8")
    for n in ("alpha", "beta"):
        _write_card(home, n, transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    w1 = fleet_review.run(since="7d", now=NOW, desk=True)
    q1 = decisions.load()[0]["question"]
    lbl1 = next(p["label"] for p in w1["proposals"] if p["kind"] == "zombies")

    # Week 2 runs with completely different zombies (gamma, delta, eps)
    rows_w2 = [_row("gamma", step="ci_green", iid=3), _row("delta", step="ci_green", iid=4), _row("eps", step="ci_green", iid=5)]
    (home / "last.json").write_text(json.dumps({"rows": rows_w2}), encoding="utf-8")
    for n in ("gamma", "delta", "eps"):
        _write_card(home, n, transitions=[{"ts": NOW - 9 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    w2 = fleet_review.run(since="7d", now=NOW + 7 * DAY, desk=False)
    assert w1["proposals"][0]["id"] != w2["proposals"][0]["id"]

    # Tapping Week 1's Desk card MUST park alpha & beta, NEVER gamma/delta/eps!
    parked = []
    monkeypatch.setattr(dash, "park", lambda name, on, worktree_id=None: (parked.append(name), {"ok": True})[1])
    res = decisions.deliver(f'(Replying to your question: "{q1}")\n{lbl1}')
    assert res["did"] == "tick"
    assert parked == ["alpha", "beta"]


def _init_repo_with_commit(repo_dir, *, push_to=None, extra_unpushed=False):
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True, env=env)
    (repo_dir / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=repo_dir, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True, env=env)
    if push_to is not None:
        subprocess.run(["git", "remote", "add", "origin", str(push_to)], cwd=repo_dir, check=True, env=env)
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=repo_dir, check=True, env=env)
    if extra_unpushed:
        (repo_dir / "f.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "local-only"], cwd=repo_dir, check=True, env=env)


def test_kill_guards_unpushed_live_agent_and_stale_head(home, tmp_path, monkeypatch):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    safe_repo = tmp_path / "safe"
    unpushed_repo = tmp_path / "unpushed"
    busy_repo = tmp_path / "busy"
    moved_repo = tmp_path / "moved"
    step_moved_repo = tmp_path / "step-moved"
    unborn_repo = tmp_path / "unborn"
    _init_repo_with_commit(safe_repo, push_to=bare)
    _init_repo_with_commit(unpushed_repo, push_to=bare, extra_unpushed=True)
    _init_repo_with_commit(busy_repo, push_to=bare)
    _init_repo_with_commit(moved_repo, push_to=bare)
    _init_repo_with_commit(step_moved_repo, push_to=bare)
    unborn_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=unborn_repo, check=True)

    rows = [
        _row("z-safe", step="ci_green", iid=1, path=str(safe_repo)),
        _row("z-unpushed", step="ci_green", iid=2, path=str(unpushed_repo)),
        _row("z-busy", step="ci_green", iid=3, path=str(busy_repo)),
        _row("z-moved", step="ci_green", iid=4, path=str(moved_repo)),
        _row("z-step", step="ci_green", iid=5, path=str(step_moved_repo)),
        _row("z-unborn", step="ci_green", iid=6, path=str(unborn_repo)),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    for n in ("z-safe", "z-unpushed", "z-busy", "z-moved", "z-step", "z-unborn"):
        _write_card(home, n, transitions=[{"ts": NOW - 10 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])

    out = fleet_review.run(since="7d", now=NOW, desk=False)
    zp = next(p for p in out["proposals"] if p["kind"] == "zombies")

    # Advance moved_repo HEAD and unborn_repo HEAD after review, and advance z-step's step in last.json
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    (moved_repo / "f.txt").write_text("v3\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-q", "-am", "post-review"], cwd=moved_repo, check=True, env=env)
    subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=moved_repo, check=True, env=env)
    bare_unborn = tmp_path / "remote-unborn.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare_unborn)], check=True)
    _init_repo_with_commit(unborn_repo, push_to=bare_unborn)
    rows[4]["next"]["step"] = "threads"
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")

    # Fail-closed check: if dash.live_agents() raises, even z-safe MUST be skipped!
    monkeypatch.setattr(dash, "live_agents", lambda: (_ for _ in ()).throw(RuntimeError("orca down")))
    rm_calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: rm_calls.append(a) or {"ok": True})
    res_down = fleet_review.apply_proposal(zp["id"], mode="kill")
    assert res_down["ok"] is False and rm_calls == []
    assert any(s["name"] == "z-safe" and "live agents" in s["reason"] for s in res_down["skipped"])

    # With live_agents healthy: z-safe kills; unpushed, busy, moved HEAD, unborn->committed, and step-changed all skipped
    monkeypatch.setattr(dash, "live_agents", lambda: {"wt-z-busy": ({}, {"state": "working"})})
    res = fleet_review.apply_proposal(zp["id"], mode="kill")
    assert res["ok"] is True
    assert [k["name"] for k in res["killed"]] == ["z-safe"]
    reasons = {s["name"]: s["reason"] for s in res["skipped"]}
    assert "unpushed" in reasons["z-unpushed"]
    assert "agent" in reasons["z-busy"]
    assert "HEAD" in reasons["z-moved"]
    assert "HEAD" in reasons["z-unborn"]
    assert "step changed" in reasons["z-step"]


def test_partial_park_exception_and_partial_undo_retry(home, monkeypatch):
    prop = {
        "id": "zombies-park-abc123",
        "kind": "zombies",
        "mode": "park",
        "targets": [
            {"name": "z1", "worktree_id": "wt-z1", "path": "/tmp/z1"},
            {"name": "z2", "worktree_id": "wt-z2", "path": "/tmp/z2"},
            {"name": "z3", "worktree_id": "wt-z3", "path": "/tmp/z3"},
        ],
    }

    def park_flaky(name, on, worktree_id=None):
        if on and name == "z2":
            raise RuntimeError("transient orca timeout")
        return {"ok": True}

    monkeypatch.setattr(dash, "park", park_flaky)
    res_apply = fleet_review.apply_proposal(prop)
    assert res_apply["ok"] is True
    assert [x["name"] for x in res_apply["parked"]] == ["z1", "z3"]
    assert res_apply["skipped"][0]["name"] == "z2"
    aid = res_apply["action_id"]

    # Partial undo failure: z1 succeeds, z3 fails transiently; retry must NOT deadlock on z1!
    calls = []

    def unpark_flaky(name, on, worktree_id=None):
        calls.append(name)
        if name == "z3" and calls.count("z3") == 1:
            return {"error": "transient failure"}
        if name == "z1" and calls.count("z1") > 1:
            return {"error": "z1 has no (parked) in its goal: nothing to unpark"}
        return {"ok": True}

    monkeypatch.setattr(dash, "park", unpark_flaky)
    u1 = fleet_review.undo_action(aid)
    assert u1["ok"] is False
    assert u1["unparked"] == ["z1"]
    u2 = fleet_review.undo_action(aid)
    assert u2["ok"] is True
    assert u2["unparked"] == ["z3"]


def test_undo_refuses_config_clobber_and_double_apply_idempotent(home):
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    prop = {"id": "route-verified-agy-111", "kind": "routing", "step": "verified", "route": ["agy", "codex"]}

    a1 = fleet_review.apply_proposal(prop)
    assert a1["ok"] is True and a1.get("action_id")
    # Second apply is idempotent and does NOT record a bogus duplicate action
    a2 = fleet_review.apply_proposal(prop)
    assert a2["ok"] is True and a2.get("already_applied") is True
    actions = [json.loads(ln) for ln in (home / "reports" / "actions.jsonl").read_text().splitlines() if ln.strip()]
    assert len(actions) == 1

    # User manually edits routing.steps.verified -> undo must refuse to clobber it!
    cfg = json.loads(cfg_path.read_text())
    cfg["routing"]["steps"]["verified"] = ["claude", "agy"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    u_refused = fleet_review.undo_action(a1["action_id"])
    assert u_refused["ok"] is False
    assert "changed since apply" in u_refused["error"]
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["verified"] == ["claude", "agy"]

    # Finish-first double apply is also idempotent and refuses clobber if manually toggled off
    ff = {"id": "finish-first-intake-111", "kind": "finish_first"}
    f1 = fleet_review.apply_proposal(ff)
    f2 = fleet_review.apply_proposal(ff)
    assert f1["ok"] is True and f2.get("already_applied") is True
    cfg = json.loads(cfg_path.read_text())
    cfg["intake"]["finish_first"] = False
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    assert fleet_review.undo_action(f1["action_id"])["ok"] is False


def test_custom_step_excluded_multi_model_preserved_and_diag_tokens_clean(home):
    # Multi-model same-harness specs preserved; malformed "codex:" rejected; custom step never proposed
    (home / "config.json").write_text(json.dumps({
        "agents": ["codex", "opencode", "claude"],
        "routing": {"steps": {"verified": ["codex:", "codex:gpt-5", "codex:o3", "opencode:openai/gpt-5", "claude:opus"]}},
    }), encoding="utf-8")
    evs = _verify_events("codex", 6, 14, start_id=100) + _verify_events("opencode", 17, 3, start_id=200)
    # Also add n>=20 on "custom" step -> must NOT produce a routing proposal
    for i in range(22):
        evs.append(_dispatch(5 * DAY - i * 1000, f"c-cx-{i}", "custom", "codex"))
        evs.append(_dispatch(4 * DAY - i * 1000, f"c-ag-{i}", "custom", "agy"))
        evs.append(_ev(4 * DAY - i * 1000 - 100, "step_move", ws_h=diag.h(f"c-ag-{i}"), step="custom", to="done", secs=100))
    _write_jsonl(diag.path(), evs)

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert not any(p["kind"] == "routing" and p["step"] == "custom" for p in rev["proposals"])
    rp = next(p for p in rev["proposals"] if p["kind"] == "routing" and p["step"] == "verified")
    # Both codex:gpt-5 AND codex:o3 preserved; malformed "codex:" dropped!
    assert rp["route"] == ["opencode:openai/gpt-5", "codex:gpt-5", "codex:o3", "claude:opus"]

    # Applying emits canonical harness="opencode" and model="openai:gpt-5" with ZERO dropped fields in diag trail
    res = fleet_review.apply_proposal(rp)
    assert res["ok"] is True
    trail = [json.loads(ln) for ln in diag.path().read_text().splitlines() if ln.strip()]
    guard_evs = [e for e in trail if e.get("kind") == "guard" and e.get("did") == "review_apply"]
    assert len(guard_evs) == 1
    assert guard_evs[0]["harness"] == "opencode"
    assert guard_evs[0]["model"] == "openai:gpt-5"
    assert "dropped" not in guard_evs[0]


def test_harness_alias_merging_ws_h_none_and_verify_grader_attribution(home):
    # Empty agents list + alias buckets ("claude" + "claude-code") must merge cleanly without ValueError crash
    (home / "config.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
    evs = []
    # 12 dispatches as "claude", 10 as "claude-code" (merged n=22) vs 20 as "codex", with grader provider="claude" on codex verifies!
    for i in range(20):
        mr = 500 + i
        age = 5 * DAY - i * 1000
        evs.append(_dispatch(age + 500, f"cx-{mr}", "verified", "codex", mr_id=mr))
        # provider="claude" is the GRADER, not the coding harness -> must still attribute to codex!
        evs.append(_ev(age, "verify", mr_h=diag.h(f"acme/app#{mr}"), provider="claude", verdict="fail", round=1))
    for i in range(22):
        mr = 600 + i
        age = 4 * DAY - i * 1000
        evs.append(_dispatch(age + 500, f"cl-{mr}", "verified", "claude" if i < 12 else "claude-code", mr_id=mr))
        evs.append(_ev(age, "verify", mr_h=diag.h(f"acme/app#{mr}"), provider="codex", verdict="pass", round=0))
    # Unattributed dispatches (ws_h=None) must NOT inflate retries, advance, or episodes
    evs.extend(_ev(2 * DAY - i * 100, "orch", did="dispatched", step="ci_green", harness="codex") for i in range(5))
    _write_jsonl(diag.path(), evs)

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    by = {(r["step"], r["harness"]): r for r in rev["by_step"]}
    assert by[("verified", "codex")]["verify"]["n"] == 20
    assert by[("verified", "codex")]["verify"]["pass_rate"] == 0.0
    assert by[("verified", "claude")]["verify"]["n"] == 22
    assert by[("verified", "claude")]["verify"]["pass_rate"] == 1.0
    assert ("verified", "claude-code") not in by
    # ws_h=None dispatches counted in dispatches, NOT retries/advance/rounds
    assert by[("ci_green", "codex")]["dispatches"] == 5
    assert by[("ci_green", "codex")]["retries"] == 0
    assert by[("ci_green", "codex")]["advance"]["n"] == 0
    assert by[("ci_green", "codex")]["rounds"] is None

    # Verify fallback round counting when no dispatches exist: round=0 -> 1.0, round=1 -> 1.0 (not 2.0)
    fallback_rows = fleet_review.harness_by_step([
        _ev(1000, "verify", harness="codex", verdict="pass", round=0),
        _ev(900, "verify", harness="codex", verdict="fail", round=1),
    ])
    assert fallback_rows[0]["rounds"] == 1.0


def test_looper_stuck_share_bounded_and_duplicate_names_isolated(home):
    # Two repos sharing display name "fix-ci": wt-a is a 12-day zombie, wt-b is brand-new (no card yet)
    r_a = _row("fix-ci", step="ci_green", project="acme/a", iid=1, path="/tmp/a-fix-ci")
    r_a["id"] = "wt-a"
    r_b = _row("fix-ci", step="ci_green", project="acme/b", iid=2, path="/tmp/b-fix-ci")
    r_b["id"] = "wt-b"
    r_c = _row("bad-tr", step="ci_green", project="acme/c", iid=3)
    (home / "last.json").write_text(json.dumps({"rows": [r_a, r_b, r_c]}), encoding="utf-8")
    # Card for wt-a stored under bare name fix-ci.json with id="wt-a"; malformed transition in bad-tr
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "fix-ci.json").write_text(json.dumps({
        "id": "wt-a", "ws": "fix-ci",
        "transitions": [{"ts": NOW - 12 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}],
    }), encoding="utf-8")
    _write_card(home, "bad-tr", transitions=[None, "junk", {"ts": NOW - 9 * DAY, "from": "1.1 mr_open/agent", "to": "2.1 ci_green/agent"}])
    # Transient "error" step_move must NOT reset zombie clock!
    _write_jsonl(diag.path(), [
        _ev(1 * DAY, "step_move", ws_h=diag.h("fix-ci"), wt_h=diag.h(os.path.realpath("/tmp/a-fix-ci")), step="ci_green", to="error"),
    ])
    # Pre-window stuck asks + grouped decision + future decision after NOW
    _write_jsonl(home / "decisions.jsonl", [
        {"id": "old-1", "ts": NOW - 10 * DAY, "workspace": "fix-ci", "worktree_id": "wt-a", "step": "ci_green", "kind": "agent-stuck"},
        {"id": "old-2", "ts": NOW - 9 * DAY, "workspace": "fix-ci", "worktree_id": "wt-a", "step": "ci_green", "kind": "agent-stuck"},
        {"id": "grp-1", "ts": NOW - 1 * DAY, "kind": "agent-stuck", "step": "ci_green", "asked": 2,
         "workspaces": [{"workspace": "fix-ci", "worktree_id": "wt-a"}, {"workspace": "bad-tr", "worktree_id": "wt-bad-tr"}]},
        {"id": "future-1", "ts": NOW + 5 * DAY, "workspace": "fix-ci", "worktree_id": "wt-b", "step": "ci_green", "kind": "agent-stuck"},
    ])
    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert [(z["name"], z["worktree_id"]) for z in rev["zombies"]] == [("fix-ci", "wt-a"), ("bad-tr", "wt-bad-tr")]
    # wt-b did NOT inherit wt-a's card or stuck asks, and future-1 did not leak in!
    assert all(x["worktree_id"] != "wt-b" for x in rev["loopers"])
    # looper_stuck_share must be bounded <= 1.0 (grouped decision counted once, pre-window excluded)
    assert rev["looper_stats"]["total_stuck_asks"] == 2
    assert rev["looper_stats"]["looper_stuck_asks"] == 2
    assert rev["looper_stats"]["looper_stuck_share"] == 1.0


def test_throughput_merged_at_and_log_jsonl_dedupe_and_audit_metric_fallback(home):
    # w1 merged in both step_move AND mr.merged_at -> deduped to 1; w2 in mr.merged_at only; w3 in log.jsonl only -> total 3
    ts_in = datetime.datetime.fromtimestamp(NOW - 2 * DAY, tz=datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [
        _row("w1", step="done", owner="done", mr_state="merged", iid=1, merged_at=ts_in),
        _row("w2", step="done", owner="done", mr_state="merged", iid=2, merged_at=ts_in),
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    _write_jsonl(home / "log.jsonl", [
        {"ts": NOW - 1 * DAY, "ws": "w3", "did": "ran gh pr merge 3 --squash", "ok": True},
        {"ts": NOW - 1 * DAY, "ws": "w2", "did": "ran gh pr merge 2 --squash", "ok": True},  # duplicate of w2
    ])
    # Also exercise audit metric fallback for routing when step_advance n=0 (dispatches without ws_h + 20 audits each)
    (home / "config.json").write_text(json.dumps({"agents": ["codex", "claude"]}), encoding="utf-8")
    wt_cx, wt_cl = diag.h("/tmp/aud-cx"), diag.h("/tmp/aud-cl")
    evs = [
        _ev(2 * DAY, "step_move", ws_h=diag.h("w1"), step="merge", to="done", secs=100),
        _ev(4 * DAY, "orch", did="dispatched", wt_h=wt_cx, step="mr_open", harness="codex"),
        _ev(4 * DAY, "orch", did="dispatched", wt_h=wt_cl, step="mr_open", harness="claude"),
    ]
    for i in range(20):
        evs.append(_ev(3 * DAY - i * 10, "audit", op="gate", wt_h=wt_cx, harness="codex", verdict="pass" if i < 6 else "blocked"))
        evs.append(_ev(2 * DAY - i * 10, "audit", op="gate", wt_h=wt_cl, harness="claude", verdict="pass" if i < 18 else "blocked"))
    _write_jsonl(diag.path(), evs)

    rev = fleet_review.compute(NOW - 7 * DAY, now=NOW)
    assert rev["throughput"]["merges"] == 3
    rp = next(p for p in rev["proposals"] if p["kind"] == "routing" and p["step"] == "mr_open")
    assert rp["metric"] == "audit" and rp["to_harness"] == "claude"


def test_deliver_fleet_review_failure_release_and_stale_running_reclaim(home, monkeypatch):
    cfg_path = home / "config.json"
    cfg_path.write_text(json.dumps({"agents": ["codex", "agy"]}), encoding="utf-8")
    _write_jsonl(diag.path(), _verify_events("codex", 6, 14, start_id=100) + _verify_events("agy", 16, 4, start_id=200))
    out = fleet_review.run(since="7d", now=NOW, desk=True)
    q = decisions.load()[0]["question"]
    tap_label = out["proposals"][0]["label"]
    msg = f'(Replying to your question: "{q}")\n{tap_label}'

    # 1. Transient failure releases claim so retry succeeds
    orig_apply = fleet_review.apply_proposal
    monkeypatch.setattr(fleet_review, "apply_proposal", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    d_fail = decisions.deliver(msg)
    assert d_fail["did"] == "failed" and "boom" in d_fail["why"]
    rec_after_fail = decisions.load()[0]
    assert rec_after_fail["answer"] is None and "did" not in rec_after_fail

    # 2. Active "running" claim returns "Already applying."
    with decisions.book() as recs:
        recs[0].update(answer=tap_label, answered=int(NOW), did="running", did_at=int(time.time()), did_token="tok-live")
    d_busy = decisions.deliver(msg)
    assert d_busy["did"] == "tick" and d_busy["said"] == "Already applying."

    # 3. Stale "running" claim (e.g. crashed > 60s ago) is reclaimed and executes cleanly
    monkeypatch.setattr(fleet_review, "apply_proposal", orig_apply)
    with decisions.book() as recs:
        recs[0].update(did="running", did_at=1, did_token="tok-old")
    d_ok = decisions.deliver(msg)
    assert d_ok["did"] == "tick" and d_ok["agent"] is False
    assert json.loads(cfg_path.read_text())["routing"]["steps"]["verified"][0] == "agy"

    # 4. A late-finishing caller holding an old token must NOT clobber an active reclaimed running claim (ok=False or ok=True)
    rec_id = decisions.load()[0]["id"]
    with decisions.book() as recs:
        recs[0].update(answer=tap_label, answered=int(NOW), did="running", did_at=int(time.time()), did_token="tok-new")
    monkeypatch.setattr(fleet_review, "apply_proposal", lambda *a, **kw: {"ok": False, "error": "late timeout"})
    decisions._deliver_fleet_review(rec_id, {"proposal_id": "x"}, "tok-old")
    mid = decisions.load()[0]
    assert mid["did"] == "running" and mid["did_token"] == "tok-new"
    monkeypatch.setattr(fleet_review, "apply_proposal", lambda *a, **kw: {"ok": True, "summary": "late ok", "action_id": "act-late"})
    decisions._deliver_fleet_review(rec_id, {"proposal_id": "x"}, "tok-old")
    mid2 = decisions.load()[0]
    assert mid2["did"] == "running" and mid2["did_token"] == "tok-new" and mid2.get("action_id") != "act-late"


def test_custom_state_isolation_parse_since_and_grouped_duplicate_match(home, tmp_path):
    custom = tmp_path / "custom-home"
    (custom / "diag").mkdir(parents=True)
    # Missing salt in custom state must return None (never touch default home salt), while log.jsonl merges still count & dedupe!
    assert fleet_review._hash_for_state("alpha", state=custom) is None
    ts_in = datetime.datetime.fromtimestamp(NOW - 1 * DAY, tz=datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    (custom / "last.json").write_text(json.dumps({"rows": [_row("w1", step="done", owner="done", mr_state="merged", iid=1, merged_at=ts_in)]}), encoding="utf-8")
    _write_jsonl(custom / "log.jsonl", [
        {"ts": NOW - 1 * DAY, "ws": "w1", "did": "ran gh pr merge 1 --squash", "ok": True},
        {"ts": NOW - 1 * DAY, "ws": "w2", "did": "ran gh pr merge 2 --squash", "ok": True},
    ])
    rev_nosalt = fleet_review.compute(NOW - 7 * DAY, now=NOW, state=custom)
    assert rev_nosalt["throughput"]["merges"] == 2

    (custom / "diag" / "salt").write_bytes(b"0123456789abcdef0123456789abcdef")
    h_custom = fleet_review._hash_for_state("alpha", state=custom)
    assert h_custom is not None and h_custom != diag.h("alpha")
    _write_jsonl(custom / "diag" / "events.jsonl", [
        {"ts": 0, "v": "abc", "comp": "t", "pid": 1, "kind": "step_move", "ws_h": h_custom, "step": "merge", "to": "done"},
    ])
    rev = fleet_review.compute(0.0, now=100.0, state=custom)
    assert rev["throughput"]["merges"] == 1

    # write_report LRU recency refresh keeps re-emitted proposal IDs when proposals.json exceeds 100 entries
    rdir = custom / "reports"
    rdir.mkdir(parents=True, exist_ok=True)
    seed = {f"p-{i}": {"id": f"p-{i}", "kind": "finish_first"} for i in range(100)}
    (rdir / "proposals.json").write_text(json.dumps(seed), encoding="utf-8")
    def _ff(pid):
        return {"id": pid, "kind": "finish_first", "title": pid, "rationale": "r", "label": "Hold intake"}
    fleet_review.write_report({**rev, "proposals": [_ff("p-0"), _ff("p-new")]}, state=custom)
    idx_after = json.loads((rdir / "proposals.json").read_text(encoding="utf-8"))
    assert len(idx_after) == 100 and "p-0" in idx_after and "p-new" in idx_after and "p-1" not in idx_after

    # _parse_since handles weeks and rejects invalid specs cleanly
    assert fleet_review._parse_since("2w", NOW) == NOW - 14 * DAY
    with pytest.raises(SystemExit):
        fleet_review._parse_since("bogus", NOW)

    # Grouped decision for two "fix-ci" worktrees (wt-1, wt-2) must NOT match a third "fix-ci" worktree (wt-3)
    grp = {
        "workspace": "fix-ci",
        "worktree_id": None,
        "workspaces": [{"workspace": "fix-ci", "worktree_id": "wt-1"}, {"workspace": "fix-ci", "worktree_id": "wt-2"}],
    }
    assert fleet_review._decision_matches_ws(grp, "fix-ci", "wt-1") is True
    assert fleet_review._decision_matches_ws(grp, "fix-ci", "wt-3") is False

    # _apply_routing rejects non-routable steps and non-string route items
    assert fleet_review.apply_proposal({"id": "r1", "kind": "routing", "step": "custom", "route": ["agy"]})["ok"] is False
    assert fleet_review.apply_proposal({"id": "r2", "kind": "routing", "step": "verified", "route": ["agy", 123]})["ok"] is False
