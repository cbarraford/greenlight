"""Tests for scripts/bench.py (diag.py bench) and dash.py stats: the harness scorecard, spend, dwell and retry hotspots,
from a synthetic trail in a tempdir GREENLIGHT_HOME."""
import contextlib
import json
import os
import time

import pytest

import audit
import bench
import conflict_radar
import dash
import decisions as decisions_mod
import diag
import fullsend
import orchestrate
import ws_state

NOW = 1_800_000_000.0
DAY = 86400
WS1, WS2, WS3 = "a1b2c3d4e5", "b1b2c3d4e5", "c1b2c3d4e5"
WT1, WT2, WT3 = "d1b2c3d4e5", "e1b2c3d4e5", "f1b2c3d4e5"
MR1, MR2 = "aa11bb22cc", "bb11bb22cc"
REPO_A, REPO_B = "ab12cd34ef", "ba12cd34ef"


def ev(ts, kind, **f):
    return {"ts": NOW - ts, "v": "abc1234", "comp": "t", "pid": 1, "kind": kind, **f}


def dispatch(ts, ws, wt, mr, repo, step, harness):
    return ev(ts, "orch", did="dispatched", ws_h=ws, wt_h=wt, mrid_h=mr, repo_h=repo, step=step, harness=harness)


def write(f, recs):
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(json.dumps(r) + "\n" for r in recs))


@pytest.fixture()
def home(gl_home, monkeypatch):
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")  # never the real app's log
    monkeypatch.setattr(diag, "_leak", False)
    return gl_home


def trail():
    """Two harnesses on two repos: claude passes audit first time and merges in 2 rounds; codex retries threads twice."""
    return [
        dispatch(9 * 3600, WS1, WT1, MR1, REPO_A, "ci_green", "claude"),
        ev(8.5 * 3600, "audit", op="gate", gate="push", verdict="pass", wt_h=WT1, repo_h=REPO_A, harness="claude", ok=True, secs=40),
        ev(8 * 3600, "verify", mr_h=MR1, repo_h=REPO_A, verdict="pass", round=0, score=4.5),
        ev(7 * 3600, "step_move", ws_h=WS1, repo_h=REPO_A, step="ci_green", to="threads", secs=1200),
        dispatch(6 * 3600, WS1, WT1, MR1, REPO_A, "threads", "claude"),
        ev(5 * 3600, "step_move", ws_h=WS1, repo_h=REPO_A, step="threads", to="done", secs=3600),
        dispatch(9 * 3600, WS2, WT2, MR2, REPO_B, "threads", "codex"),
        ev(8.9 * 3600, "audit", op="gate", gate="push", verdict="blocked", wt_h=WT2, ok=True, secs=30),  # no harness: from the dispatch
        ev(8.8 * 3600, "audit", op="gate", gate="push", verdict="pass", wt_h=WT2, ok=True, secs=30),
        dispatch(8 * 3600, WS2, WT2, MR2, REPO_B, "threads", "codex"),
        dispatch(7 * 3600, WS2, WT2, MR2, REPO_B, "threads", "codex"),
        ev(6.5 * 3600, "verify", mr_h=MR2, repo_h=REPO_B, verdict="fail", round=1, score=2.5),
        ev(6 * 3600, "step_move", ws_h=WS2, repo_h=REPO_B, step="threads", to="approved", secs=7200),
        ev(3 * 3600, "chat_turn", harness="claude", model="opus", ok=True, in_tokens=1000, out_tokens=200, cost_cents=12.5),
        ev(2 * 3600, "chat_turn", harness="codex", model="gpt-5", ok=True, in_tokens=5000, out_tokens=700),
        ev(1 * 3600, "chat_turn", harness="codex", model="gpt-5", ok=True, in_tokens=4000, out_tokens=300, cost_cents=99),  # never priced
        ev(40 * DAY, "chat_turn", harness="claude", model="opus", in_tokens=10 ** 6, cost_cents=5000),  # outside the window
    ]


def runs():
    return [{"name": "nightly", "ts": NOW - 4 * 3600, "status": "ok", "engine": "claude", "model": "sonnet", "in_tokens": 300,
             "out_tokens": 30, "cost_cents": 2.25, "repo_h": REPO_A, "summary": "free text that must never show"},
            {"name": "sweep", "ts": NOW - 3 * 3600, "status": "ok", "engine": "gemini", "model": "pro", "in_tokens": 800, "out_tokens": 80},
            {"name": "tick", "ts": NOW - 3 * 3600, "status": "ok", "engine": "orchestrator"}]


def test_bench_keeps_subscriptions_separate_in_spend_and_scorecard(home):
    a, b = diag.h("a"), diag.h("b")
    events = [
        {**dispatch(60, WS1, WT1, MR1, REPO_A, "ci_green", "claude"), "sub_h": a, "model": "opus"},
        {**dispatch(30, WS2, WT2, MR2, REPO_A, "ci_green", "claude"), "sub_h": b, "model": "opus"},
        ev(20, "chat_turn", harness="claude", model="opus", sub_h=a, in_tokens=10),
        ev(10, "chat_turn", harness="claude", model="opus", sub_h=b, in_tokens=20),
    ]
    ds = bench.dispatches(events)
    spent = bench.spend(events, [{"engine": "claude", "model": "opus", "subscription": "a", "in_tokens": 30},
                                 {"engine": "claude", "model": "opus", "subscription": "b", "in_tokens": 40}])
    assert {(row["sub_h"], row["source"], row["in_tokens"]) for row in spent["rows"]} == {
        (a, "chat", 10), (b, "chat", 20), (a, "automation", 30), (b, "automation", 40),
    }
    cards, steps = bench.scorecard(events, ds, spent["rows"])
    assert {(row["sub_h"], row["dispatches"], row["in_tokens"]) for row in cards} == {(a, 1, 40), (b, 1, 60)}
    assert {(row["sub_h"], row["dispatches"]) for row in steps} == {(a, 1), (b, 1)}


def decisions():
    return [{"id": "q1", "ts": NOW - 6 * 3600, "answered": NOW - 5.5 * 3600, "step": "threads", "repo": "acme/widgets",
             "question": "Resolve the thread or leave it?", "answer": "resolve"},
            {"id": "q2", "ts": NOW - 2 * 3600, "step": "my_private_stage", "repo": "acme/widgets", "question": "Deploy?"}]


def setup(home, rotated=True):
    t = trail()
    if rotated:  # the older half sits in the rotated file: read() merges it back in
        write(diag.path().with_name("events.jsonl.1"), t[:6])
        write(diag.path(), t[6:])
    else:
        write(diag.path(), t)
    write(home / "auto" / "runs.jsonl", runs())
    write(home / "decisions.jsonl", decisions())


def compute(days=30):
    return bench.compute(NOW - days * DAY, now=NOW)


def card(out, harness, model="default"):
    return next(c for c in out["scorecard"] if c["harness"] == harness and c["model"] == model)


def test_scorecard_audit_verify_rounds_retries(home):
    setup(home)
    out = compute()
    cl, cx = card(out, "claude"), card(out, "codex")
    assert out["sources"]["dispatches"] == 5 and out["sources"]["runs"] == 3 and out["sources"]["decisions"] == 2
    assert (cl["dispatches"], cl["workspaces"], cl["retries"]) == (2, 1, 0)
    assert (cx["dispatches"], cx["workspaces"], cx["retries"]) == (3, 1, 2)
    assert cl["audit"] == {"n": 1, "pass_rate": 1.0, "first_n": 1, "first_pass_rate": 1.0}
    assert cx["audit"] == {"n": 2, "pass_rate": 0.5, "first_n": 1, "first_pass_rate": 0.0}  # blocked first, attributed via wt_h
    assert cl["verify"] == {"n": 1, "pass_rate": 1.0, "score_n": 1, "avg_score": 4.5}
    assert cx["verify"] == {"n": 1, "pass_rate": 0.0, "score_n": 1, "avg_score": 2.5}
    assert cl["rounds"] == {"n": 1, "avg": 2.0}  # merged (done) after two dispatches
    assert cx["rounds"] == {"n": 0, "avg": None}  # never reached done: no rounds, and no made-up average


def test_spend_keeps_claude_cost_exact_and_never_prices_others(home):
    setup(home)
    sp = compute()["spend"]
    by = {(r["harness"], r["model"], r["source"]): r for r in sp["rows"]}
    assert by[("claude", "opus", "chat")]["cost_cents"] == 12.5
    assert by[("claude", "sonnet", "automation")]["cost_cents"] == 2.25 and by[("claude", "sonnet", "automation")]["repo_h"] == REPO_A
    assert by[("codex", "gpt-5", "chat")]["cost_cents"] is None  # its cost_cents field is ignored: tokens only
    assert by[("codex", "gpt-5", "chat")]["in_tokens"] == 9000 and by[("codex", "gpt-5", "chat")]["n"] == 2
    assert by[("gemini", "pro", "automation")]["cost_cents"] is None
    assert not any(r["harness"] == "orchestrator" for r in sp["rows"])
    assert sp["claude_usd"] == round((12.5 + 2.25) / 100, 4) and sp["claude_cost_n"] == 2
    assert sp["tokens_by_harness"]["codex"] == {"n": 2, "in_tokens": 9000, "out_tokens": 1000}
    assert all(c["cost_cents"] is None for c in compute()["scorecard"] if c["harness"] != "claude")


def test_window_excludes_old_events(home):
    setup(home)
    assert compute(30)["spend"]["claude_usd"] == round(14.75 / 100, 4)  # the 40-day-old $50 turn isn't in it
    assert compute(60)["spend"]["claude_usd"] == round(5014.75 / 100, 4)


def test_automation_events_used_only_without_runs_jsonl(home):
    write(diag.path(), [ev(100, "automation", engine="claude", model="sonnet", status="ok", in_tokens=10, cost_cents=1.5),
                        ev(100, "automation", status="failed")])  # a tick's failure: no engine, no run
    sp = compute()["spend"]
    assert [(r["harness"], r["n"], r["cost_cents"]) for r in sp["rows"]] == [("claude", 1, 1.5)]
    write(home / "auto" / "runs.jsonl", runs()[:1])
    sp = compute()["spend"]
    assert [(r["harness"], r["cost_cents"]) for r in sp["rows"]] == [("claude", 2.25)]  # runs.jsonl wins; never both


def test_dwell_hotspots_and_asks(home):
    setup(home)
    out = compute()
    steps = {s["step"]: s for s in out["dwell"]["steps"]}
    assert steps["threads"]["n"] == 2 and steps["threads"]["p50"] in (3600, 7200) and steps["threads"]["p95"] == 7200
    assert steps["ci_green"] == {"step": "ci_green", "n": 1, "p50": 1200, "p95": 1200, "asks": 0, "answer": {"n": 0, "p50": None, "p95": None}}
    assert steps["threads"]["asks"] == 1 and steps["threads"]["answer"]["n"] == 1 and steps["threads"]["answer"]["p50"] == 1800
    assert steps["custom"]["asks"] == 1 and steps["custom"]["n"] == 0  # a custom stage name becomes "custom"
    assert out["dwell"]["steps"][0]["step"] == "threads"  # the slowest p95 first
    assert out["hotspots"] == [{"step": "threads", "repo_h": REPO_B, "harness": "codex", "retries": 2, "workspaces": 1, "worst": 3}]


def test_steps_rows_by_harness_step_repo(home):
    setup(home)
    rows = {(r["harness"], r["step"], r["repo_h"]): r for r in compute()["steps"]}
    assert rows[("codex", "threads", REPO_B)]["dispatches"] == 3 and rows[("codex", "threads", REPO_B)]["retries"] == 2
    assert rows[("codex", "threads", REPO_B)]["audit"] == {"n": 2, "pass_rate": 0.5}
    assert rows[("claude", "ci_green", REPO_A)]["verify"]["avg_score"] == 4.5


def test_every_rate_has_its_n(home):
    setup(home)
    out = compute()
    for c in out["scorecard"]:
        assert "n" in c["audit"] and "first_n" in c["audit"] and "n" in c["verify"] and "score_n" in c["verify"] and "n" in c["rounds"]
        for rate, n in ((c["audit"]["pass_rate"], c["audit"]["n"]), (c["verify"]["avg_score"], c["verify"]["score_n"]),
                        (c["rounds"]["avg"], c["rounds"]["n"])):
            assert (rate is None) == (n == 0)


def test_output_is_hashed_and_free_of_text(home):
    setup(home)
    blob = json.dumps(compute())
    for private in ("acme/widgets", "free text", "Resolve the thread", "my_private_stage", "nightly", "Deploy?"):
        assert private not in blob


def test_empty_trail(home):
    out = compute()
    assert out["scorecard"] == [] and out["steps"] == [] and out["hotspots"] == [] and out["dwell"]["steps"] == []
    assert out["spend"]["rows"] == [] and out["spend"]["claude_usd"] is None and out["sources"]["events"] == 0


def test_bad_lines_are_skipped(home):
    diag.path().parent.mkdir(parents=True, exist_ok=True)
    diag.path().write_text('not json\n{"ts": "x", "kind": "orch"}\n[1]\n' + json.dumps(dispatch(10, WS1, WT1, MR1, REPO_A, "plan", "claude")) + "\n")
    (home / "auto").mkdir(exist_ok=True)
    (home / "auto" / "runs.jsonl").write_text('{"ts": "bad"}\nnope\n')
    assert card(compute(), "claude")["dispatches"] == 1


def test_cli_json(home, capsys, monkeypatch):
    write(diag.path(), [ev(-time.time() + NOW + 60, "chat_turn", harness="claude", model="opus", in_tokens=5, cost_cents=1.0)])
    diag.main(["bench", "--since", "1d", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["spend"]["claude_cost_n"] == 1 and out["days"] == 1.0


def test_event_helpers(home):
    assert diag.step_token("threads") == ("threads", None)
    tok, hh = diag.step_token("secret_stage")
    assert tok == "custom" and diag.HASH.fullmatch(hh)
    assert diag.step_token("") == (None, None)
    assert diag.harness_env({"CLAUDECODE": "1"}) == "claude"
    assert diag.harness_env({"CODEX_THREAD_ID": "x"}) == "codex"
    assert diag.harness_env({}) is None
    assert diag.REMOTE_RE.search("git@" + "gitlab.com:acme/widgets.git")[1] == "acme/widgets"
    assert diag.REMOTE_RE.search("https://github.com/octo/greenlight")[1] == "octo/greenlight"
    assert diag.repo_of(None) is None and diag.repo_of(str(home / "nope")) is None


def test_step_move_event(home):
    tr = [{"ts": NOW - 100, "from": "4.1 threads/agent", "to": "4.3 threads/me"},
          {"ts": NOW - 500, "from": "3.2 ci_green/ci", "to": "4.1 threads/agent"},
          {"ts": NOW - 900, "from": None, "to": "3.2 ci_green/ci"}]
    assert ws_state.step_since(tr, "threads") == NOW - 500
    ws_state.emit_step_move({"name": "ws", "project": "acme/widgets", "path": str(home)}, tr, "4.3 threads/me", "4.5 approved/me", NOW)
    ws_state.emit_step_move({"name": "ws", "project": "acme/widgets"}, [], "4.3 my_stage/me", "5.3 done/done", NOW)
    e1, e2 = [json.loads(x) for x in diag.path().read_text().splitlines()]
    assert e1["kind"] == "step_move" and e1["step"] == "threads" and e1["to"] == "approved" and e1["secs"] == 500
    assert e1["ws_h"] == diag.h("ws") and e1["repo_h"] == diag.h("acme/widgets") and e1["wt_h"] == diag.h(os.path.realpath(str(home)))
    assert e2["step"] == "custom" and diag.HASH.fullmatch(e2["step_h"]) and e2["to"] == "done" and "secs" not in e2
    assert "acme" not in diag.path().read_text()


def test_full_send_flow_reconciles_one_clock_through_restarts(home, monkeypatch):
    """Replay #651's conflict-stage and published-head durations. The split into waits and work is synthetic."""
    row: dict = {"name": "private-card", "project": "private-repo", "path": str(home), "_fs_generation": "private-handoff",
                 "mr": {"iid": 7, "sha": "private-head", "target_branch": "private-target"}, "agent": {"state": "done"}}
    card = ws_state.blank(row["name"])
    row.update(branch="private-branch", forge="github")
    card["conflict_recovery"] = {"key": conflict_radar.assignment(row, row["_fs_generation"]), "attempts": 2, "repeats": 1}
    start = int(NOW) - 38 * 3600
    t = start

    def tick(elapsed, state, **extra):
        nonlocal card, t
        t = start + elapsed
        monkeypatch.setattr(time, "time", lambda: t)
        ws_state.record_flow(card, {**row, **extra}, state, t)
        ws_state.save(card)
        card = ws_state.load(row["name"])

    def publish(at, previous, head, iid=None):
        monkeypatch.setattr(time, "time", lambda: at)
        audit.save(row["path"], previous, {"new_sha": head, "iid": iid, "project": row["project"], "forge": row["forge"],
                                            "source": row["branch"], "target": row["mr"]["target_branch"]}, action="push")

    publish(start - (135947 - 124825), "private-head", "private-head")
    tick(0, "conflicts")
    tick(60, "working", _flow_launch="build")
    tick(100, "publish", _unpublished=True, agent={"state": "done", "state_since": (start + 90) * 1000})
    tick(180, "audit")
    tick(220, "approval")
    tick(220, "approval")  # repeated scans, one observation
    tick(400, "sibling")
    tick(124745, "working", _flow_launch="push")
    assert start + 124825 - card["flow"]["published"] == 135947
    publish(start + 124825, "private-head", "another-head", 7)
    row["mr"].update(sha="another-head", ci_phase="ci_queued")
    tick(124845, "ci")
    row["mr"]["ci_phase"] = "ci_running"
    tick(125045, "ci")
    tick(125645, "verify")
    tick(125745, "working", _flow_launch="verify")
    tick(125945, "human")
    row["mr"]["verify"] = {"verdict": "fail", "phase": "verify", "stale": True}
    tick(126545, "working", _flow_launch="verify")
    tick(126845, "done")
    result = compute()["full_send"]
    flow = card["flow"]
    assert flow["seconds"] == result["seconds"] == {
        "conflicts": 60, "working": 630, "publish": 90, "audit": 40, "approval": 180, "sibling": 124345,
        "ci_queued": 200, "ci_running": 600, "verify": 100, "human": 600,
    }
    assert sum(flow["seconds"].values()) == result["elapsed_secs"] == t - start
    assert result["unpublished_secs"] == flow["unpublished_secs"] == 124725
    assert result["decision_secs"] == 780 and result["workspaces"] == 1
    assert result["publication_age_secs"] == {"n": 1, "p50": 2020, "p95": 2020}
    assert result["attempts"] == 2 and result["repeats"] == 1
    assert flow["rounds"] == result["rounds"] == {"initial": 1, "after_fix": 1}
    assert flow["published"] == start + 124825 and not flow.get("unpublished_since")
    assert all(word not in diag.path().read_text() for word in ("private", "another-head", str(home), "dropped"))
    assert len([e for e in card["activity"] if e["kind"] == "published"]) == 1
    assert bench.compute(t - 600, now=t)["full_send"]["seconds"] == {"human": 300, "working": 300}
    tick(126910, "done")  # completed work stops accruing time
    assert sum(card["flow"]["seconds"].values()) == 126845
    tick(126920, "verify", _fs_generation="another-handoff")
    assert card["flow"]["seconds"] == {} and not card["flow"].get("published")
    assert card["flow"]["attempts"] == card["flow"]["repeats"] == 0


@pytest.mark.parametrize("ending", ["merged", "closed", "withdrawn", "replaced", "removed"])
def test_end_handoff_closes_work_even_if_steward_stays_on(home, monkeypatch, ending):
    row = {"path": str(home), "id": "wt", "name": "one", "card": "one", "mr": {"iid": 3, "sha": "tip"},
           "agent": {"state": "working"}}
    card = ws_state.blank("one") | {"id": "wt", "steward": True}
    monkeypatch.setattr(time, "time", lambda: 1000)
    entry, _ = fullsend.set_member(row["path"], "one", "one", True, prev_steward=True, wid="wt")
    ws_state._observe_steward(card, row, 3, 3, "tip", "main")
    ws_state.save(card)
    monkeypatch.setattr(time, "time", lambda: 1075)
    if ending == "withdrawn":
        fullsend.set_member(row["path"], "one", "one", False)
    elif ending == "replaced":
        fullsend.set_member(row["path"], "one", "one", True, wid="new-wt")
    elif ending == "removed":
        assert fullsend.remove_if_same(row["path"], entry)
    else:
        row["mr"]["state"] = ending
        assert fullsend.prune([row])
    saved = ws_state.load("one")
    assert saved["steward"] and saved["flow"]["state"] == "done"
    assert saved["flow"]["seconds"] == {"working": 75}
    assert bench.compute(0, now=1200)["full_send"]["elapsed_secs"] == 75
    assert bench.compute(0, now=1200)["full_send"]["assignments"]["closed"] == int(ending in ("closed", "replaced"))


def test_full_send_agent_completion_excludes_waiting_and_stale_dispatch(home, monkeypatch):
    row: dict = {"name": "held", "project": "widgets", "path": str(home), "mr": {"iid": 2, "sha": "abc"},
                 "_fs_generation": "same", "agent": {"state": "working"}}
    card = ws_state.blank("held")
    card.update(steward=True, dispatches=[{"ts": 100, "agent": "claude", "step": "verified"}])
    for t, agent, state in [(100, "working", "working"), (170, "waiting", "human"), (230, "working", "working"),
                            (310, "done", "verify"), (710, "working", "working"), (715, "done", "verify")]:
        monkeypatch.setattr(time, "time", lambda t=t: t)
        row["agent"]["state"] = agent
        ws_state._observe_steward(card, row, 2, 2, "abc", "main")
        ws_state.record_flow(card, row, state, t)
    assert [e["secs"] for e in card["activity"] if e["kind"] == "agent_done"] == [5, 150]
    assert card["flow"]["seconds"]["working"] == 155
    assert card["flow"]["windows"] == [[100, "working"], [170, "human"], [230, "working"], [310, "verify"],
                                        [710, "working"], [715, "verify"]]
    row["mr"]["sha"] = "changed"
    ws_state.record_flow(card, row, "other", 730)
    assert card["flow"]["published"] == 730


def test_scans_without_planner_stop_agent_time_and_restore_after_idle(home, monkeypatch):
    row = {"path": str(home), "id": "wt", "name": "x", "mr": {"iid": 2, "sha": "abc"}}
    fullsend.set_member(row["path"], "x", "x", True, wid="wt")
    card = ws_state.blank("x") | {"steward": True}
    # A scan can land well before the next planner tick, or be the only observation before restart.
    for t, agent, since in [(100, "working", 98), (180, "waiting", 170), (240, "working", 230),
                            (325, "done", 310), (720, "working", 710), (800, "done", 740)]:
        monkeypatch.setattr(time, "time", lambda t=t: t)
        row["agent"] = {"state": agent, "state_since": since * 1000}
        ws_state._observe_steward(card, row, 2, 2, "abc", "main")
        ws_state.save(card)
        card = ws_state.load("x")
    assert [e["secs"] for e in card["activity"] if e["kind"] == "agent_done"] == [30, 150]
    assert card["flow"]["seconds"] == {"working": 180, "human": 60, "other": 460}
    assert bench.compute(0, now=800)["full_send"]["seconds"] == card["flow"]["seconds"]


def test_full_send_dashboard_scopes_flow_to_handoff_and_pr(home):
    row = {"path": str(home), "name": "one", "id": "wt", "mr": {"iid": 2, "sha": "private"}}
    card = ws_state.blank("one")
    member, _ = fullsend.set_member(str(home), "one", "one", True, wid="wt")
    ws_state.record_flow(card, row | {"_fs_generation": member["generation"]}, "ci", 800)
    projected = dash._full_send_fields(row, fullsend.members(), card)["full_send_flow"]
    assert projected["state"] == "ci" and not {"sha", "generation", "work_base"}.intersection(projected)
    assert projected["windows"] == [[800, "ci"]]
    assert "full_send_flow" not in dash._full_send_fields(row | {"mr": {"iid": 9}}, fullsend.members(), card)
    fullsend.set_member(str(home), "one", "one", False)
    fullsend.set_member(str(home), "one", "one", True, wid="wt")
    assert "full_send_flow" not in dash._full_send_fields(row, fullsend.members(), card)


def test_verifier_timing_uses_accepted_dispatch_and_last_working_spell(home, monkeypatch):
    row = {"path": str(home), "name": "sample", "card": "sample", "id": "wt",
           "next": {"step": "verified", "owner": "agent", "action": "verify"},
           "mr": {"iid": 1, "sha": "a"}, "agent": {"state": "done"}}
    fullsend.set_member(row["path"], "sample", "sample", True, wid="wt")
    ws_state.save(ws_state.blank("sample") | {"id": "wt", "steward": True})
    t = 100
    monkeypatch.setattr(time, "time", lambda: t)
    sig = orchestrate.sig(row)
    assignment = orchestrate.record_dispatch(row, sig)
    assert not ws_state.load("sample").get("flow")
    assert orchestrate.record_dispatch(row, sig, "codex", expected=assignment)
    assert ws_state.load("sample")["flow"]["rounds"] == {"initial": 1}
    for t, state, since in [(200, "working", 190), (215, "done", 210)]:
        row["agent"] = {"state": state, "state_since": since * 1000 + 375}
        card = ws_state.load("sample")
        ws_state._observe_steward(card, row, 1, 1, "a", "main")
        ws_state.save(card)
    assert card["flow"]["windows"] == [[100, "other"], [190, "working"], [210, "other"]]
    assert [e["secs"] for e in card["activity"] if e["kind"] == "agent_done"] == [20]
    assert bench.compute(0, now=t)["full_send"]["seconds"] == card["flow"]["seconds"] == {"other": 95, "working": 20}


def test_planner_clock_resists_stale_handoff_and_reports_open_wait(home, monkeypatch):
    row = {"path": str(home), "name": "one", "card": "one", "id": "wt", "_deferred": "deferred: sibling",
           "next": {"step": "ci_green", "owner": "ci", "action": "wait"}, "mr": {"iid": 1, "sha": "a"}}
    t = 90
    monkeypatch.setattr(time, "time", lambda: t)
    first, _ = fullsend.set_member(str(home), "one", "one", True, wid="wt")
    sig = orchestrate.sig(row)
    assignment = orchestrate.record_dispatch(row, sig)
    fullsend.set_member(str(home), "one", "one", False)
    member, _ = fullsend.set_member(str(home), "one", "one", True, wid="wt")
    t = 100
    action = {"do": "skip", "why": row["_deferred"], "generation": member["generation"]}
    orchestrate.act_one(row, "one", action, {})
    assert ws_state.load("one")["flow"]["state"] == "sibling"
    assert bench.compute(0, now=160)["full_send"]["seconds"] == {"sibling": 60}
    assert bench.compute(140, now=160)["full_send"]["seconds"] == {"sibling": 20}
    t = 200
    orchestrate.act_one(row, "one", action, {})
    t = 201
    orchestrate._record_wait(row | {"_fs_generation": first["generation"]}, {"do": "skip"})
    orchestrate.record_dispatch(row, sig, "codex", expected=assignment)
    card = ws_state.load("one")
    assert card["flow"]["generation"] == member["generation"]
    assert card["flow"]["seconds"] == {"sibling": 100} and card["full_send_wait"]["state"] == "sibling"


def test_bench_refunds_never_cancel_another_workspace(home):
    events = [{"kind": "flow", "ws_h": ws, "ts": ts, "attempts": n, "repeats": n, "to": "done"}
              for ws, ts, n in ((WS1, 9, 1), (WS2, 11, 1), (WS1, 12, -1))]
    write(diag.path(), events)
    for start in (0, 10):
        result = bench.compute(start, now=13)["full_send"]
        assert result["attempts"] == result["repeats"] == 1


def test_publication_receipt_must_be_newer_than_last_observed_head(home, monkeypatch):
    row = {"path": str(home), "branch": "topic", "forge": "github", "project": "example", "_fs_generation": "g",
           "mr": {"iid": 3, "sha": "a", "target_branch": "main"}}
    card = ws_state.blank("sample")
    ws_state.record_flow(card, row, "audit", 100)
    monkeypatch.setattr(time, "time", lambda: 150)
    audit.save(str(home), "a", {"new_sha": "b", "iid": 3, "source": "topic", "forge": "github",
                              "project": "example", "target": "main"}, action="push")
    row["mr"]["sha"] = "b"
    ws_state.record_flow(card, row, "ci", 200)
    assert bench.compute(0, now=250)["full_send"]["publication_age_secs"]["p50"] == 100
    row["mr"]["sha"] = "a"
    ws_state.record_flow(card, row | {"_unpublished": True}, "publish", 300)
    row["mr"]["sha"] = "b"
    ws_state.record_flow(card, row | {"_unpublished": False}, "ci", 400)
    assert card["flow"]["published"] == 400 and card["flow"]["unpublished_secs"] == 100


def test_first_receipt_closes_only_observed_unpublished_seconds(home, monkeypatch):
    row = {"path": str(home), "branch": "topic", "forge": "github", "project": "example", "_fs_generation": "g"}
    card = ws_state.blank("sample")
    ws_state.record_flow(card, row | {"_unpublished": True}, "publish", 100)
    assert bench.compute(110, now=120)["full_send"]["unpublished_secs"] == 10
    monkeypatch.setattr(time, "time", lambda: 130)
    audit.save(str(home), "tip", {"new_sha": "tip", "source": "topic", "forge": "github",
                                   "project": "example", "target": "main"}, action="push")
    ws_state.record_flow(card, row | {"mr": {"iid": 3, "sha": "tip", "target_branch": "main"}}, "ci", 200)
    assert "unpublished_since" not in card["flow"]
    assert card["flow"]["unpublished_secs"] == bench.compute(0, now=210)["full_send"]["unpublished_secs"] == 30
    assert bench.compute(110, now=210)["full_send"]["unpublished_secs"] == 20


def test_dispatch_diag_attribution(home):
    row = {"project": "acme/widgets", "path": str(home), "mr": {"iid": 7}}
    d = orchestrate._dispatch_diag({"did": "dispatched codex (rereview)", "model": "openai/gpt-5.5"}, row)
    assert d == {"harness": "codex", "model": "openai:gpt-5.5", "repo_h": diag.h("acme/widgets"),
                 "wt_h": diag.h(os.path.realpath(str(home))), "mrid_h": diag.h("acme/widgets#7")}
    assert orchestrate._dispatch_diag({"did": "dispatched codex"}, None) == {"harness": "codex", "model": None}
    assert orchestrate._dispatch_diag({"did": "dispatched someone-else", "model": "opus"}, None) == {"harness": None, "model": None}
    assert orchestrate._dispatch_diag({"did": "ran glab mr merge"}, None) == {"harness": None, "model": None}


def test_dash_stats_resolves_repo_names(home, monkeypatch):
    monkeypatch.setattr(decisions_mod, "STATE", home)
    setup(home)
    (home / "last.json").write_text(json.dumps({"rows": [{"project": "acme/widgets"}]}))
    (home / "repos.json").write_text(json.dumps(["/tmp/archived-repo"]))
    monkeypatch.setattr(diag, "repo_of", lambda p: "acme/archived" if p == "/tmp/archived-repo" else None)
    real = bench.compute
    monkeypatch.setattr(bench, "compute", lambda after: real(NOW - 7 * DAY, now=NOW))
    out = dash.stats("7d")
    assert out["window"] == "7d"
    assert {r.get("repo") for r in out["hotspots"]} == {None}  # REPO_B is a synthetic hash: no name for it
    names = dash._repo_names()
    assert names[diag.h("acme/widgets")] == "acme/widgets"
    assert names[diag.h("acme/archived")] == "acme/archived"
    with pytest.raises(KeyError):
        dash.stats("1y")


def test_missing_ws_hash_not_counted_as_retry_or_hotspot(home):
    write(diag.path(), [
        dispatch(300, None, WT1, MR1, REPO_A, "threads", "codex"),
        dispatch(200, None, WT2, MR2, REPO_A, "threads", "codex"),
    ])
    out = compute()
    cx = card(out, "codex")
    assert cx["dispatches"] == 2 and cx["retries"] == 0 and cx["workspaces"] == 0
    assert out["hotspots"] == []


def test_nonfinite_and_negative_values_are_ignored(home):
    diag.path().parent.mkdir(parents=True, exist_ok=True)
    diag.path().write_text(
        f'{{"ts": {NOW - 60}, "kind": "chat_turn", "harness": "claude", "model": "opus", "in_tokens": NaN, "out_tokens": -5, "cost_cents": Infinity}}\n'
        f'{{"ts": {NOW - 50}, "kind": "step_move", "ws_h": "{WS1}", "step": "threads", "to": "done", "secs": -10}}\n'
        f'{{"ts": {NOW - 40}, "kind": "step_move", "ws_h": "{WS1}", "step": "threads", "to": "done", "secs": 120}}\n'
    )
    out = compute()
    row = out["spend"]["rows"][0]
    assert row["in_tokens"] == 0 and row["out_tokens"] == 0 and row["cost_cents"] is None and row["cost_n"] == 0
    assert out["dwell"]["steps"][0]["n"] == 1 and out["dwell"]["steps"][0]["p50"] == 120
    assert json.loads(json.dumps(out, allow_nan=False))  # strictly valid JSON


def test_bench_main_cli(home, capsys):
    write(diag.path(), [ev(-time.time() + NOW + 60, "chat_turn", harness="claude", model="opus", in_tokens=10, cost_cents=2.0)])
    bench.main(["--since", "1d"])
    out = json.loads(capsys.readouterr().out)
    assert out["spend"]["claude_cost_n"] == 1


def test_bench_reports_repeats_per_kind_and_stays_private(home, capsys, monkeypatch):
    """Issue #638 Done-when: diag.py bench reports repeats per kind, covering both deduped pings and post-answer loops."""
    import greenlight

    monkeypatch.setattr(decisions_mod, "STATE", home)
    monkeypatch.setattr(greenlight, "STATE", home)
    row = {"id": "wt-rep", "name": "rep-ws", "project": "acme/widgets",
           "mr": {"ref": "!5", "role": "author", "sha": "sha1"}, "next": {"step": "ci_green", "owner": "agent", "action": "fix ci"}}
    (home / "last.json").write_text(json.dumps({"rows": [row]}))

    # 3 pings at 3 shas -> 1 record with asked=3 (2 deduped)
    greenlight.ping("rep-ws: stuck 1\nOptions: dispatch again | leave it", key="@stuck:r:1", ws=["wt-rep"], kind="agent-stuck")
    row["mr"]["sha"] = "sha2"
    (home / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.ping("rep-ws: stuck 2\nOptions: dispatch again | leave it", key="@stuck:r:2", ws=["wt-rep"], kind="agent-stuck")
    row["mr"]["sha"] = "sha3"
    (home / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.ping("rep-ws: stuck 3\nOptions: dispatch again | leave it", key="@stuck:r:3", ws=["wt-rep"], kind="agent-stuck")

    # User answers -> situation comes back -> re-asked with repeat=1 (1 reasked)
    decisions_mod.heard('(Replying to your question: "rep-ws: stuck 1")\ndispatch again')
    greenlight.ping("rep-ws: stuck 4\nOptions: dispatch again | leave it", key="@stuck:r:4", ws=["wt-rep"], kind="agent-stuck")

    # Another kind with 1 dedupe, and a third kind with 0 repeats (excluded from repeats list)
    greenlight.ping("rep-ws: merge?\nOptions: merge | hold", key="@merge:1", ws=["wt-rep"], kind="merge-held")
    greenlight.ping("rep-ws: merge?\nOptions: merge | hold", key="@merge:2", ws=["wt-rep"], kind="merge-held")
    greenlight.ping("rep-ws: ready?\nOptions: mark ready | keep draft", key="@draft:1", ws=["wt-rep"], kind="keep-draft")

    # Inject a non-token kind, malformed numeric fields, and an older record deduped inside the window (`last_ts`)
    now = int(time.time())
    with (home / "decisions.jsonl").open("a") as fh:
        fh.write(json.dumps({"id": "bad", "ts": now, "kind": "secret free text", "asked": 2, "repeat": 1}) + "\n")
        fh.write(json.dumps({"id": "bad2", "ts": now, "kind": "keep-draft", "asked": -5, "repeat": True}) + "\n")
        fh.write(json.dumps({"id": "old-deduped", "ts": now - 5 * DAY, "last_ts": now, "step": "threads",
                             "kind": "review-verdict", "asked": 4, "repeat": 0}) + "\n")

    capsys.readouterr()
    diag.main(["bench", "--since", "1d", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["repeats"] == [
        {"kind": "agent-stuck", "asks": 2, "deduped": 2, "reasked": 1, "repeats": 3, "max_asked": 3, "max_repeat": 1},
        {"kind": "review-verdict", "asks": 1, "deduped": 3, "reasked": 0, "repeats": 3, "max_asked": 4, "max_repeat": 0},
        {"kind": "unknown", "asks": 1, "deduped": 1, "reasked": 1, "repeats": 2, "max_asked": 2, "max_repeat": 1},
        {"kind": "merge-held", "asks": 1, "deduped": 1, "reasked": 0, "repeats": 1, "max_asked": 2, "max_repeat": 0},
    ]
    assert not any(s["step"] == "threads" for s in out["dwell"]["steps"])  # old record touched by last_ts doesn't skew dwell
    assert "secret free text" not in json.dumps(out)


def test_flow_review_edge_cases(home, monkeypatch):
    # 1. _restore_steward closes open flow even when card["id"] is unset or replaced.
    t = 100
    monkeypatch.setattr(time, "time", lambda: t)
    member, _ = fullsend.set_member(str(home), "ws-idless", "ws-idless", True, wid="wt-old")
    card = ws_state.blank("ws-idless") | {"steward": True}
    ws_state.record_flow(card, {"_fs_generation": member["generation"], "_unpublished": True}, "publish", 100)
    ws_state.save(card)
    t = 160
    fullsend._restore_steward(member, automatic=True)
    saved = ws_state.load("ws-idless")
    assert saved["flow"]["state"] == "done" and saved["flow"]["seconds"] == {"publish": 60}
    assert saved["steward"] is True  # Steward untouched when card["id"] doesn't match entry["id"]
    assert bench.compute(0, now=500)["full_send"]["seconds"] == {"publish": 60}

    # 2. record_flow closes the prior open flow before resetting on iid or generation change.
    card2 = ws_state.blank("ws-switch")
    ws_state.record_flow(card2, {"_fs_generation": "g1", "mr": {"iid": 1, "sha": "a"}}, "ci", 200)
    ws_state.record_flow(card2, {"_fs_generation": "g1", "mr": {"iid": 2, "sha": "b"}}, "working", 245)
    assert card2["flow"]["iid"] == 2 and card2["flow"]["state"] == "working"
    assert bench.compute(0, now=245)["full_send"]["seconds"]["ci"] == 45

    # 3. A new published head without a receipt clears unpublished_since when _unpublished is None.
    card3 = ws_state.blank("ws-pub")
    row = {"path": str(home), "branch": "feat", "forge": "github", "project": "o/r", "_fs_generation": "g3",
           "mr": {"iid": 9, "sha": "s1", "target_branch": "main"}}
    ws_state.record_flow(card3, row | {"_unpublished": True}, "publish", 300)
    assert card3["flow"]["unpublished_since"] == 300
    row["mr"]["sha"] = "s2"
    ws_state.record_flow(card3, row, "ci", 350)  # _unpublished omitted (None), manual push (no receipt)
    assert "unpublished_since" not in card3["flow"] and card3["flow"]["unpublished_secs"] == 50
    ws_state.record_flow(card3, row, "ci", 450)
    assert card3["flow"]["unpublished_secs"] == 50


def test_bench_skips_lone_surrogate_in_decision_repo_or_step(home):
    # Issue #678: a lone surrogate in repo or custom step (or outcome attribution fields) must not crash bench.compute(0).
    t = 1_700_000_000
    (home / "decisions.jsonl").write_text("\n".join([
        '{"id":"d1","ts":1700000000,"answered":1700000060,"step":"ci_green","kind":"ci_green","repo":"acme/\\ud800","repeat":2}',
        '{"id":"d2","ts":1700000010,"answered":1700000070,"step":"custom_\\ud800","kind":"ci_green","repo":"acme/widgets","repeat":1}',
        '{"id":"d3","ts":1700000020,"answered":1700000080,"step":"ci_green","kind":"ci_green","repo":"acme/widgets","workspace":"ws\\ud800","outcome":"advanced"}',
        json.dumps({"id": "d4", "ts": t + 30, "answered": t + 90, "step": "ci_green", "kind": "ci_green",
                    "repo": "acme/widgets", "repeat": 3, "outcome": "merged"}),
    ]) + "\n")
    out = bench.compute(0, now=t + 200)
    assert [r["step"] for r in out["dwell"]["steps"]] == ["ci_green"]
    assert out["dwell"]["steps"][0]["asks"] == 2  # d3 and d4 kept; d1 (bad repo) and d2 (bad step) skipped
    assert out["repeats"] == [{"kind": "ci_green", "asks": 2, "deduped": 0, "reasked": 1, "repeats": 1, "max_asked": 1, "max_repeat": 3}]
    assert out["outcomes"]["by_kind"][0]["n"] == 2
    assert out["outcomes"]["by_kind"][0]["merged"] == 1
    assert out["outcomes"]["by_kind"][0]["advanced"] == 1

    # A lone-surrogate repo on a scored record must fail closed to "unknown" rather than matching another repo's workspace.
    (home / "diag").mkdir(exist_ok=True)
    (home / "diag" / "events.jsonl").write_text(json.dumps({
        "ts": t - 10, "kind": "orch", "did": "dispatched", "harness": "claude",
        "ws_h": diag.h("shared-ws"), "repo_h": diag.h("other/repo"), "step": "ci_green",
    }) + "\n")
    (home / "decisions.jsonl").write_text(
        '{"id":"d5","ts":1700000000,"answered":1700000060,"step":"ci_green","kind":"ci_green",'
        '"repo":"acme/\\ud800","workspace":"shared-ws","outcome":"merged"}\n'
    )
    out2 = bench.compute(0, now=t + 200)
    assert [r["harness"] for r in out2["outcomes"]["by_harness"]] == ["unknown"]


def test_merge_latency_by_handoff(home, monkeypatch):
    row = {"id": "wt", "path": str(home), "name": "one", "card": "one",
           "mr": {"iid": 5, "state": "merged", "merged_at": "1970-01-01T00:02:00Z"}}
    monkeypatch.setattr(time, "time", lambda: 90)
    fullsend.set_member(str(home), "one", "one", True)
    fullsend.set_member(str(home), "one", "one", False)
    monkeypatch.setattr(time, "time", lambda: 100)
    member, _ = fullsend.set_member(str(home), "one", "one", True)
    diag.event("flow", generation_h=diag.h(member["generation"]), ts=115, ready=True, observed=105)
    monkeypatch.setattr(time, "time", lambda: 130)
    fullsend.prune([row])
    fullsend.set_member(str(home), "one", "one", True)
    row["mr"].pop("merged_at")
    fullsend.prune([row])
    fullsend.set_member(str(home), "one", "one", True)
    stats = bench.compute(80, now=150)["full_send"]["assignments"]
    assert stats["withdrawn"] == stats["missing_evidence"] == stats["merged"] == 1
    assert stats["enrollment_to_merge_secs"]["p90"] == stats["open_age_secs"]["p50"] == 20
    assert stats["observed_to_merge_secs"]["p50"] == 15
    assert stats["ready_to_merge_secs"]["p50"] == 5


def test_concurrent_tryouts():
    job = {"kind": "tryout", "op": "run", "secs": 10, "wait_secs": 4}
    gate = {"kind": "local_gate", "tree_h": "a", "name_h": "b", "cached": False, "secs": 2, "ts": 7}
    stats = bench.full_send([dict(job, ts=10), dict(job, ts=13), gate, gate, dict(gate, cached=True)], 0, 15)["fleet"]
    assert stats["tryout_wall_secs"] == 13
    assert stats["queue_secs"]["p50"] == 4 and stats["non_queue_secs"]["p50"] == 6
    assert stats["repeated_local_gates"] == 1


def test_cleanup_merge_and_flow_before_window(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 10)
    entry, _ = fullsend.set_member(str(home), "example", "example", True)
    row = {"_fs_generation": entry["generation"], "mr": {"iid": 2}}
    card = ws_state.blank("example")
    for at in (20, 30):
        ws_state.record_flow(card, dict(row, _flow_launch="verify"), "working", at)
    ws_state.record_flow(card, dict(row, next={"step": "merge", "owner": "me"}), "other", 35)
    ws_state.record_flow(card, row, "other", 36)
    ws_state.record_flow(card, dict(row, next={"step": "merge", "owner": "greenlight"}), "other", 36)
    ws_state.save(card)
    assert bench.compute(25, now=40)["full_send"]["assignments"]["open_age_secs"]["p50"] == 30
    monkeypatch.setattr(time, "time", lambda: 60)
    assert fullsend.remove_if_same(str(home), entry, merged_ms=50000)
    stats = bench.compute(25, now=70)["full_send"]["assignments"]
    assert stats["verify_retries"]["p50"] == 1 and stats["single_verify_merges"] == 0
    assert stats["observed_to_merge_secs"]["p50"] == 30 and stats["ready_to_merge_secs"]["p50"] == 14
    assert stats["merged"] == 1 and stats["merges_per_hour"] == 80


def test_repeated_gate_emission(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100.9999)
    import local_gates
    monkeypatch.setattr(local_gates, "tracked_tree", lambda _: "clean")
    gate = {"name": "unit", "cmd": "true", "timeout": 5}
    for base in ("a", "a", "b"):
        local_gates.run_gate(gate, home, "tree", "push", base, None)
    diag.event("audit", op="gate", secs=4)
    stats = bench.compute(0)["full_send"]["fleet"]
    assert stats["repeated_local_gates"] == 1 and stats["audit_gate_secs"]["p95"] == 4


@pytest.mark.parametrize("queued", [False, True])
def test_auto_merge_waits_for_forge_timestamp(home, monkeypatch, queued):
    monkeypatch.setattr(time, "time", lambda: 100)
    fullsend.set_member(str(home), "one", "one", True, wid="wt")
    row = {"path": str(home), "id": "wt", "project": "demo", "forge": "github", "mr": {"iid": 2}, "next": {"step": "merge"}}
    monkeypatch.setattr(time, "time", lambda: 150)
    monkeypatch.setattr(orchestrate, "guard_merge", lambda _, cmd, *_args: (cmd, None))
    monkeypatch.setattr(orchestrate, "run_cmd", lambda _: (True, "ok"))
    monkeypatch.setattr(orchestrate, "_stop_merged_agents", lambda *_, **kw: None)
    monkeypatch.setattr(orchestrate.greenlight, "note", lambda *_: None)
    monkeypatch.setattr(orchestrate.greenlight, "run", lambda *_, **kw: '{"state":"open"}' if queued else '{"merged_at":"1970-01-01T00:02:00Z"}')
    orchestrate._act_cmd(row, "one", {"cmd": ["gh", "pr", "merge", "2"], "action": "merge"}, "one", "#2", {}, [])
    if queued:
        assert fullsend.member(str(home))
        row["mr"].update(state="merged", merged_at="1970-01-01T00:02:00Z")
        assert fullsend.prune([row])
    assert bench.compute(0, now=160)["full_send"]["assignments"]["enrollment_to_merge_secs"]["p50"] == 20


def test_rounded_slot_wait():
    job = {"kind": "tryout", "ts": 4, "op": "run", "secs": 1.98, "wait_secs": 2}
    assert bench.full_send([job], 0, 5)["fleet"]["non_queue_secs"]["p50"] == 0


def test_incomplete_gate_identity():
    event = {"kind": "local_gate", "ts": 1, "cached": False, "secs": 1, "tree_h": WS1}
    assert bench.full_send([event, event], 0, 2)["fleet"]["repeated_local_gates"] == 0


def test_cleanup_closed(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100)
    import cleanup
    entry, _ = fullsend.set_member(str(home), "one", "one", True)
    monkeypatch.setattr(cleanup, "_has_real_dirty", lambda *_, **kw: False)
    monkeypatch.setattr(cleanup, "in_use", lambda *_: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *_, **kw: None)
    wt = {"path": str(home), "agents": []}
    cleanup._evaluate_removable(wt, None, str(home), set(), [{"state": "closed"}], "closed")
    assert fullsend.remove_if_same(str(home), entry, closed=wt["closed"])
    stats = bench.compute(0)["full_send"]["assignments"]
    assert stats["closed"] == 1 and stats["missing_evidence"] == 0


def test_fullsend_off_after_scan_loss_counts_withdrawn(home, tmp_path):
    ws_scanned, ws_dropped = tmp_path / "ws-scanned", tmp_path / "ws-dropped"
    ws_scanned.mkdir()
    ws_dropped.mkdir()
    rows = [
        {"id": "wt-a", "name": "ws-scanned", "card": "ws-scanned", "path": str(ws_scanned), "goal": "ship a"},
        {"id": "wt-b", "name": "ws-dropped", "card": "ws-dropped", "path": str(ws_dropped), "goal": "ship b"},
    ]
    (home / "last.json").write_text(json.dumps({"rows": rows}))
    assert fullsend.main(["on", str(ws_scanned)]) == 0
    assert fullsend.main(["on", str(ws_dropped)]) == 0
    (home / "last.json").write_text(json.dumps({"rows": [rows[0]]}))  # drop ws-dropped from scan
    assert fullsend.main(["off", str(ws_scanned)]) == 0
    assert fullsend.main(["off", str(ws_dropped)]) == 0
    stats = bench.compute(0)["full_send"]["assignments"]
    assert stats["withdrawn"] == 2 and stats["missing_evidence"] == 0


def test_local_gates_without_merge_base_do_not_inflate_repeats(home, tmp_path):
    import subprocess

    import local_gates

    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=git_env)

    git("init", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git("add", "a.txt")
    git("commit", "-m", "base")
    git("checkout", "-b", "feat")
    (repo / "a.txt").write_text("feat\n")
    git("commit", "-am", "feat")
    for orphan in ("root-a", "root-b"):
        git("checkout", "--orphan", orphan)
        git("rm", "-rf", ".")
        (repo / f"{orphan}.txt").write_text(orphan + "\n")
        git("add", ".")
        git("commit", "-m", orphan)
    git("checkout", "feat")

    gate = {"name": "failcheck", "cmd": "false", "globs": [], "timeout": 10, "on": ["push"]}
    # Two runs against the real shared base -> 1 genuine repeat.
    for target in ("main", "main", "root-a", "root-b", "nope-1", "nope-2"):
        res = local_gates.run(str(repo), phase="push", target=target, gates=[gate])
        assert not res["ok"]
    # Parallel mode without a shared merge base also omits tree_h.
    gate2 = {"name": "passcheck", "cmd": "true", "globs": [], "timeout": 10, "on": ["push"]}
    for target in ("root-a", "root-b"):
        local_gates.run(str(repo), phase="push", target=target, gates=[gate, gate2], parallel=True)
    stats = bench.compute(0)["full_send"]["fleet"]
    assert stats["repeated_local_gates"] == 1


def test_auto_merge_gitlab_locked_waits_for_merge(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100)
    entry, _ = fullsend.set_member(str(home), "one", "one", True, wid="wt")
    row = {"path": str(home), "id": "wt", "project": "grp/proj", "forge": "gitlab",
           "mr": {"iid": 3, "sha": "aaa", "state": "opened"}, "next": {"step": "merge", "owner": "greenlight"}}
    card = ws_state.blank("one")
    ws_state.record_flow(card, dict(row, _fs_generation=entry["generation"]), "other", 110)
    assert card["flow"]["ready"]
    monkeypatch.setattr(time, "time", lambda: 150)
    monkeypatch.setattr(orchestrate, "guard_merge", lambda _, cmd, *_args: (cmd, None))
    monkeypatch.setattr(orchestrate, "run_cmd", lambda _: (True, "ok"))
    monkeypatch.setattr(orchestrate, "_stop_merged_agents", lambda *_, **kw: None)
    monkeypatch.setattr(orchestrate.greenlight, "note", lambda *_: None)
    monkeypatch.setattr(orchestrate.greenlight, "gl", lambda *_: {"state": "locked"})
    orchestrate._act_cmd(row, "one", {"cmd": ["glab", "mr", "merge", "3"], "action": "merge"}, "one", "!3", {}, [])
    assert fullsend.member(str(home))
    # A scan while GitLab reports state='locked' (and evaluate falls through to owner='me') keeps ready=True.
    locked_row = {**row, "_fs_generation": entry["generation"], "mr": {"iid": 3, "sha": "aaa", "state": "locked"},
                  "next": {"step": "merge", "owner": "me", "action": "not mergeable: not_open"}}
    ws_state.record_flow(card, locked_row, "human", 115)
    assert card["flow"]["ready"]
    ws_state.save(card)
    mid = bench.compute(0, now=155)["full_send"]["assignments"]
    assert mid["missing_evidence"] == 0 and mid["open_age_secs"]["n"] == 1
    row["mr"].update(state="merged", merged_at="1970-01-01T00:02:00Z")
    assert fullsend.prune([row])
    done = bench.compute(0, now=160)["full_send"]["assignments"]
    assert done["merged"] == 1 and done["missing_evidence"] == 0
    assert done["enrollment_to_merge_secs"]["p50"] == 20 and done["ready_to_merge_secs"]["p50"] == 10

    # Confirmed GitLab merge without a usable merged_at still emits result='merged' (and missing_evidence).
    wt_untimed = home / "wt-untimed"
    wt_untimed.mkdir()
    monkeypatch.setattr(time, "time", lambda: 200)
    fullsend.set_member(str(wt_untimed), "untimed", "untimed", True, wid="wt-u")
    row_u = {"path": str(wt_untimed), "id": "wt-u", "project": "grp/proj", "forge": "gitlab",
             "mr": {"iid": 4}, "next": {"step": "merge"}}
    monkeypatch.setattr(orchestrate.greenlight, "gl", lambda *_: {"state": "merged", "merged_at": None})
    orchestrate._act_cmd(row_u, "untimed", {"cmd": ["glab", "mr", "merge", "4"], "action": "merge"}, "untimed", "!4", {}, [])
    assert not fullsend.member(str(wt_untimed))
    events = [json.loads(line) for line in (home / "diag" / "events.jsonl").read_text().splitlines() if line]
    last_off = [e for e in events if e.get("kind") == "full_send" and e.get("did") == "off"][-1]
    assert last_off["result"] == "merged" and "merged" not in last_off
    assert bench.compute(190, now=210)["full_send"]["assignments"]["missing_evidence"] == 1


def test_ready_to_merge_survives_merge_queue_and_resets_on_ejection(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 10)
    entry, _ = fullsend.set_member(str(home), "queued", "queued", True)
    base = {"_fs_generation": entry["generation"], "mr": {"iid": 2, "sha": "aaa"}}
    card = ws_state.blank("queued")
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "ci", "action": "merge status checking"}), "other", 20)
    assert not card["flow"]["ready"]
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 30)
    # Semantic re-audit (e.g. target moved) and ci_still_running reset ready until ready again.
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "ci", "action": "automerge waits on the semantic audit of aaa"}), "other", 32)
    assert not card["flow"]["ready"]
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 34)
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "ci", "action": "merge status ci_still_running"}), "other", 35)
    assert not card["flow"]["ready"]
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 36)
    assert card["flow"]["ready"]
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "ci", "action": "in GitHub's merge queue"}), "other", 42)
    ws_state.record_flow(card, dict(base, next={"step": "merge", "owner": "ci", "action": "merge status checking"}), "other", 46)
    assert card["flow"]["ready"]
    ws_state.save(card)
    monkeypatch.setattr(time, "time", lambda: 55)
    assert fullsend.remove_if_same(str(home), entry, merged_ms=50000)
    events = [json.loads(line) for line in (home / "diag" / "events.jsonl").read_text().splitlines() if line]
    off_events = [e for e in events if e.get("kind") == "full_send" and e.get("did") == "off"]
    assert off_events[-1]["result"] == "merged"
    stats = bench.compute(0, now=60)["full_send"]["assignments"]
    assert stats["ready_to_merge_secs"]["n"] == 1 and stats["ready_to_merge_secs"]["p50"] == 14

    # Ejection from the merge queue (CI failure or new head) resets ready until ready again.
    monkeypatch.setattr(time, "time", lambda: 100)
    wt2 = home / "wt2"
    wt2.mkdir()
    entry2, _ = fullsend.set_member(str(wt2), "ejected", "ejected", True)
    row2 = {"_fs_generation": entry2["generation"], "mr": {"iid": 3, "sha": "aaa"}}
    card2 = ws_state.blank("ejected")
    ws_state.record_flow(card2, dict(row2, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 110)
    ws_state.record_flow(card2, dict(row2, next={"step": "merge", "owner": "ci", "action": "in GitHub's merge queue"}), "other", 115)
    ws_state.record_flow(card2, dict(row2, next={"step": "ci_green", "owner": "agent", "action": "Fix CI"}), "ci", 120)
    assert not card2["flow"]["ready"]
    ws_state.record_flow(card2, dict(row2, mr={"iid": 3, "sha": "bbb"}, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 140)
    ws_state.record_flow(card2, dict(row2, mr={"iid": 3, "sha": "ccc"}, next={"step": "merge", "owner": "ci", "action": "merge status checking"}), "other", 142)
    assert not card2["flow"]["ready"]
    ws_state.record_flow(card2, dict(row2, mr={"iid": 3, "sha": "ccc"}, next={"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}), "other", 145)
    ws_state.save(card2)
    monkeypatch.setattr(time, "time", lambda: 155)
    assert fullsend.remove_if_same(str(wt2), entry2, merged_ms=150000)
    stats2 = bench.compute(100, now=160)["full_send"]["assignments"]
    assert stats2["ready_to_merge_secs"]["n"] == 1 and stats2["ready_to_merge_secs"]["p50"] == 5

    # Direct head change while queued (ready A -> queued A -> queued B -> merged B) resets ready_at to B's scan.
    monkeypatch.setattr(time, "time", lambda: 200)
    wt3 = home / "wt3"
    wt3.mkdir()
    entry3, _ = fullsend.set_member(str(wt3), "requeued", "requeued", True)
    card3 = ws_state.blank("requeued")
    ws_state.record_flow(card3, {"_fs_generation": entry3["generation"], "mr": {"iid": 4, "sha": "aaa"},
                                 "next": {"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)"}}, "other", 210)
    ws_state.record_flow(card3, {"_fs_generation": entry3["generation"], "mr": {"iid": 4, "sha": "aaa"},
                                 "next": {"step": "merge", "owner": "ci", "action": "in GitHub's merge queue"}}, "other", 220)
    ws_state.record_flow(card3, {"_fs_generation": entry3["generation"], "mr": {"iid": 4, "sha": "bbb"},
                                 "next": {"step": "merge", "owner": "ci", "action": "in GitHub's merge queue"}}, "other", 230)
    assert card3["flow"]["ready"] and card3["flow"]["ready_at"] == 230
    ws_state.save(card3)
    monkeypatch.setattr(time, "time", lambda: 245)
    assert fullsend.remove_if_same(str(wt3), entry3, merged_ms=240000)
    stats3 = bench.compute(200, now=250)["full_send"]["assignments"]
    assert stats3["ready_to_merge_secs"]["n"] == 1 and stats3["ready_to_merge_secs"]["p50"] == 10

    # Real evaluator: GitHub mergeable=UNKNOWN (step=no_conflicts, owner=ci) while queued keeps ready_at; real conflict resets it.
    import greenlight
    monkeypatch.setattr(time, "time", lambda: 300)
    wt4 = home / "wt4"
    wt4.mkdir()
    entry4, _ = fullsend.set_member(str(wt4), "gh-unknown", "gh-unknown", True)
    ws = {"project": "acme/repo", "forge": "github", "path": str(wt4), "name": "gh-unknown", "card": "gh-unknown", "goal": "Merge #9"}
    base_mr = {
        "iid": 9, "_forge": "github", "state": "opened", "draft": False, "sha": "aaa",
        "author": {"username": "me"}, "head_pipeline": {"status": "success"},
        "has_conflicts": False, "detailed_merge_status": "mergeable", "_discussions": [],
        "_approved_by": ["rev"], "_approvals_left": 0, "target_branch": "main", "_default_branch": "main",
    }
    monkeypatch.setattr(greenlight, "_me", lambda: "me")
    monkeypatch.setattr(greenlight, "lifecycle", lambda _: ("default", ["mr_open", "no_conflicts", "ci_green", "merge"]))
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda _: {})
    monkeypatch.setattr(greenlight, "repo_auto_merge", lambda _: True)
    monkeypatch.setattr(greenlight, "stack_step", lambda *_: None)
    monkeypatch.setattr(greenlight, "_audit_merge_verdict", lambda *_: {"ok": True, "target_oid": "base1"})
    card4 = ws_state.blank("gh-unknown")
    for at, patch in (
        (310, {"has_conflicts": False, "detailed_merge_status": "mergeable"}),
        (320, {"has_conflicts": False, "detailed_merge_status": "in_merge_queue"}),
        (330, {"has_conflicts": None, "detailed_merge_status": "in_merge_queue"}),
        (340, {"has_conflicts": False, "detailed_merge_status": "in_merge_queue"}),
    ):
        mr = {**base_mr, **patch}
        nxt = greenlight.evaluate(ws, mr, None)
        if at == 330:
            assert nxt["step"] == "no_conflicts" and nxt["owner"] == "ci"
        ws_state.record_flow(card4, {"_fs_generation": entry4["generation"], "mr": mr, "next": nxt}, "other", at)
        assert card4["flow"]["ready"] and card4["flow"]["ready_at"] == 310
    ws_state.save(card4)
    monkeypatch.setattr(time, "time", lambda: 355)
    assert fullsend.remove_if_same(str(wt4), entry4, merged_ms=350000)
    stats4 = bench.compute(300, now=360)["full_send"]["assignments"]
    assert stats4["ready_to_merge_secs"]["n"] == 1 and stats4["ready_to_merge_secs"]["p50"] == 40
    # A real conflict from the evaluator (owner='agent') still clears ready.
    nxt_conflict = greenlight.evaluate(ws, {**base_mr, "has_conflicts": True, "detailed_merge_status": "conflict"}, None)
    assert nxt_conflict["step"] == "no_conflicts" and nxt_conflict["owner"] == "agent"
    card5 = ws_state.blank("gh-conflict")
    ws_state.record_flow(card5, {"_fs_generation": "g5", "mr": base_mr, "next": greenlight.evaluate(ws, base_mr, None)}, "other", 360)
    ws_state.record_flow(card5, {"_fs_generation": "g5", "mr": {**base_mr, "has_conflicts": True}, "next": nxt_conflict}, "conflicts", 365)
    assert not card5["flow"]["ready"] and "ready_at" not in card5["flow"]


def test_withdrawals_via_park_prune_and_remove_at(home, monkeypatch):
    import parking

    monkeypatch.setattr(time, "time", lambda: 100)
    wt_park = home / "wt-park"
    wt_prune = home / "wt-prune"
    wt_replaced = home / "wt-replaced"
    wt_off = home / "wt-off"
    for p in (wt_park, wt_prune, wt_replaced, wt_off):
        p.mkdir()

    # 1. dash.park on a Full send member emits withdrawn.
    fullsend.set_member(str(wt_park), "ws-park", "ws-park", True, wid="id-park", branch="b-park")
    w = {"worktreeId": "id-park", "displayName": "ws-park", "path": str(wt_park), "comment": "Ship it", "branch": "b-park"}
    monkeypatch.setattr(dash, "live_agents", lambda: {"id-park": (w, [])})
    monkeypatch.setattr(dash.greenlight, "orca", lambda *a, **kw: None)
    monkeypatch.setattr(parking, "changing", lambda *a, **kw: contextlib.nullcontext())
    assert dash.park("ws-park", True)["ok"] is True

    # 2. fullsend.prune on a same-identity (parked) goal emits withdrawn.
    fullsend.set_member(str(wt_prune), "ws-prune", "ws-prune", True, wid="id-prune", branch="b-prune")
    assert fullsend.prune([{"path": str(wt_prune), "id": "id-prune", "branch": "b-prune", "goal": "Hold on (parked)"}]) == [str(wt_prune)]

    # 3. fullsend.prune on a replaced worktree whose new row happens to be (parked) stays missing_evidence.
    fullsend.set_member(str(wt_replaced), "ws-rep", "ws-rep", True, wid="id-old", branch="b-old")
    assert fullsend.prune([{"path": str(wt_replaced), "id": "id-new", "branch": "b-new", "goal": "New work (parked)"}]) == [str(wt_replaced)]

    # 4. fullsend.remove_at (fullsend.py off on a dropped workspace) emits withdrawn.
    fullsend.set_member(str(wt_off), "ws-off", "ws-off", True, wid="id-off", branch="b-off")
    assert fullsend.remove_at(str(wt_off)) is not None

    stats = bench.compute(0, now=120)["full_send"]["assignments"]
    assert stats["withdrawn"] == 3 and stats["missing_evidence"] == 1
    events = [json.loads(line) for line in (home / "diag" / "events.jsonl").read_text().splitlines() if line]
    off_results = [e.get("result") for e in events if e.get("kind") == "full_send" and e.get("did") == "off"]
    assert off_results == ["withdrawn", "withdrawn", "removed", "withdrawn"]


def test_throughput_uses_trail_coverage_when_shorter_than_window(home, monkeypatch):
    """60 merges spread over a 6-day retained trail report 10/day for both --since 30d and --since 6d."""
    app_log = home / "app.jsonl"
    monkeypatch.setattr(diag, "app_path", lambda: app_log)
    # An older Mac app log must not stretch backend trail coverage.
    write(app_log, [ev(25 * DAY, "app_start")])
    merges = [
        {"ts": NOW - 6 * DAY + (i * 6 * DAY) / 60, "v": "abc1234", "comp": "fullsend", "pid": 1,
         "kind": "full_send", "did": "off", "generation_h": diag.h(f"gen-{i}"),
         "enrolled": NOW - 6 * DAY + (i * 6 * DAY) / 60 - 600,
         "merged": NOW - 6 * DAY + (i * 6 * DAY) / 60}
        for i in range(60)
    ]
    write(diag.path().with_name("events.jsonl.1"), merges[:20])
    write(diag.path(), merges[20:] + [{"ts": NOW + DAY, "kind": "orch"}])
    with diag.path().open("a") as fh:
        fh.write("not json\n")

    wide = bench.compute(NOW - 30 * DAY, now=NOW)["full_send"]["assignments"]
    exact = bench.compute(NOW - 6 * DAY, now=NOW)["full_send"]["assignments"]
    assert wide["merged"] == exact["merged"] == 60
    assert wide["covered_days"] == exact["covered_days"] == 6.0
    assert wide["merges_per_day"] == exact["merges_per_day"] == 10.0
    assert wide["merges_per_hour"] == exact["merges_per_hour"] == round(60 / (6 * 24), 4)

    # When the backend trail extends before --since (even via a non-flow event), use the full requested window.
    write(diag.path().with_name("events.jsonl.2"), [ev(10 * DAY, "orch", did="tick")])
    bounded = bench.compute(NOW - 8 * DAY, now=NOW)["full_send"]["assignments"]
    assert bounded["covered_days"] == 8.0
    assert bounded["merges_per_day"] == round(60 / 8.0, 3)

    # An empty backend trail reports None even when app.jsonl has events.
    for suffix in ("", ".1", ".2"):
        diag.path().with_name(f"events.jsonl{suffix}").unlink(missing_ok=True)
    empty = bench.compute(NOW - 30 * DAY, now=NOW)["full_send"]["assignments"]
    assert empty["covered_days"] is None and empty["merges_per_day"] is None and empty["merges_per_hour"] is None


def test_rotated_handoffs_keep_open_ages_without_inventing_first_passes(home, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 10)
    old, _ = fullsend.set_member(str(home), "private-workspace", "old", True)
    generation = diag.h(old["generation"])
    diag.event("flow", generation_h=generation, reason="initial")
    monkeypatch.setattr(time, "time", lambda: 80)
    with monkeypatch.context() as patch:
        patch.setattr(diag, "MAX", 1)
        for _ in range(diag.KEEP + 1):
            diag.event("sample")
    assert not any(e.get("generation_h") == generation for e in diag.read())
    other = str(home / "new")
    new, _ = fullsend.set_member(other, "new", "new", True)
    fullsend.set_member(str(home / "pending"), "pending", "pending", True, joining=True)
    stats = bench.compute(75, now=90)["full_send"]["assignments"]
    assert stats["open_age_secs"]["n"] == 2
    assert stats["open_age_secs"]["p90"] == 80
    for identifier in ("private-workspace", str(home), old["generation"]):
        assert identifier not in json.dumps(stats)
    diag.event("flow", generation_h=generation, reason="after_fix")
    diag.event("flow", generation_h=diag.h(new["generation"]), reason="initial")
    monkeypatch.setattr(time, "time", lambda: 100)
    assert fullsend.remove_if_same(str(home), old, merged_ms=95000)
    assert fullsend.remove_if_same(other, new, merged_ms=95000)
    stats = bench.compute(75, now=110)["full_send"]["assignments"]
    assert stats["open_age_secs"]["n"] == 0
    assert stats["merged"] == 2 and stats["partial_histories"] == 1
    assert stats["verify_retries"]["n"] == stats["single_verify_merges"] == 1
