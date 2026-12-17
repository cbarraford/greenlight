"""Fixture and integration tests for weekly fleet review (scripts/fleet_review.py, bench.py review, diag.py review)."""
import json
import os
import stat
import subprocess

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
        wt_h=diag.h(f"/tmp/{ws_name}"),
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
        _row("land-2", step="ready", life_stage="land", iid=3),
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
        _row("land-2", step="ready", life_stage="land", iid=2),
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
    monkeypatch.setattr(greenlight, "orca", lambda *a: rm_calls.append(a) or {"ok": True})
    res_kill = fleet_review.apply_proposal(zp["id"], mode="kill")
    assert res_kill["ok"] is True
    assert [k["name"] for k in res_kill["killed"]] == ["z-clean"]
    assert [s["name"] for s in res_kill["skipped"]] == ["z-dirty"]
    assert rm_calls == [("worktree", "rm", "--worktree", "id:wt-z-clean")]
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
    now = int(os.environ.get("FAKE_NOW") or 0) or int(__import__("time").time())
    evs = []
    for i in range(20):
        for h, ok in (("codex", i < 5), ("agy", i < 16)):
            mr = f"acme/app#{1000 + i if h == 'codex' else 2000 + i}"
            evs.append({"ts": now - 3600 - i * 10, "v": "abc", "comp": "t", "pid": 1, "kind": "verify",
                        "mr_h": diag.h(mr), "repo_h": diag.h("acme/app"), "harness": h, "verdict": "pass" if ok else "fail", "round": 0})
    _write_jsonl(diag.path(), evs)

    bench.main(["review", "--since", "7d", "--no-desk", "--json"])
    out_bench = json.loads(capsys.readouterr().out)
    assert out_bench["proposals"][0]["id"] == "route-verified-agy"

    diag.main(["review", "--since", "7d", "--no-desk", "--json"])
    out_diag = json.loads(capsys.readouterr().out)
    assert out_diag["proposals"][0]["id"] == "route-verified-agy"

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
