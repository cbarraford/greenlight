"""Tests for the outcome ledger (issue 642): decisions.record_outcomes scoring each carried-out decision at +24 h from its own
evidence, outcome rates in decisions.calibrate, autonomy.propose capped by the outcome rate, and diag.py bench's rates per kind and harness.
The evidence producers have their own checks: test_greenlight (mergedAt), test_ws_state (branch_h), test_orchestrate and test_cleanup
(merge/cleanup log), test_fullsend (Full send's cap)."""
import json
import os
import subprocess
import sys
import threading
import time

import pytest

import autonomy
import bench
import decisions
import diag
from conftest import SCRIPTS

DAY = 86400
NOW = 1_800_000_000
T0 = NOW - DAY - 3600  # carried out 25 h ago: due, and this tick's last.json still speaks for +24 h
MERGED_AT = T0 + 600  # the forge's merge time, inside the +24 h window


def _rec(rid, ws, step="threads", kind="agent-stuck", answered=T0, **kw):
    return {"id": rid, "ts": (answered or T0) - 60, "via": "ping", "key": f"k-{rid}", "kind": kind, "question": "Dispatch again?",
            "options": ["dispatch again", "leave it"], "workspace": ws, "repo": "acme/widgets", "step": step, "mr": f"!{rid}",
            "answer": "dispatch again", "answered": answered, "answer_via": "inbox", "choice": 0, "closed": None, **kw}


def _row(ws, step, mr=None):
    return {"id": f"{ws}-id", "name": ws, "project": "acme/widgets", "mr": mr, "next": {"step": step, "owner": "agent"}}


def _write(f, recs):
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(json.dumps(r) + "\n" for r in recs))


@pytest.fixture()
def ledger(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    monkeypatch.setattr(diag, "_leak", False)
    monkeypatch.setattr(diag, "app_path", lambda: gl_home / "no-app.jsonl")
    return gl_home


def _fixture(home):
    """One decision per outcome, plus two that aren't due and one never carried out."""
    recs = [
        _rec("1", "ws-adv", answer_via="auto"),                       # an auto answer whose step moved on: advanced
        _rec("2", "ws-stuck"),                                        # asked again on the same step: restuck
        _rec("3", "ws-stuck", answered=T0 + 3000, mr="!2"),          # the re-ask (itself carried out, same step, later)
        _rec("4", "ws-merged"),                                       # its MR merged: merged
        _rec("5", "ws-gone", worktree_id="/w/ws-gone"),               # cleanup removed it: removed
        _rec("6", "ws-auto", answer_via="auto"),                      # an auto answer whose merge was reverted: reverted
        _rec("7", "ws-same"),                                         # nothing to tell: unknown
        _rec("8", "ws-adv", answered=NOW - 3600),                     # an hour ago: not due yet
        {**_rec("9", "ws-adv"), "answer": None, "answered": None},    # never answered: never scored
    ]
    _write(home / "decisions.jsonl", recs)
    (home / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [
        _row("ws-adv", "ci_green", {"ref": "!1"}),
        _row("ws-stuck", "threads", {"ref": "!2"}),
        _row("ws-merged", "done", {"ref": "!4", "state": "merged", "merged_at": MERGED_AT}),
        _row("ws-auto", "threads", {"ref": "!6"}),
        _row("ws-same", "threads", {"ref": "!7"}),
    ]}))
    _write(home / "log.jsonl", [{"ts": T0 + 600, "name": "ws-gone", "path": "/w/ws-gone", "branch": "b", "reason": "stale: no MR", "removed": True},
                                {"ts": T0 + 900, "ws": "ws-auto", "repo": "acme/widgets", "mr": "!6", "did": "reverted the merge", "ok": True}])
    _write(home / "autonomy.jsonl", [
        {"id": "a6", "ts": T0, "act": "auto", "record": "6", "kind": "agent-stuck", "choice": "dispatch again"},
        {"id": "a1", "ts": T0, "act": "auto", "record": "1", "kind": "agent-stuck", "choice": "dispatch again"},
        {"id": "a7", "ts": T0, "act": "auto", "record": "7", "kind": "agent-stuck", "choice": "x", "cancelled": T0},
    ])


def test_each_outcome_is_recorded_once_on_both_journals(ledger):
    _fixture(ledger)
    got = {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)}
    assert got == {"1": "advanced", "2": "restuck", "3": "unknown", "4": "merged", "5": "removed", "6": "reverted", "7": "unknown"}, got
    by_id = {r["id"]: r for r in decisions.load()}
    assert by_id["1"]["outcome_at"] == NOW and "outcome" not in by_id["8"] and "outcome" not in by_id["9"]
    auto = {e["id"]: e for e in autonomy.audit_log()}
    assert (auto["a1"]["outcome"], auto["a6"]["outcome"]) == ("advanced", "reverted")
    assert "outcome" not in auto["a7"]  # a cancelled auto answer was never carried out by greenlight
    saved = {r["id"]: r.get("outcome") for r in decisions.load()}
    assert all(saved[i] == o for i, o in got.items()), saved  # what it reports is what it saved
    assert decisions.record_outcomes(now=NOW) == []  # recorded once
    later = decisions.record_outcomes(now=NOW + DAY)  # the hour-old one comes due a day later
    assert [o["id"] for o in later] == ["8"]
    assert decisions.load()[0]["outcome"] == "advanced"  # an earlier outcome is never rewritten


def test_a_later_question_is_a_restuck_only_on_the_head_that_was_answered(ledger):
    """A push approval that worked: the head moved, a new conflict asked again at +1 h, and the PR merged at +3 h."""
    ask = _rec("1", "ws-a", step="no_conflicts", sha="a" * 40)
    again = lambda **kw: _rec("2", "ws-a", step="no_conflicts", mr="!1", answered=T0 + 3660, **kw)  # noqa: E731
    merged = [_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": T0 + 3 * 3600})]
    assert _score(ledger, [ask, again(sha="b" * 40)], merged)["1"] == "merged"
    assert _score(ledger, [ask, again(sha="a" * 40)], merged)["1"] == "merged"  # a merge in the window wins either way
    still = [_row("ws-a", "no_conflicts", {"ref": "!1"})]
    assert _score(ledger, [ask, again(sha="b" * 40)], still)["1"] == "unknown"  # the head moved: a new situation, not this answer failing
    assert _score(ledger, [ask, again(sha="a" * 40)], still)["1"] == "restuck"
    assert _score(ledger, [ask, again()], still)["1"] == "restuck"  # no head on record: nothing says it moved
    late = [_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": T0 + DAY + 600})]
    assert _score(ledger, [ask, again(sha="a" * 40)], late)["1"] == "restuck"  # merged after the window


def test_backlog_scored_late_looks_only_at_its_first_24_hours(ledger):
    old = NOW - 10 * DAY
    _write(ledger / "decisions.jsonl", [
        _rec("1", "ws-late", answered=old),                            # re-asked 5 days later: not within +24 h
        _rec("2", "ws-late", answered=old + 5 * DAY, mr="!1"),
        _rec("3", "ws-old", answered=old),                             # re-asked 2 h later: restuck
        _rec("4", "ws-old", answered=old + 7200, mr="!3"),
        _rec("5", "ws-gone", answered=old, worktree_id="/w/ws-gone"),  # cleanup's log is the only evidence it went
    ])
    _write(ledger / "log.jsonl", [{"ts": old + 600, "name": "ws-gone", "path": "/w/ws-gone", "branch": "b", "reason": "stale: no MR", "removed": True}])
    # today's scan has both moved on: ten days late, it no longer speaks for +24 h
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_row("ws-late", "ci_green"), _row("ws-old", "ci_green")]}))
    got = {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)}
    assert got == {"1": "unknown", "2": "unknown", "3": "restuck", "4": "unknown", "5": "removed"}, got


def test_outcomes_cli_json(ledger):
    t = int(time.time()) - DAY - 3600
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-adv", answered=t)])
    (ledger / "last.json").write_text(json.dumps({"ts": t + DAY, "rows": [_row("ws-adv", "ci_green", {"ref": "!1"})]}))
    out = subprocess.run([sys.executable, str(SCRIPTS / "decisions.py"), "outcomes", "--json"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert [(o["id"], o["outcome"]) for o in json.loads(out.stdout)] == [("1", "advanced")]
    out = subprocess.run([sys.executable, str(SCRIPTS / "decisions.py"), "calibrate"], capture_output=True, text=True)
    assert out.returncode == 0 and "1/1 ok (100%)" in out.stdout, out


def test_calibrate_shows_agreement_and_outcome_rates(ledger, capsys):
    prop = {"choice": "dispatch again", "index": 0, "prob": 0.97, "tier": 1, "provider": "history"}
    recs = [_rec(str(i), f"ws-{i}", proposal=prop, outcome="advanced" if i < 2 else "restuck" if i < 9 else "unknown")
            for i in range(10)]
    recs.append(_rec("x", "ws-x", proposal={**prop, "prob": 0.7}, outcome="merged"))
    recs.append(_rec("y", "ws-y", kind="review", outcome="removed"))  # no proposal: counts for the kind only
    cal = decisions.calibrate(recs)
    k = cal["agent-stuck"]
    assert (k["n"], k["right"], k["acc"]) == (11, 11, 1.0), k
    assert (k["outcome_n"], k["outcome_good"], k["outcome_rate"]) == (10, 3, 0.3), k  # unknown isn't known
    assert (k["outcome_bands"]["auto"]["outcome_n"], k["outcome_bands"]["auto"]["outcome_rate"]) == (9, 0.222)
    assert (k["outcome_bands"]["suggest"]["outcome_n"], k["outcome_bands"]["suggest"]["outcome_rate"]) == (1, 1.0)
    r = cal["review"]
    assert (r["n"], r["acc"], r["outcome_n"], r["outcome_rate"]) == (0, None, 1, 0.0), r
    lines = decisions.format_calibrate(cal)
    assert any(line.startswith("agent-stuck") and "11/11 right (100%)" in line and "3/10 ok (30%)" in line
               and "auto 10/10 (2/9 ok)" in line for line in lines), lines
    assert any(line.startswith("review") and "0/0 right (-)" in line and "0/1 ok (0%)" in line for line in lines), lines


def test_agreeing_but_not_advancing_kind_never_reaches_tier_one(ledger):
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    prop = {"choice": "keep draft", "index": 1, "prob": 0.97, "tier": 1, "provider": "history"}
    # 40 answers, every one agreeing with the proposal, but only 1 in 10 moved the work on
    recs = [_rec(str(i), f"ws-{i}", kind="keep-draft", answered=int(time.time()) - 3 * DAY, proposal=prop,
                 options=["mark ready", "keep draft"], answer="keep draft", choice=1,
                 outcome="advanced" if i % 10 == 0 else "restuck") for i in range(40)]
    _write(ledger / "decisions.jsonl", recs)
    q = "fix-1 is a draft.\nOptions: mark ready | keep draft"
    assert decisions.calibrate()["keep-draft"]["acc"] == 1.0
    p = autonomy.propose("keep-draft", q)
    assert p["choice"] == "keep draft" and p["tier"] == 3 and p["prob"] == 0.1, p
    assert "4 of 40 such decisions moved the work on" in p["why"], p
    k = next(k for k in autonomy.report()["kinds"] if k["kind"] == "keep-draft")
    assert (k["acc"], k["outcome_n"], k["outcome_rate"]) == (1.0, 40, 0.1), k
    # with fewer than MIN_OUTCOMES known outcomes the rate is only a hint: P stands, and so does tier 1
    _write(ledger / "decisions.jsonl", [{**r, "outcome": None} if i >= 9 else r for i, r in enumerate(recs)])
    p = autonomy.propose("keep-draft", q)
    assert p["tier"] == 1 and p["prob"] >= decisions.T1, p["why"]


def test_bench_outcome_rate_per_kind_and_harness(ledger):
    now = time.time()
    t = now - 3 * DAY
    _write(diag.path(), [
        {"ts": t - 600, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
         "step": "threads", "harness": "codex"},
        {"ts": t + 600, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-b"),
         "step": "threads", "harness": "claude"},  # after ws-b's decision: not its harness
    ])
    _write(ledger / "decisions.jsonl", [
        _rec("1", "ws-a", answered=t, outcome="advanced"),
        _rec("2", "ws-a", answered=t, outcome="restuck"),
        _rec("3", "ws-a", answered=t, kind="review", outcome="merged"),
        _rec("4", "ws-b", answered=t, outcome="unknown"),
        _rec("5", "ws-b", answered=t),  # not scored yet
    ])
    out = bench.compute(now - 30 * DAY, now=now)["outcomes"]
    kinds = {r["kind"]: r for r in out["by_kind"]}
    assert (kinds["agent-stuck"]["n"], kinds["agent-stuck"]["known"], kinds["agent-stuck"]["rate"]) == (3, 2, 0.5)
    assert kinds["agent-stuck"]["restuck"] == 1 and kinds["review"]["rate"] == 1.0
    harness = {r["harness"]: r for r in out["by_harness"]}
    assert (harness["codex"]["n"], harness["codex"]["rate"]) == (3, 0.667), harness
    assert (harness["unknown"]["n"], harness["unknown"]["rate"]) == (1, None), harness
    blob = json.dumps(out)
    assert "ws-a" not in blob and "acme/widgets" not in blob


def _score(home, recs, rows=None, logs=(), events=(), audit=(), now=NOW):
    _write(home / "decisions.jsonl", recs)
    if rows is not None:
        (home / "last.json").write_text(json.dumps({"ts": now - 60, "rows": rows}))
    _write(home / "log.jsonl", logs)
    _write(diag.path(), events)
    _write(home / "autonomy.jsonl", audit)
    return {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=now)}


def _move(ws, to, ts=T0 + 600, **kw):
    return {"ts": ts, "v": "abc", "comp": "t", "pid": 1, "kind": "step_move", "ws_h": diag.h(ws), "repo_h": diag.h("acme/widgets"),
            "step": "threads", "to": to, **kw}


def test_tick_actions_count_only_once_the_tick_carried_them_out(ledger):
    import asks
    assert frozenset(asks.OWN) == decisions.TICK_ACTS
    acts = [{"id": "tell", "label": "Retry", "say": "Fix CI"}, {"id": "leave", "label": "Leave it"}]
    merged = [_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT}), _row("ws-b", "done", {"ref": "!2", "state": "merged", "merged_at": MERGED_AT}),
              _row("ws-c", "done", {"ref": "!3", "state": "merged", "merged_at": MERGED_AT})]
    got = _score(ledger, [_rec("1", "ws-a", acts=acts, picked=0),                                 # Full send off: never ran
                          _rec("2", "ws-b", acts=acts, picked=0, did="done", did_at=T0 + 60),    # ran
                          _rec("3", "ws-c", acts=acts, picked=1)], merged)                       # not the tick's to run
    assert got == {"2": "merged", "3": "merged"}, got


def test_undo_after_the_window_does_not_rewrite_the_outcome(ledger):
    audit = [{"id": "a1", "act": "auto", "record": "1", "undone": T0 + 2 * DAY}, {"id": "a2", "act": "auto", "record": "2", "undone": T0 + 60}]
    recs = [_rec("1", "ws-a", answer_via="auto", worktree_id="/w/ws-a"), _rec("2", "ws-b", answer_via="auto", worktree_id="/w/ws-b")]
    got = _score(ledger, recs, logs=[{"ts": T0 + 600, "name": n, "path": f"/w/{n}", "reason": "MR merged", "removed": True,
                                      "merged_at": MERGED_AT * 1000} for n in ("ws-a", "ws-b")],
                 audit=audit, now=T0 + 3 * DAY)
    assert got == {"1": "merged"}, got  # undone inside the window: whether it ran isn't known, so no outcome


def test_a_closed_mr_reaching_done_is_not_progress(ledger):
    closed = [_row("ws-a", "done", {"ref": "!1", "state": "closed"})]
    assert _score(ledger, [_rec("1", "ws-a")], closed) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a")], closed, events=[_move("ws-a", "done")]) == {"1": "unknown"}
    # without an MR (a freeform goal), reaching done is the work moving on
    assert _score(ledger, [_rec("1", "ws-a", mr=None)], [], events=[_move("ws-a", "done")], now=T0 + 3 * DAY) == {"1": "advanced"}


def test_evidence_about_another_workspace_or_mr_never_counts(ledger):
    mine = _rec("1", "ws-a", worktree_id="/a/ws-a")
    log = {"ts": T0 + 600, "name": "ws-a", "path": "/b/ws-a", "reason": "MR !2 merged", "removed": True, "merged_at": MERGED_AT * 1000}
    rows = [{**_row("ws-a", "threads", {"ref": "!1"}), "id": "/a/ws-a"}]
    assert _score(ledger, [mine], rows, logs=[log]) == {"1": "unknown"}
    other_repo = _move("ws-a", "ci_green", repo_h=diag.h("acme/other"))
    assert _score(ledger, [_rec("1", "ws-a")], [_row("ws-a", "threads", {"ref": "!1"})], events=[other_repo]) == {"1": "unknown"}
    other_mr = _rec("2", "ws-a", answered=T0 + 600, mr="!9")  # the same kind and step, on a replacement MR
    assert _score(ledger, [_rec("1", "ws-a"), other_mr], [_row("ws-a", "threads", {"ref": "!1"})])["1"] == "unknown"


def test_questions_answered_together_are_not_reasks(ledger):
    recs = [_rec(q, "ws-a", answered=T0, ts=T0, kind="threads", mr="!1") for q in ("1", "2")]
    got = _score(ledger, recs, [_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT})])
    assert got == {"1": "merged", "2": "merged"}, got


def test_bad_journal_lines_and_a_scan_without_rows(ledger):
    (ledger / "decisions.jsonl").write_text("[]\n" + json.dumps(_rec("1", "ws-a")) + "\n{bad\n")
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "record": ["bad"]}])
    _write(diag.path(), [_move("ws-a", "ci_green")])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60}))  # no rows: no inventory, so nothing is "removed"
    assert {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)} == {"1": "advanced"}


def test_outcome_cap_uses_band_and_kind_and_exact_counts(ledger):
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    q = "fix-1 is a draft.\nOptions: mark ready | keep draft"

    def recs(n, high, good, right=None):
        return [_rec(str(i), f"ws-{i}", kind="keep-draft", options=["mark ready", "keep draft"], answer="keep draft", choice=1,
                     proposal={"choice": "keep draft", "index": int(i < (n if right is None else right)), "prob": .97 if i < high else .75},
                     outcome="advanced" if i < good else "restuck") for i in range(n)]

    # the band advances 10 of 10, the kind 10 of 100: the kind's rate still caps it
    p = autonomy.propose("keep-draft", q, recs(100, 10, 10, right=95))
    assert p["tier"] == 3 and abs(p["prob"] - 0.1) < 1e-9, p
    # 113 of 119 is 94.96%: below T1, though it rounds to 0.95
    assert autonomy.propose("keep-draft", q, recs(119, 119, 113))["tier"] == 2
    # MIN_OUTCOMES is the boundary: 9 known outcomes leave P alone, 10 cap it
    nine = recs(9, 9, 0)
    assert autonomy.propose("keep-draft", q, nine + [{**r, "id": f"x{i}", "outcome": None} for i, r in enumerate(nine)])["tier"] == 1
    assert autonomy.propose("keep-draft", q, recs(10, 10, 0))["tier"] == 3


def test_bench_hides_custom_kinds_and_attributes_by_repo_and_answer_time(ledger):
    now = time.time()
    t = now - 3 * DAY

    def orch(ts, repo, harness):
        return {"ts": ts, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
                "repo_h": diag.h(repo), "step": "threads", "harness": harness}
    _write(diag.path(), [orch(t - 600, "acme/widgets", "codex"), orch(t - 300, "acme/other", "claude")])
    _write(ledger / "decisions.jsonl", [
        _rec("1", "ws-a", answered=t, ts=t - 2 * DAY, kind=decisions.kind_of("Project Bluebird", None, []), outcome="advanced"),
        _rec("2", "ws-a", answered=t, kind="my_private_stage", outcome="restuck"),
    ])
    out = bench.compute(t - DAY, now=now)["outcomes"]  # asked before the window, answered inside it: counted
    assert [(r["kind"], r["n"]) for r in out["by_kind"]] == [("custom", 2)], out
    assert [(r["harness"], r["n"], r["rate"]) for r in out["by_harness"]] == [("codex", 2, 0.5)], out
    blob = json.dumps(out)
    assert "bluebird" not in blob and "my_private_stage" not in blob


def test_a_tick_action_undone_before_it_ran_is_no_outcome(ledger):
    acts = [{"id": "tell", "label": "Retry"}, {"id": "o0", "label": "Mine"}]
    merged = [_row(w, "done", {"ref": f"!{i}", "state": "merged", "merged_at": MERGED_AT}) for i, w in ((1, "ws-a"), (2, "ws-b"))]
    recs = [_rec("1", "ws-a", acts=acts, picked=0, did="undone", did_at=T0 + 60),   # undone before the tick ran it
            _rec("2", "ws-b", acts=acts, picked=1, answered=T0, did_at=T0 + 3600),  # not the tick's: did_at alone is no did
            # Full send's "dispatch again" (not the tick's): the orchestrator ran it, and an undo a day later leaves its result
            _rec("3", "ws-b", acts=acts, picked=1, answer_via="auto", mr="!2", did="undone", did_at=T0 + DAY + 1800)]
    audit = [{"id": "a3", "act": "auto", "record": "3", "undone": T0 + DAY + 1800}]
    assert _score(ledger, recs, merged, audit=audit) == {"2": "merged", "3": "merged"}
    # a tick action carried out after its answer: the clock starts when it ran, not when you answered
    late = _rec("3", "ws-a", acts=acts, picked=0, answered=NOW - DAY - 600, did="done", did_at=NOW - DAY + 3600)
    assert _score(ledger, [late], merged) == {}


def test_another_branch_or_mr_on_the_same_worktree_is_not_this_decision(ledger):
    mine = _rec("1", "ws-a", step="freeform", mr=None, branch="one")
    assert _score(ledger, [mine], [{**_row("ws-a", "done"), "branch": "two"}]) == {"1": "unknown"}
    again = _rec("2", "ws-a", step="freeform", mr=None, branch="two", answered=T0 + 600)
    assert _score(ledger, [mine, again], [{**_row("ws-a", "freeform"), "branch": "two"}])["1"] == "unknown"
    # cleanup's reason names the MR that merged: another MR's merge on this branch isn't this one's
    log = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "one", "reason": "MR !8 merged", "removed": True,
           "merged_at": MERGED_AT * 1000}
    mine = mine | {"worktree_id": "/w/ws-a"}
    assert _score(ledger, [{**mine, "mr": "!7"}], None, logs=[log], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [{**mine, "mr": "!8"}], None, logs=[log], now=T0 + 3 * DAY) == {"1": "merged"}
    # cleanup's entry has no repo: by the workspace name alone it could be another repo's same-named checkout
    assert _score(ledger, [{**mine, "mr": "!8"}], None, logs=[{k: v for k, v in log.items() if k != "path"}], now=T0 + 3 * DAY) == {"1": "unknown"}


def test_orca_ids_match_the_paths_cleanup_and_the_trail_use(ledger):
    rec = _rec("1", "ws-a", worktree_id="acme/widgets::/w/ws-a")
    log = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "reason": "MR !1 merged", "removed": True, "merged_at": MERGED_AT * 1000}
    assert _score(ledger, [rec], None, logs=[log], now=T0 + 3 * DAY) == {"1": "merged"}
    move = _move("ws-a", "ci_green", wt_h=diag.h("/w/ws-a"))
    assert _score(ledger, [rec], None, events=[move], now=T0 + 3 * DAY) == {"1": "advanced"}
    assert _score(ledger, [rec], None, events=[{**move, "wt_h": diag.h("/w/elsewhere")}], now=T0 + 3 * DAY) == {"1": "unknown"}


def test_review_approved_and_custom_stage_moves_are_progress(ledger):
    review = _rec("1", "ws-a", step="review", role="review")
    approved = [_row("ws-a", "done", {"ref": "!1", "role": "review", "state": "opened"})]
    assert _score(ledger, [review], approved) == {"1": "advanced"}
    custom = _rec("1", "ws-a", step="design_qa")
    move = _move("ws-a", "custom", step="custom", step_h=diag.h("design_qa"))
    assert _score(ledger, [custom], None, events=[move], now=T0 + 3 * DAY) == {"1": "advanced"}
    other = {**move, "step_h": diag.h("visual_qa")}  # a move out of another custom stage
    assert _score(ledger, [custom], None, events=[other], now=T0 + 3 * DAY) == {"1": "unknown"}


def test_a_record_changed_since_the_snapshot_waits_for_the_next_tick(ledger, monkeypatch):
    rec = _rec("1", "ws-a")
    reask = _rec("2", "ws-a", answered=None, answer=None, ts=T0 + 600, mr="!1")
    _write(ledger / "decisions.jsonl", [rec, reask])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_row("ws-a", "ci_green", {"ref": "!1"})]}))
    real_load = decisions.load
    monkeypatch.setattr(decisions, "load", lambda: [r for r in real_load() if r["id"] == "1"])  # read before the re-ask landed
    assert decisions.record_outcomes(now=NOW) == []
    monkeypatch.setattr(decisions, "load", real_load)
    assert {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)} == {"1": "restuck"}


def test_malformed_kinds_rows_and_audit_lines(ledger):
    bad = _rec("bad", "ws-b", kind=["x"], answer=None, answered=None, ts=T0)
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [{**_row("ws-a", "threads"), "next": None}]}))
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a"), bad])
    (ledger / "autonomy.jsonl").write_bytes(b"\xff\n" + json.dumps({"act": "auto", "record": ["x"], "undone": T0}).encode() + b"\n")
    assert {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)} == {"1": "unknown"}
    assert decisions.record_outcomes(now=NOW + DAY) == []  # nothing to copy to autonomy.jsonl: its bad bytes are never read
    assert decisions.calibrate() == {}  # the bad undo line is skipped, and unknown isn't a known outcome
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", kind=["x"], outcome="advanced", ts=time.time())])
    assert bench.compute(0)["outcomes"]["by_kind"][0]["kind"] == "custom"


def test_band_cap_alone_and_the_proposal_band_it_records(ledger):
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    q = "fix-1 is a draft.\nOptions: mark ready | keep draft"
    base = dict(kind="keep-draft", options=["mark ready", "keep draft"], answer="keep draft", choice=1)
    # the band advanced 9 of 10, the kind 19 of 20: the band caps it
    rs = [_rec(str(i), f"ws-{i}", **base, proposal={"choice": "keep draft", "index": 1, "prob": .97 if i < 10 else .75},
               outcome="restuck" if i == 0 else "advanced") for i in range(20)]
    p = autonomy.propose("keep-draft", q, rs)
    assert (p["tier"], p["prob"]) == (2, 0.9), p
    # 113 of 119: recorded as 0.949, in the suggest band it was asked in, not 0.95 (auto)
    rs = [_rec(str(i), f"ws-{i}", **base, outcome="advanced" if i < 113 else "restuck") for i in range(119)]
    p = autonomy.propose("keep-draft", q, rs)
    assert (p["tier"], p["prob"], decisions.band(p["prob"])) == (2, 0.949, "suggest"), p


def test_bench_window_and_worktree_attribution(ledger):
    now = time.time()
    t = now - 3 * DAY

    def orch(ts, wt, harness):
        return {"ts": ts, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
                "repo_h": diag.h("acme/widgets"), "wt_h": diag.h(wt), "step": "threads", "harness": harness}
    _write(diag.path(), [orch(t - 600, "/a/ws-a", "codex"), orch(t - 300, "/b/ws-a", "claude")])
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answered=t, worktree_id="/a/ws-a", outcome="advanced"),
                                        _rec("2", "ws-a", answered=t - 2 * DAY, outcome="advanced")])  # answered before the window
    out = bench.compute(t - DAY, now=now)["outcomes"]
    assert [(r["harness"], r["n"]) for r in out["by_harness"]] == [("codex", 1)], out


def test_closed_reviews_approvals_and_checkout_identity(ledger):
    review = _rec("1", "ws-a", step="review", role="review")
    closed = [_row("ws-a", "done", {"ref": "!1", "role": "review", "state": "closed"})]
    review_p = {**review, "worktree_id": "/w/ws-a"}
    assert _score(ledger, [review], closed) == {"1": "unknown"}  # closed unapproved: done, but not progress
    approved = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "b", "reason": "MR !1 approved by me", "removed": True}
    assert _score(ledger, [review_p], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "advanced"}
    assert _score(ledger, [review], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "unknown"}  # no checkout id: by name alone
    # GitLab !1 and GitHub #1 are different MRs; an Orca id's repo still has to match
    gh = [_row("ws-a", "done", {"ref": "#1", "state": "merged", "merged_at": MERGED_AT})]
    assert _score(ledger, [_rec("1", "ws-a")], gh) == {"1": "unknown"}  # still here, on another MR
    other_repo = [{**_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT}), "id": "acme/other::/w/ws-a", "project": "acme/other"}]
    assert _score(ledger, [_rec("1", "ws-a", worktree_id="acme/widgets::/w/ws-a")], other_repo) == {"1": "removed"}
    # a native path with "::" in it is a path, not an Orca id
    assert decisions.worktree_path("/w/dev::qa/ws-a") == "/w/dev::qa/ws-a" and decisions.worktree_path("a/b::/w/x") == "/w/x"
    # a stage literally named custom isn't every custom stage
    lit = _rec("1", "ws-a", step="custom")
    move = _move("ws-a", "custom", step="custom", step_h=diag.h("design_qa"))
    assert _score(ledger, [lit], None, events=[move], now=T0 + 3 * DAY) == {"1": "unknown"}
    # questions whose header slugs to "" aren't one kind
    recs = [_rec(q, "ws-a", kind="", answered=T0 + i * 600, mr="!1") for i, q in enumerate(("1", "2"))]
    assert _score(ledger, recs, [_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT})]) == {"1": "merged", "2": "merged"}


def test_idle_pass_never_reads_the_audit_journal(ledger, monkeypatch):
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answered=NOW - 60)])
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "record": "1"}])
    seen = []
    real = decisions._jsonl_records
    monkeypatch.setattr(decisions, "_jsonl_records", lambda p: seen.append(p.name) or real(p))
    assert decisions.record_outcomes(now=NOW) == [] and seen == []


def test_bench_finds_the_worktree_after_a_rename(ledger):
    now = time.time()
    t = now - 3 * DAY
    _write(diag.path(), [{"ts": t - 600, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("old-label"),
                          "repo_h": diag.h("acme/widgets"), "wt_h": diag.h("/w/ws-a"), "step": "threads", "harness": "codex"}])
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answered=t, worktree_id="acme/widgets::/w/ws-a", outcome="advanced")])
    assert bench.compute(t - DAY, now=now)["outcomes"]["by_harness"][0]["harness"] == "codex"


def test_cancelled_retries_old_approvals_and_promotions(ledger):
    acts = [{"id": "o0", "label": "dispatch again"}, {"id": "o1", "label": "leave it"}]
    # an auto retry undone a minute later may never have launched (orchestrate.left_it): no outcome
    cancelled = _rec("1", "ws-a", acts=acts, picked=0, answer_via="auto", did="undone", did_at=T0 + 60)
    audit = [{"id": "a1", "act": "auto", "record": "1", "undone": T0 + 60}]
    assert _score(ledger, [cancelled], [_row("ws-a", "threads", {"ref": "!1"})], audit=audit) == {}
    # cleanup removing a review that was already approved (and done) when asked is no new progress
    done = _rec("1", "ws-a", step="done", role="review", worktree_id="/w/ws-a")
    approved = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "b", "reason": "MR !1 approved by me", "removed": True}
    assert _score(ledger, [done], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "removed"}
    # nor is it for a decision with no MR at all
    loose = _rec("1", "ws-a", step="freeform", mr=None, worktree_id="/w/ws-a")
    assert _score(ledger, [loose], None, logs=[{**approved, "reason": "MR #7 approved by me"}], now=T0 + 3 * DAY) == {"1": "removed"}
    # a local workspace's path now on a forge repo: promoted, or another repo's checkout? not removed, and nothing known
    local = _rec("1", "ws-a", repo="widgets", worktree_id="/w/ws-a")
    promoted = [{**_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT}), "id": "/w/ws-a"}]
    assert _score(ledger, [local], promoted) == {"1": "unknown"}


def test_closed_review_lost_mr_and_other_repo_moves(ledger):
    review = _rec("1", "ws-a", step="review", role="review")
    gone_mr = [{**_row("ws-a", "error"), "mr": None}]  # the forge lookup failed on this scan
    assert _score(ledger, [review], gone_mr, events=[_move("ws-a", "done", step="review")]) == {"1": "unknown"}
    path = _rec("1", "ws-a", worktree_id="/w/dev::qa/ws-a")
    other = _move("ws-a", "ci_green", wt_h=diag.h("/w/dev::qa/ws-a"), repo_h=diag.h("acme/other"))
    assert _score(ledger, [path], None, events=[other], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [path], None, events=[{**other, "repo_h": diag.h("acme/widgets")}], now=T0 + 3 * DAY) == {"1": "advanced"}


def test_synced_idle_pass_and_bench_subsecond_dispatch(ledger, monkeypatch):
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", outcome="advanced", outcome_at=NOW), _rec("2", "ws-a", answered=NOW - 60)])
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "record": "1", "outcome": "advanced"}])
    seen = []
    real = decisions._jsonl_records
    monkeypatch.setattr(decisions, "_jsonl_records", lambda p: seen.append(p.name) or real(p))
    assert decisions.record_outcomes(now=NOW) == [] and seen == []
    monkeypatch.setattr(decisions, "_jsonl_records", real)
    t = int(time.time()) - 3 * DAY
    _write(diag.path(), [{"ts": t - 60, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
                          "repo_h": diag.h("acme/widgets"), "step": "threads", "harness": "claude"},
                         {"ts": t + 0.2, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
                          "repo_h": diag.h("acme/widgets"), "step": "threads", "harness": "codex"}])
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answered=t, outcome="advanced")])  # answered in the same second
    assert bench.compute(t - DAY)["outcomes"]["by_harness"][0]["harness"] == "codex"


def test_repo_reuse_reask_ids_and_old_approvals(ledger):
    # another repo's checkout at the same native path isn't this decision's; a promoted local project is
    mine = _rec("1", "ws-a", worktree_id="/w/ws-a", repo="acme/widgets")
    other = [{**_row("ws-a", "done", {"ref": "!1", "state": "merged", "merged_at": MERGED_AT}), "id": "/w/ws-a", "project": "acme/other"}]
    assert _score(ledger, [mine], other) == {"1": "removed"}
    # a re-ask on another repo's Orca id at the same path isn't a re-ask of this one
    a = _rec("1", "ws-a", worktree_id="acme/widgets::/w/ws-a", repo=None)
    b = _rec("2", "ws-a", worktree_id="acme/other::/w/ws-a", repo=None, answered=T0 + 600, mr="!1")
    log = {"ts": T0 + 900, "name": "ws-a", "path": "/w/ws-a", "reason": "MR !1 merged", "removed": True, "merged_at": MERGED_AT * 1000}
    assert _score(ledger, [a, b], None, logs=[log], now=T0 + 3 * DAY)["1"] == "merged"
    # cleanup's own question, or a parked review, about an approval it already had: no new progress
    approved = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "b", "reason": "MR !1 approved by me", "removed": True}
    for kw in ({"key": "@cleanup", "kind": "cleanup", "step": "review"}, {"step": "parked"}):
        rec = _rec("1", "ws-a", role="review", worktree_id="/w/ws-a", **kw)
        assert _score(ledger, [rec], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "removed"}, kw
    assert _score(ledger, [_rec("1", "ws-a", role="review", step="review", worktree_id="/w/ws-a")], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "advanced"}
    headed = _rec("1", "ws-a", role="review", step="review", kind="cleanup", key=None, worktree_id="/w/ws-a")  # a hook question headed "Cleanup"
    assert _score(ledger, [headed], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "advanced"}


def test_bench_ignores_the_next_seconds_dispatch(ledger):
    t = int(time.time()) - 3 * DAY

    def orch(ts, harness):
        return {"ts": ts, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h("ws-a"),
                "repo_h": diag.h("acme/widgets"), "step": "threads", "harness": harness}
    _write(diag.path(), [orch(t - 60, "claude"), orch(t + 1.0, "codex")])
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answered=t, outcome="advanced")])
    assert bench.compute(t - DAY)["outcomes"]["by_harness"][0]["harness"] == "claude"


def test_promotion_forge_boundary_and_settled_undo(ledger, monkeypatch):
    merged = {"ref": "!1", "state": "merged", "merged_at": MERGED_AT}
    # a local "prototype" whose path is now acme/widgets' (promoted under another name, or replaced): unknown, not removed
    local = _rec("1", "ws-a", repo="prototype", worktree_id="/w/ws-a", mr=None, step="freeform")
    assert _score(ledger, [local], [{**_row("ws-a", "done", merged), "id": "/w/ws-a"}]) == {"1": "unknown"}
    # a forge checkout replaced by a local one isn't the same
    forge = _rec("1", "ws-a", repo="acme/widgets", worktree_id="/w/ws-a")
    assert _score(ledger, [forge], [{**_row("ws-a", "ci_green"), "id": "/w/ws-a", "project": "widgets"}]) == {"1": "removed"}
    # nor is the same project name on another forge
    gl = _rec("1", "ws-a", worktree_id="/w/ws-a", forge="gitlab", mr=None, step="freeform")
    assert _score(ledger, [gl], [{**_row("ws-a", "done", merged), "id": "/w/ws-a", "forge": "github"}]) == {"1": "removed"}
    # answered is whole seconds: not due until a second past +24 h
    edge = _rec("1", "ws-a", answered=NOW - DAY)
    assert _score(ledger, [edge], [_row("ws-a", "ci_green", {"ref": "!1"})]) == {}
    assert {o["id"] for o in decisions.record_outcomes(now=NOW + 1)} == {"1"}
    # an undo inside the window settles the decision with no outcome, so later passes never score it again
    audit = [{"id": "a1", "act": "auto", "record": "1", "undone": T0 + 60}]
    assert _score(ledger, [_rec("1", "ws-a", answer_via="auto")], [_row("ws-a", "ci_green", {"ref": "!1"})], audit=audit) == {}
    rec = decisions.load()[0]
    assert rec.get("outcome") is None and rec["outcome_at"] == NOW
    seen = []
    real = decisions._load_outcome_context
    monkeypatch.setattr(decisions, "_load_outcome_context", lambda *a: seen.append(1) or real(*a))
    assert decisions.record_outcomes(now=NOW + DAY) == [] and seen == []


def test_ref_sigils_forge_undo_cleanup_and_move_before_absence(ledger):
    # GitHub's "MR #7 merged" isn't a GitLab decision's merge, though the decision had no MR yet
    gl = _rec("1", "ws-a", forge="gitlab", mr=None, step="freeform", worktree_id="/w/ws-a")
    gh_log = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "b", "reason": "MR #7 merged", "removed": True,
              "merged_at": MERGED_AT * 1000}
    assert _score(ledger, [gl], None, logs=[gh_log], now=T0 + 3 * DAY) == {"1": "unknown"}  # not about this checkout at all
    assert _score(ledger, [gl], None, logs=[{**gh_log, "reason": "MR !7 merged"}], now=T0 + 3 * DAY) == {"1": "merged"}
    # cleanup's question re-asked by an undo is still cleanup's: an approval it already had is no progress
    approved = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "branch": "b", "reason": "MR !1 approved by me", "removed": True}
    reask = _rec("1", "ws-a", role="review", step="review", kind="cleanup", key="@undo:a1", worktree_id="/w/ws-a")
    assert _score(ledger, [reask], None, logs=[approved], now=T0 + 3 * DAY) == {"1": "removed"}
    # a step move inside the window outweighs the checkout missing from a scan after it
    gone = _rec("1", "ws-a", worktree_id="/gone/ws-a")
    assert _score(ledger, [gone], [], events=[_move("ws-a", "ci_green")]) == {"1": "advanced"}
    assert _score(ledger, [gone], []) == {"1": "removed"}  # its checkout is gone
    assert _score(ledger, [_rec("1", "ws-a")], []) == {"1": "unknown"}  # no path to check: missing from a scan isn't gone


def test_action_second_local_forge_replaced_path_and_cleanup_origin(ledger):
    # answered is whole seconds: a move inside its second may be the one that prompted it
    assert _score(ledger, [_rec("1", "ws-a", worktree_id="/gone/ws-a")], [],
                  events=[_move("ws-a", "ci_green", ts=T0 + 0.5)]) == {"1": "removed"}
    assert _score(ledger, [_rec("1", "ws-a")], [], events=[_move("ws-a", "ci_green", ts=T0 + 1)]) == {"1": "advanced"}
    # a local project (forge "") never gets a forge's cleanup: promoted, it's another repo's MR
    local = _rec("1", "ws-a", repo="prototype", forge="", mr=None, step="freeform")
    gh_log = {"ts": T0 + 600, "name": "ws-a", "branch": "b", "reason": "MR #7 merged", "removed": True, "merged_at": MERGED_AT * 1000}
    assert _score(ledger, [local], None, logs=[gh_log], now=T0 + 3 * DAY) == {"1": "unknown"}
    # another forge's checkout at the path: its step moves aren't this one's (the trail hashes the path, not the forge)
    gl = _rec("1", "ws-a", forge="gitlab", worktree_id="/w/ws-a", mr=None)
    gh_row = [{**_row("ws-a", "goal"), "id": "/w/ws-a", "forge": "github"}]
    moved = [_move("ws-a", "ci_green", wt_h=diag.h(os.path.realpath("/w/ws-a")))]
    assert _score(ledger, [gl], gh_row, events=moved) == {"1": "removed"}
    assert _score(ledger, [gl], [{**gh_row[0], "forge": "gitlab", "next": {"step": "threads"}}], events=moved) == {"1": "advanced"}
    # cleanup's question (and undo's re-ask of it) never earns progress from the approval it asked about
    approved_open = [_row("ws-a", "done", {"ref": "!1", "role": "review", "state": "opened"})]
    asked = _rec("1", "ws-a", role="review", step="review", kind="cleanup", key="@cleanup")
    assert _score(ledger, [asked], approved_open) == {"1": "unknown"}
    reask = {**asked, "key": "@undo:a1"}
    assert _score(ledger, [reask], approved_open, audit=[{"id": "a1", "act": "auto", "key": "@cleanup", "record": "0"}]) == {"1": "unknown"}
    # ...but a workspace question pinged with --kind cleanup is no cleanup question, undone or not
    plain = [{"id": "a1", "act": "auto", "key": "ws-a", "record": "0"}]
    assert _score(ledger, [reask], approved_open, audit=plain) == {"1": "advanced"}
    assert _score(ledger, [reask], approved_open, audit=[{**plain[0], "key": None}]) == {"1": "advanced"}  # a ping without --key


def _merged(ref="!1", **kw):
    return _row("ws-a", "done", {"ref": ref, "state": "merged", "merged_at": MERGED_AT, **kw})


def test_stale_rows_and_skipped_checkouts_earn_nothing(ledger, tmp_path):
    # a failed forge listing keeps the row's old MR state and step: it says the checkout is there, nothing more
    assert _score(ledger, [_rec("1", "ws-a")], [{**_merged(), "_stale_forge": True}]) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a")], [{**_row("ws-a", "ci_green"), "_stale_forge": True}]) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a")], [_merged()]) == {"1": "merged"}  # the same facts, fresh
    # the scan skips a detached checkout that is still there: missing from it isn't removed
    kept = tmp_path / "ws-a"
    kept.mkdir()
    assert _score(ledger, [_rec("1", "ws-a", worktree_id=str(kept))], []) == {"1": "unknown"}
    kept.rmdir()
    assert _score(ledger, [_rec("1", "ws-a", worktree_id=str(kept))], []) == {"1": "removed"}


def test_mr_identity_across_ref_forms_hosts_and_case(ledger):
    gh = {"forge": "github", "mr": "#7"}
    row = {**_row("ws-a", "done", {"ref": "#7", "iid": 7, "state": "merged", "merged_at": MERGED_AT, "web_url": "https://github.com/acme/widgets/pull/7"}),
           "forge": "github"}
    for ref, want in [("#7", "merged"), ("7", "merged"), ("Acme/Widgets#7", "merged"),
                      ("https://github.com/Acme/Widgets/pull/7?diff=split#discussion_r1", "merged"),
                      ("https://forge.example/acme/widgets/pull/7", "unknown"),  # a GitHub PR is only ever on github.com
                      ("https://[invalid/acme/widgets/pull/7", "unknown"), ("other/widgets#7", "unknown"), ("!7", "unknown")]:
        assert _score(ledger, [_rec("1", "ws-a", **{**gh, "mr": ref})], [row]) == {"1": want}, ref
    mr = row["mr"]
    for bad in ({"ref": None, "iid": 11, "web_url": "https://github.com/acme/widgets/pull/11"},  # its iid and URL say #11
                {"web_url": "https://private.example/acme/widgets/pull/7"}, {"web_url": "https://[invalid/acme/widgets/pull/7"},
                {"web_url": "https://github.com/other/widgets/pull/7"}):
        assert _score(ledger, [_rec("1", "ws-a", **gh)], [{**row, "mr": {**mr, **bad}}]) == {"1": "unknown"}, bad
    assert _score(ledger, [_rec("1", "ws-a", **gh)], [{**row, "project": "Acme/Widgets"}]) == {"1": "merged"}  # forges ignore case
    # a malformed or foreign ref matches no MR, yet its checkout, still in the scan, isn't removed
    at = {**row, "id": "/gone/ws-a"}
    for ref in ("https://[invalid/acme/widgets/pull/7", "other/widgets#7", "!7"):
        assert _score(ledger, [_rec("1", "ws-a", **{**gh, "mr": ref}, worktree_id="/gone/ws-a")], [at]) == {"1": "unknown"}, ref
    gl = {**_merged(web_url="https://gitlab.com/acme/widgets/-/merge_requests/1"), "forge": "gitlab"}
    assert _score(ledger, [_rec("1", "ws-a", mr="https://gitlab.com/acme/widgets/-/merge_requests/1#note_2")], [gl]) == {"1": "merged"}


def test_carry_time_scan_window_and_late_merge(ledger):
    # no valid time it was carried out (not the question's time instead): never due
    for bad in ("1700000000", "yesterday", None):
        assert _score(ledger, [{**_rec("1", "ws-a"), "answered": bad}], [_merged()]) == {}, bad
    # the scan stands for +24 h only when it was taken near then: none, unreadable, early or future scans say nothing
    for ts in (None, "bad", T0 + 60, NOW + 7 * DAY):
        snap = {"rows": [_row("ws-a", "ci_green")], **({"ts": ts} if ts is not None else {})}
        (ledger / "last.json").write_text(json.dumps(snap))
        assert _score(ledger, [_rec("1", "ws-a")]) == {"1": "unknown"}, ts
    (ledger / "last.json").write_text(json.dumps({"ts": (NOW - 60) * 1000, "rows": [_row("ws-a", "ci_green")]}))  # milliseconds
    assert _score(ledger, [_rec("1", "ws-a")]) == {"1": "advanced"}
    # a merge stamped after +24 h isn't this decision's result, nor one before it
    assert _score(ledger, [_rec("1", "ws-a")], [_merged(merged_at=T0 + DAY + 600)]) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a")], [_merged(merged_at=T0 - 600)]) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a")], [_merged(merged_at=T0 + 600)]) == {"1": "merged"}


def test_audited_merge_log_counts(ledger):
    for forge, ref in (("gitlab", "!1"), ("github", "#1")):
        rec = _rec("1", "ws-a", forge=forge, mr=ref)
        did = f"ran /usr/bin/python3 /opt/greenlight/scripts/audit.py checked-merge {forge}"  # orchestrate._act_cmd's argv[:4]
        log = {"ts": T0 + 600, "ws": "ws-a", "mr": ref, "did": did, "ok": True, "repo": "acme/widgets"}
        assert _score(ledger, [rec], None, logs=[log], now=T0 + 3 * DAY) == {"1": "merged"}, forge
        assert _score(ledger, [rec], None, logs=[{**log, "ok": False}], now=T0 + 3 * DAY) == {"1": "unknown"}, forge
        assert _score(ledger, [rec], None, logs=[{**log, "mr": ref[0] + "8"}], now=T0 + 3 * DAY) == {"1": "unknown"}, forge


def test_malformed_neighbours_never_strand_a_good_record(ledger):
    bad = [_rec("b1", "ws-b", did=[]), _rec("b2", "ws-b", kind=["x"]), _rec("b3", "ws-b", step=["threads"]),
           {**_rec("b4", "ws-b"), "id": {"not": "an id"}}, _rec("b5", "ws-b", outcome=["merged"]),
           _rec("b6", "ws-b", proposal="yes"), {**_rec("b7", "ws-b", outcome="merged"), "ts": "x", "answered": "x"}]
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a"), *bad])
    with (ledger / "decisions.jsonl").open("a") as f:
        f.write("42\n[1, 2]\n")
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [{**_row("ws-b", "done"), "mr": "#42"}, _merged()]}))
    _write(ledger / "log.jsonl", [])
    got = {o["id"]: o["outcome"] for o in decisions.record_outcomes(now=NOW)}
    assert got["1"] == "merged", got
    cal = decisions.calibrate()["agent-stuck"]  # "1" and the pre-scored b7; the malformed ones count nowhere
    assert (cal["outcome_n"], cal["outcome_good"]) == (2, 2), cal
    bench.compute(0)  # and bench reads the same journal without failing


def test_failed_audit_copy_is_repaired_without_a_new_score(ledger):
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answer_via="auto")])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_merged()]}))
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
    (ledger / "autonomy.jsonl.tmp").mkdir()  # the copy's write fails
    with pytest.raises(OSError):
        decisions.record_outcomes(now=NOW)
    assert json.loads((ledger / "decisions.jsonl").read_text())["outcome"] == "merged"
    (ledger / "autonomy.jsonl.tmp").rmdir()
    assert decisions.record_outcomes(now=NOW) == []
    assert json.loads((ledger / "autonomy.jsonl").read_text())["outcome"] == "merged"


def test_cap_reason_never_rounds_across_a_tier():
    why: list[str] = []
    p = autonomy.outcome_cap({"outcome_n": 119, "outcome_good": 113, "outcome_bands": {}}, 0.97, why)
    assert p < decisions.T1 and why == ["capped at 0.94: 113 of 119 such decisions moved the work on"]
    why = []
    assert autonomy.outcome_cap({"outcome_n": 20, "outcome_good": 19, "outcome_bands": {}}, 0.97, why) == 0.95 and "0.95" in why[0]


def test_malformed_evidence_matches_nothing_and_strands_nothing(ledger, monkeypatch):
    r = _rec("1", "ws-a")
    for junk in ([], 123):  # an unrelated row's unparseable web URL, before or after the good one
        assert _score(ledger, [r], [_row("ws-b", "done", {"web_url": junk}), _merged()]) == {"1": "merged"}, junk
    # a malformed question (an MR that's a number) is no re-ask of this one, nor a malformed decision any MR's
    later = {**_rec("2", "ws-a", answer=None, answered=None), "ts": T0 + 60, "mr": 2}
    assert _score(ledger, [r, later], [_merged()]) == {"1": "merged"}
    assert _score(ledger, [{**r, "mr": 8}], [_merged()]) == {"1": "unknown"}
    # a row whose MR contradicts itself (ref vs iid, forge vs its MR's forge) or isn't an object says nothing about any MR
    assert _score(ledger, [{**r, "mr": None}], [_merged(iid=9)]) == {"1": "unknown"}
    assert _score(ledger, [{**r, "mr": None, "step": "freeform"}], [{**_merged(), "mr": "#42"}]) == {"1": "unknown"}
    assert _score(ledger, [{**r, "forge": "gitlab"}], [{**_merged(forge="github"), "forge": "gitlab"}]) == {"1": "unknown"}
    # an evaluation that fails skips that record (on the trail) and still records the rest
    real = decisions.evaluate_outcome
    monkeypatch.setattr(decisions, "evaluate_outcome", lambda rec, *a: 1 / 0 if rec["id"] == "2" else real(rec, *a))
    assert _score(ledger, [r, _rec("2", "ws-b")], [_merged()]) == {"1": "merged"}
    assert any(e.get("kind") == "outcome_skip" and e.get("err") == "ZeroDivisionError"
               for e in map(json.loads, diag.path().read_text().splitlines()))


def test_mr_ref_and_url_parsing_edges(ledger):
    gl = {**_merged(web_url="https://gitlab.com/acme/widgets/-/merge_requests/1"), "forge": "gitlab"}
    for ref, want in [("https://github.com/acme/widgets/-/merge_requests/1", "unknown"),  # GitLab's path on GitHub
                      ("acme/widgets1", "unknown"), ("acme/widgets!1", "merged"), ("1", "merged"),
                      ("https://gitlab.com:8443/acme/widgets/-/merge_requests/1", "unknown")]:  # another host (port)
        assert _score(ledger, [_rec("1", "ws-a", mr=ref, forge="gitlab")], [gl]) == {"1": want}, ref
    pull = {**gl, "project": "acme/pull/42",
            "mr": {**gl["mr"], "web_url": "https://gitlab.com/acme/pull/42/-/merge_requests/1"}}  # a GitLab project named pull
    assert _score(ledger, [_rec("1", "ws-a", repo="acme/pull/42", forge="gitlab")], [pull]) == {"1": "merged"}
    gh = {**_row("ws-a", "done", {"ref": "#7", "iid": 7, "state": "merged", "merged_at": MERGED_AT, "web_url": "https://github.com/acme/widgets/pull/7"}),
          "forge": "github"}
    for bad in ({"iid": 8}, {"web_url": "https://github.com/acme/widgets/pull/8"}):  # one form names another PR
        assert _score(ledger, [_rec("1", "ws-a", mr="#7", forge="github")], [{**gh, "mr": {**gh["mr"], **bad}}]) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a", mr="7", forge="github")], [{**gh, "mr": {**gh["mr"], "ref": "!7"}}]) == {"1": "unknown"}
    start = time.monotonic()
    assert decisions._mr_part("a/b" + "7" * 4000 + "?") is False and time.monotonic() - start < 0.2


def test_merge_log_needs_a_merge_by_the_decisions_forge(ledger):
    rec = _rec("1", "ws-a", forge="gitlab", mr="!1")
    log = {"ts": T0 + 600, "ws": "ws-a", "mr": "1", "ok": True, "repo": "acme/widgets"}
    for did, want in [("ran /usr/bin/python3 /opt/scripts/audit.py checked-merge gitlab", "merged"), ("ran glab mr merge 1", "merged"),
                      ("ran /usr/bin/python3 /opt/scripts/audit.py checked-merge github", "unknown"), ("ran gh pr merge 1", "unknown"),
                      ("ran /bin/python /opt/check.py unchecked-merge gitlab", "unknown"), ("ran glab mr update 1", "unknown")]:
        assert _score(ledger, [rec], None, logs=[{**log, "did": did}], now=T0 + 3 * DAY) == {"1": want}, did


def test_window_edges_late_merge_step_and_unreadable_paths(ledger, monkeypatch, tmp_path):
    until = T0 + DAY
    for ts, want in [(until - decisions.LAST_SCAN_SLACK, "advanced"), (until - decisions.LAST_SCAN_SLACK - 1, "unknown"),
                     (NOW + decisions.CLOCK_SKEW, "advanced"), (NOW + decisions.CLOCK_SKEW + 1, "unknown")]:
        (ledger / "last.json").write_text(json.dumps({"ts": ts, "rows": [_row("ws-a", "ci_green")]}))
        assert _score(ledger, [_rec("1", "ws-a")]) == {"1": want}, ts
    for at, want in [(T0, "merged"), (T0 - 1, "unknown"), (until, "merged"), (until + 1, "unknown")]:
        assert _score(ledger, [_rec("1", "ws-a")], [_merged(merged_at=at)]) == {"1": want}, at
    # merged after +24 h: its post-merge step isn't this decision's progress; a huge stamp breaks nothing (the revert stands)
    assert _score(ledger, [_rec("1", "ws-a", step="merge")], [{**_merged(merged_at=until + 600), "next": {"step": "deploy"}}]) == {"1": "unknown"}
    revert = {"ts": T0 + 60, "ws": "ws-a", "repo": "acme/widgets", "reverted": True}
    assert _score(ledger, [_rec("1", "ws-a")], [_merged(state="opened", merged_at=10**400)], logs=[revert]) == {"1": "reverted"}
    # a checkout that can't be looked at, or an id that isn't a path, isn't proven gone
    kept = tmp_path / "kept"
    real_lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: (_ for _ in ()).throw(PermissionError(13, "denied")) if str(p) == str(kept)
                        else real_lstat(p, *a, **k))
    assert _score(ledger, [_rec("1", "ws-a", worktree_id=str(kept))], []) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a", worktree_id="ws-a-nowhere")], []) == {"1": "unknown"}


def test_audit_copy_marker_survives_failures_and_clears_once_landed(ledger, monkeypatch):
    marker = ledger / decisions._PENDING_COPY
    rec = _rec("1", "ws-a", answer_via="auto")
    _write(ledger / "decisions.jsonl", [rec])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_merged()]}))
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
    real_touch = type(marker).touch
    monkeypatch.setattr(type(marker), "touch", lambda self, *a, **k: (_ for _ in ()).throw(OSError(28, "full"))
                        if self.name == decisions._PENDING_COPY else real_touch(self, *a, **k))
    with pytest.raises(OSError):  # the marker can't be written: nor is the outcome, so nothing is owed unrecorded
        decisions.record_outcomes(now=NOW)
    assert "outcome" not in json.loads((ledger / "decisions.jsonl").read_text())
    monkeypatch.setattr(type(marker), "touch", real_touch)
    real_read = type(marker).read_text
    monkeypatch.setattr(type(marker), "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError(5, "EIO"))
                        if self.name == "autonomy.jsonl" else real_read(self, *a, **k))
    with pytest.raises(OSError):  # the audit (which says what was undone) can't be read: nothing is scored at all
        decisions.record_outcomes(now=NOW)
    assert "outcome" not in json.loads((ledger / "decisions.jsonl").read_text()) and not marker.exists()
    monkeypatch.setattr(type(marker), "read_text", real_read)
    real_log = autonomy.audit_log
    monkeypatch.setattr(autonomy, "audit_log", lambda: (_ for _ in ()).throw(OSError(5, "EIO")))
    with pytest.raises(OSError):  # scored, but the copy's read fails: still owed
        decisions.record_outcomes(now=NOW)
    assert marker.exists() and json.loads((ledger / "decisions.jsonl").read_text())["outcome"] == "merged"
    monkeypatch.setattr(autonomy, "audit_log", real_log)
    monkeypatch.setattr(type(marker), "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError(5, "EIO"))
                        if self.name == "decisions.jsonl" else real_read(self, *a, **k))
    with pytest.raises(OSError):  # nor does an unreadable decisions journal read as "nothing to copy"
        decisions.record_outcomes(now=NOW)
    assert marker.exists()
    monkeypatch.setattr(type(marker), "read_text", real_read)
    (ledger / "autonomy.jsonl").write_bytes(b'\xff\n{"act": "auto", "id": "a1", "record": "1"}\n')  # and a bad byte blocks nothing
    assert decisions.record_outcomes(now=NOW) == [] and not marker.exists()
    assert json.loads((ledger / "autonomy.jsonl").read_text())["outcome"] == "merged"
    seen = []
    real_copy = decisions._sync_autonomy_outcomes
    monkeypatch.setattr(decisions, "_sync_autonomy_outcomes", lambda owe: seen.append(owe) or real_copy(owe))
    assert decisions.record_outcomes(now=NOW) == [] and seen == []  # landed: the next idle pass touches nothing
    # an older scorer (nothing of its own to record) copies what a newer one owes before it clears the marker
    marker.touch()
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
    assert decisions.record_outcomes(now=T0) == [] and not marker.exists()
    assert json.loads((ledger / "autonomy.jsonl").read_text())["outcome"] == "merged"


def test_calibration_samples_need_a_choice_and_an_index(ledger, capsys, monkeypatch):
    prop = {"choice": "dispatch again", "index": 0, "prob": 0.97}
    recs = [_rec(str(i), "ws-a", proposal=prop, outcome="merged") for i in range(9)]
    recs += [_rec("y", "ws-a", proposal={**prop, "index": None}, outcome="restuck"),  # no index: its outcome only
             _rec("z", "ws-a", proposal=prop, choice=None)]                          # typed, no option: wrong
    cal = decisions.calibrate(recs)["agent-stuck"]
    assert (cal["n"], cal["right"], cal["outcome_bands"]["auto"]["outcome_n"], cal["outcome_bands"]["auto"]["outcome_good"]) == (10, 9, 10, 9)
    # the plain-text CLI prints a record with a malformed kind
    old = int(time.time()) - 2 * DAY
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", kind=["x"], answered=old), _rec("2", "ws-b", answered=old)])
    (ledger / "last.json").write_text(json.dumps({"ts": int(time.time()) - 60, "rows": []}))
    monkeypatch.setattr(sys, "argv", ["decisions.py", "outcomes"])
    decisions.main()
    assert capsys.readouterr().out.count("unknown") == 2


def test_cap_reasons_round_down_at_every_tier():
    why: list[str] = []
    assert autonomy.outcome_cap({"outcome_n": 17, "outcome_good": 11, "outcome_bands": {}}, 0.97, why) < decisions.T2
    assert why == ["capped at 0.64: 11 of 17 such decisions moved the work on"]


def test_audited_merge_log_with_spaces_and_only_audit_py(ledger):
    for forge, ref in (("gitlab", "!1"), ("github", "#1")):
        log = {"ts": T0 + 600, "ws": "ws-a", "mr": ref, "ok": True, "repo": "acme/widgets"}
        rec = _rec("1", "ws-a", forge=forge, mr=ref)
        for did, want in [(f"ran /Applications/Py 3/bin/python3 /opt/Green Light/scripts/audit.py checked-merge {forge}", "merged"),
                          (f"ran python3 audit.py checked-merge {forge}", "merged"),
                          (f"ran /usr/bin/python3 /opt/not-audit.py checked-merge {forge}", "unknown")]:
            assert _score(ledger, [rec], None, logs=[{**log, "did": did}], now=T0 + 3 * DAY) == {"1": want}, did
    # no forge field: the decision's own sigil says which forge's merge it can be
    log = {"ts": T0 + 600, "ws": "ws-a", "mr": "1", "ok": True, "did": "ran gh pr merge 1", "repo": "acme/widgets"}
    assert _score(ledger, [_rec("1", "ws-a", mr="!1")], None, logs=[log], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a", mr="#1")], None, logs=[log], now=T0 + 3 * DAY) == {"1": "merged"}


def test_marker_survives_an_older_scorer_clearing_before_publication(ledger, monkeypatch):
    marker = ledger / decisions._PENDING_COPY
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
    real_replace = os.replace
    real_touch = type(marker).touch

    older = []

    def publish_then_die(src, dst):
        if str(dst) == str(decisions.file()):
            # an older scorer (nothing due, the marker set) mid-write: it must wait for the lock, then see what's published
            older.append(threading.Thread(target=decisions.record_outcomes, kwargs={"now": T0 + DAY + 0.5}))
            older[-1].start()
            time.sleep(0.3)
            real_replace(src, dst)
            raise SystemExit  # the writer dies right after publishing, before its own copy
        real_replace(src, dst)

    def no_second_touch(self, *a, **k):
        if self.name == decisions._PENDING_COPY and "outcome" in (ledger / "decisions.jsonl").read_text():
            raise OSError(28, "full")
        return real_touch(self, *a, **k)

    for die in (True, False):
        _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
        marker.unlink(missing_ok=True)
        if die:
            monkeypatch.setattr(os, "replace", publish_then_die)
        else:
            monkeypatch.setattr(type(marker), "touch", no_second_touch)
        with pytest.raises((SystemExit, OSError)):
            _score(ledger, [_rec("1", "ws-a", answer_via="auto")], [_merged()], now=T0 + DAY + 1,
                   audit=[{"act": "auto", "id": "a1", "record": "1"}])
        monkeypatch.setattr(os, "replace", real_replace)
        monkeypatch.setattr(type(marker), "touch", real_touch)
        for t in older:
            t.join(10)
        assert not any(t.is_alive() for t in older)
        assert marker.exists() or "outcome" in json.loads((ledger / "autonomy.jsonl").read_text()), die  # owed, or paid
        assert decisions.record_outcomes(now=NOW) == [] and not marker.exists()
        assert json.loads((ledger / "autonomy.jsonl").read_text())["outcome"] == "merged", die


def test_malformed_rows_refs_and_actions(ledger):
    r = _rec("1", "ws-a", forge="gitlab")
    for bad in (["gitlab"], [], {}, 7):  # a malformed MR forge: that row says nothing about any MR; the next row still counts
        assert _score(ledger, [r], [_merged(forge=bad), _merged()]) == {"1": "merged"}, bad
        assert _score(ledger, [r], [_merged(forge=bad)]) == {"1": "unknown"}, bad
    assert _score(ledger, [r], [_merged(web_url=[])]) == {"1": "unknown"}  # its own row's URL unreadable
    for ref in ("acme/widgets1", "https://[bad/acme/widgets/-/merge_requests/1"):  # a ref that names no MR earns nothing
        assert _score(ledger, [{**r, "mr": ref}], [], events=[_move("ws-a", "ci_green")]) == {"1": "unknown"}, ref
    # a malformed picked action: whether it ran can't be told, so it's never due; a good neighbour still is
    assert _score(ledger, [{**r, "picked": 0, "acts": [{"id": ["fix"]}]}, _rec("2", "ws-b")],
                  [_merged(), _row("ws-b", "ci_green")]) == {"2": "advanced"}
    for k in (308, 309, 400):  # a merge stamp that's far off or overflows proves no in-window merge
        assert _score(ledger, [r], [_merged(merged_at=10**k)]) == {"1": "unknown"}, k
    # damaged neighbours (a huge answered, a NUL path, a lone surrogate) never strand the good one, nor bench
    neighbours = [{**_rec("2", "ws-b"), "answered": 10**400}, _rec("3", "ws-c", worktree_id="/bad\0path"),
                  _rec("4", "\ud800", answer=None, answered=None)]
    assert _score(ledger, [r, *neighbours], [_merged()])["1"] == "merged"
    bench.compute(0)


def test_url_hosts_and_ports():
    gl = "https://{}/acme/widgets/-/merge_requests/1"
    assert decisions._mr_url(gl.format(":8443")) is False  # a port, no host
    assert decisions._mr_url("https://github.com:443/acme/widgets/pull/1")["host"] == "github.com"  # the default port
    assert decisions._mr_url("https://github.com:443/acme/widgets/-/merge_requests/1") is False
    assert decisions._mr_url("https://github.com/acme/widgets/-/merge_requests/1") is False
    assert decisions._mr_url("https://github.com/a/b/c/pull/7") is False  # GitHub repos are owner/repo
    a, b = decisions._mr_url(gl.format("[::1]:1234")), decisions._mr_url(gl.format("[::1:1234]"))
    assert a["host"] != b["host"]
    assert decisions._mr_part("7" * 2049) is False and decisions._mr_url("https://github.com/a/b/pull/7?" + "x" * 2050) is False
    assert decisions._mr_part("acme/widgets#7")["project"] == "acme/widgets" and decisions._mr_part("acme/widgets7") is False


def test_calibration_index_and_agreement_cap_reason(ledger):
    for prop in ({"prob": .97}, {"prob": .97, "index": False}):  # no usable index: its outcome counts, no agreement sample
        k = decisions.calibrate([_rec("1", "ws-a", proposal=prop, outcome="restuck")])["agent-stuck"]
        assert (k["bands"]["auto"]["n"], k["outcome_bands"]["auto"]["outcome_n"]) == (0, 1), prop
    # 18 of 19 proposals right is 0.947: the reason says 0.94, never the tier-1 0.95
    recs = [_rec(str(i), "ws-a", proposal={"index": int(i == 0), "prob": .97}) for i in range(19)]
    p = autonomy.propose("agent-stuck", "Again?\nOptions: dispatch again | leave it", recs, {"auto": []})
    assert p["prob"] < decisions.T1 and p["why"].startswith("capped at 0.94: 18 of 19 such proposals"), p["why"]


# identity: every credit needs evidence about this decision's own MR, branch and time


def test_scan_merge_needs_the_forge_time_and_the_mr_identity(ledger):
    r = _rec("1", "ws-a")
    untimed = _row("ws-a", "done", {"ref": "!1", "state": "merged"})  # a later snapshot with no merged_at: when is unknown
    assert _score(ledger, [r], [untimed]) == {"1": "unknown"}
    assert _score(ledger, [r], [{**untimed, "next": {"step": "deploy"}}]) == {"1": "unknown"}  # nor its post-merge step
    late = _row("ws-a", "deploy", {"ref": "!1", "state": "merged", "merged_at": T0 + DAY + 600})
    assert _score(ledger, [r], [late]) == {"1": "unknown"}
    # merged before the decision (merge -> deploy -> verify, answered at deploy): the step it moved to is its progress
    before = _row("ws-a", "verify", {"ref": "!1", "state": "merged", "merged_at": T0 - 3600})
    assert _score(ledger, [_rec("1", "ws-a", step="deploy")], [before]) == {"1": "advanced"}
    assert _score(ledger, [r], [_merged()]) == {"1": "merged"}  # the same row, timed inside the window
    anonymous = _row("ws-a", "done", {"state": "merged", "merged_at": MERGED_AT})  # no ref, iid or URL: anyone's merge
    assert _score(ledger, [r], [anonymous]) == {"1": "unknown"}
    assert _score(ledger, [r], [{**anonymous, "next": {"step": "deploy"}}]) == {"1": "unknown"}  # nor its later step
    # a list-valued step is no step: no movement; a real one still is
    assert _score(ledger, [r], [_row("ws-a", ["ci_green"], {"ref": "!1"})]) == {"1": "unknown"}
    assert _score(ledger, [r], [_row("ws-a", "ci_green", {"ref": "!1"})]) == {"1": "advanced"}


def test_bare_merge_log_credits_no_same_named_workspace_elsewhere(ledger):
    did = "ran python3 /opt/greenlight/scripts/audit.py checked-merge github"
    a = _rec("1", "fix", repo="acme/widgets", forge="github", mr="#7", worktree_id="/w/a/fix")
    b = _rec("2", "fix", repo="other/widgets", forge="github", mr="#7", worktree_id="/w/b/fix")
    bare = {"ts": T0 + 600, "ws": "fix", "mr": "#7", "did": did, "ok": True}  # an older entry: name and number only
    assert _score(ledger, [a, b], None, logs=[bare], now=T0 + 3 * DAY) == {"1": "unknown", "2": "unknown"}
    for extra in ({"repo": "acme/widgets"}, {"path": "/w/a/fix"}, {"mr": "acme/widgets#7"}):  # orchestrate's entries name it
        got = _score(ledger, [a, b], None, logs=[bare | extra], now=T0 + 3 * DAY)
        assert got == {"1": "merged", "2": "unknown"}, extra


def test_a_switched_branchs_moves_are_not_the_decisions(ledger):
    r = _rec("1", "ws-a", branch="alpha", worktree_id="/w/ws-a")
    beta = {**_row("ws-a", "threads", {"ref": "!9"}), "id": "/w/ws-a", "branch": "beta"}
    plain = _move("ws-a", "ci_green", wt_h=diag.h(os.path.realpath("/w/ws-a")))  # an older event: the path alone
    assert _score(ledger, [r], [beta], events=[plain]) == {"1": "unknown"}
    assert _score(ledger, [r], [beta], events=[plain | {"branch_h": diag.h("beta")}]) == {"1": "unknown"}
    assert _score(ledger, [r], [beta], events=[{**plain, "to": "reverted"}]) == {"1": "unknown"}  # nor its revert
    assert _score(ledger, [r], [{**beta, "branch": "alpha"}], events=[plain]) == {"1": "advanced"}  # unswitched: it counts
    assert _score(ledger, [r], [beta], events=[{**plain, "to": "ci_green", "branch_h": diag.h("alpha")}]) == {"1": "advanced"}
    # without a scan, a move hashed to another branch is still not this one's
    (ledger / "last.json").unlink()
    assert _score(ledger, [r], None, events=[{**plain, "to": "ci_green", "branch_h": diag.h("beta")}]) == {"1": "unknown"}
    assert _score(ledger, [r], None, events=[{**plain, "to": "ci_green"}]) == {"1": "advanced"}


def test_a_revert_in_a_path_is_no_revert(ledger):
    rec = _rec("1", "ws-a", forge="github", mr="#1")
    log = {"ts": T0 + 600, "ws": "ws-a", "mr": "#1", "ok": True, "repo": "acme/widgets"}
    for did, want in [("ran python3 /opt/revert-123/scripts/audit.py checked-merge github", "merged"),
                      ("ran /opt/reverted/py audit.py checked-merge github", "merged"), ("reverted the merge", "reverted")]:
        assert _score(ledger, [rec], None, logs=[log | {"did": did}], now=T0 + 3 * DAY) == {"1": want}, did


def _held_history(good):
    """20 agreeing high-band answers to keep-draft, `good` of them moved the work on."""
    prop = {"choice": "keep draft", "index": 0, "prob": .99, "tier": 2, "provider": "history"}
    return [_rec(str(i), f"ws-{i}", kind="keep-draft", proposal=prop, choice=0, answer="keep draft",
                 outcome="advanced" if i < good else "restuck") for i in range(20)]


def test_opt_in_advice_skips_a_kind_its_outcomes_hold_back(ledger):
    assert [c["kind"] for c in autonomy.candidates(decisions.calibrate(_held_history(20)), {"auto": []})] == ["keep-draft"]
    assert autonomy.candidates(decisions.calibrate(_held_history(2)), {"auto": []}) == []
    assert autonomy.outcome_holds("keep-draft", decisions.calibrate(_held_history(2)))
    assert not autonomy.outcome_holds("keep-draft", decisions.calibrate(_held_history(20)))


def test_qualified_refs_branches_and_names(ledger):
    did = "ran python3 /opt/greenlight/scripts/audit.py checked-merge github"
    log = {"ts": T0 + 600, "ws": "fix", "did": did, "ok": True}
    # a decision whose MR names its project and a log whose ref does: the same PR
    q = _rec("1", "fix", repo=None, forge="github", mr="acme/widgets#7")
    assert _score(ledger, [q], None, logs=[log | {"mr": "acme/widgets#7"}], now=T0 + 3 * DAY) == {"1": "merged"}
    assert _score(ledger, [q], None, logs=[log | {"mr": "other/widgets#7"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    # a freeform decision (no MR) is never another project's merge, nor another branch's
    free = _rec("1", "fix", forge="github", mr=None, branch="alpha", worktree_id="/w/fix")
    assert _score(ledger, [free], None, logs=[log | {"mr": "other/widgets#7"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [free], None, logs=[log | {"mr": "acme/widgets#7"}], now=T0 + 3 * DAY) == {"1": "merged"}
    beta = log | {"mr": "#7", "path": "/w/fix", "repo": "acme/widgets", "branch": "beta"}
    assert _score(ledger, [free], None, logs=[beta], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [free], None, logs=[beta | {"branch": "alpha"}], now=T0 + 3 * DAY) == {"1": "merged"}
    # renamed since (a repo::path id): found by its path
    by_id = _rec("1", "fix", forge="github", mr="#7", worktree_id="acme/widgets::/w/fix")
    renamed = log | {"ws": "renamed", "mr": "#7", "path": "/w/fix", "repo": "acme/widgets"}
    assert _score(ledger, [by_id], None, logs=[renamed], now=T0 + 3 * DAY) == {"1": "merged"}
    # a lone-surrogate branch makes that target unknowable; the group's other target still lands
    for bad in ({"branch": "\ud800"}, {"step": "\ud800"}):
        group = {**_rec("1", "ws-a"), "workspaces": [{"workspace": "ws-a"}, {"workspace": "ws-b"} | bad]}
        assert _score(ledger, [group], [_merged()]) == {"1": "merged"}, bad
        # the malformed member matches nothing: a revert logged for ws-b isn't this group's
        revert = {"ts": T0 + 600, "ws": "ws-b", "reverted": True}
        assert _score(ledger, [group], [_merged()], logs=[revert]) == {"1": "merged"}, bad
    # the record's own name unhashable: left unscored (bench and the CLI couldn't show it), its neighbour still lands
    assert _score(ledger, [_rec("1", "\ud800"), _rec("2", "ws-a")], [_merged(ref="!2")]) == {"2": "merged"}
    bench.compute(0)
    # a qualified decision never takes another project's merge from a log naming only its repo
    assert _score(ledger, [q], None, logs=[log | {"repo": "other/widgets", "did": "ran gh pr merge 7"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    # a merge naming no MR could be any of the checkout's: no credit; naming #7 in the same project: the PR's
    assert _score(ledger, [q], None, logs=[log | {"repo": "Acme/Widgets", "did": "ran gh pr merge 7"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [q], None, logs=[log | {"repo": "Acme/Widgets", "mr": "#7", "did": "ran gh pr merge 7"}],
                  now=T0 + 3 * DAY) == {"1": "merged"}
    assert _score(ledger, [q], None, logs=[log | {"repo": "acme/widgets", "mr": "#8", "did": "ran gh pr merge 8"}],
                  now=T0 + 3 * DAY) == {"1": "unknown"}
    # the same path under another project's repo::path id is another checkout
    other = log | {"mr": "#7", "path": "/w/fix", "id": "other/widgets::/w/fix", "did": "ran gh pr merge 7"}
    by_id2 = _rec("1", "fix", repo=None, forge="github", mr="#7", worktree_id="acme/widgets::/w/fix")
    assert _score(ledger, [by_id2], None, logs=[other], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [by_id2], None, logs=[other | {"id": "acme/widgets::/w/fix"}], now=T0 + 3 * DAY) == {"1": "merged"}
    # cleanup's reason names a ref: no revert either
    gone = {"ts": T0 + 600, "name": "ws-a", "path": "/w/ws-a", "removed": True, "reason": "no MR/PR, branch merged into origin/revert-123"}
    # (a branch merge cleanup can't date: no merge credit, and no removal of the decision's doing)
    assert _score(ledger, [_rec("1", "ws-a", mr=None, worktree_id="/w/ws-a")], None, logs=[gone], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [_rec("1", "ws-a", mr=None, worktree_id="/w/ws-a")], None, logs=[gone | {"reason": "reverted"}],
                  now=T0 + 3 * DAY) == {"1": "reverted"}
    # a merge command's path is no revert, however it's spelled
    rec = _rec("1", "ws-a", forge="github", mr="#1")
    for path in ("/opt/Not Reverted Yet", "/opt/GL revert test", "/opt/revert"):
        entry = {"ts": T0 + 600, "ws": "ws-a", "mr": "#1", "ok": True, "repo": "acme/widgets",
                 "did": f"ran python3 {path}/scripts/audit.py checked-merge github"}
        assert _score(ledger, [rec], None, logs=[entry], now=T0 + 3 * DAY) == {"1": "merged"}, path


def test_outcome_hold_reads_the_kind_as_recorded_at_the_tier_one_line(ledger):
    def cal(good, kind="keep-draft", bands=True):
        recs = [{**r, "kind": kind} for r in _held_history(good)]
        return decisions.calibrate(recs if bands else [{k: v for k, v in r.items() if k != "proposal"} for r in recs])
    # one spelling per kind, the one decisions record (a step's own name for a guessed kind, non-ASCII included)
    assert autonomy.outcome_holds("ci_green", cal(0, "ci_green")) and not autonomy.outcome_holds("ci_green", cal(20, "ci_green"))
    assert autonomy.outcome_holds("检查", cal(0, "检查")) and not autonomy.outcome_holds("检查", cal(20, "检查"))
    assert autonomy.outcome_holds("keep-draft", cal(18))  # 18 of 20 (0.90): held
    assert not autonomy.outcome_holds("keep-draft", cal(19))  # 19 of 20 is 0.95: tier 1 stands
    assert not autonomy.outcome_holds("keep-draft", cal(20)) and not autonomy.outcome_holds("", cal(0, ""))
    # each half on its own. The whole kind: 9 of 20, none in a band
    assert autonomy.outcome_holds("keep-draft", cal(9, bands=False)) and not autonomy.outcome_holds("keep-draft", cal(20, bands=False))
    # the tier-1 band: 0 of 10 there, while the whole kind is 200 of 210 (0.952, at or above T1)
    healthy = [{**r, "id": f"h{i}", "kind": "keep-draft", "proposal": None, "outcome": "advanced"} for i, r in enumerate(_held_history(20) * 10)]
    band = [{**r, "kind": "keep-draft"} for r in _held_history(0)[:10]]
    assert autonomy.outcome_holds("keep-draft", decisions.calibrate(healthy + band))
    assert not autonomy.outcome_holds("keep-draft", decisions.calibrate(healthy + [{**r, "outcome": "advanced"} for r in band]))


def test_waiting_and_stuck_agents_go_by_how_often_you_take_the_pick(ledger, monkeypatch):
    """Their answers rarely move the work on within a day, yours included, so the outcome rate held them for good."""
    import greenlight
    now = 1_800_000_000.0
    monkeypatch.setattr(autonomy.time, "time", lambda: now)

    def recs(took, n, age=DAY, kind="agent-waiting", start=0, **kw):
        return [_rec(f"{kind}{start + i}", f"ws-{i}", kind=kind, outcome="restuck", answered=now - age, sure=.8,
                     acts=[{"id": "tell", "label": "A", "say": "Do A."}, {"id": "o1", "label": "B"}],
                     picked=0 if i < took else 1) | kw for i in range(n)]

    def held(rows, rid="ask", kind="agent-waiting"):
        _write(ledger / "decisions.jsonl", [*rows, _rec(rid, "ws", kind=kind, answer=None, answered=None)])
        return greenlight._outcome_held(rid, decisions)
    for kind in autonomy.PICK_KINDS:
        assert autonomy.outcome_holds(kind, decisions.calibrate(recs(20, 20, kind=kind)))  # the rule that held it
        assert not held(recs(18, 20, kind=kind), kind=kind) and held(recs(17, 20, kind=kind), kind=kind)  # 90%
    assert held(recs(20, 20, kind="review-verdict"), kind="review-verdict")  # any other kind still goes by its outcomes
    own = [{"id": "o0", "label": "A"}, {"id": "o1", "label": "B"}]  # the caller's own option, which it can give too (auto_ok)
    assert held(recs(0, 20, kind="agent-stuck", acts=own), kind="agent-stuck")
    assert not held(recs(0, 9))  # too few to say
    assert not held(recs(0, 20, age=8 * DAY) + recs(10, 10, start=20))  # what you picked before the window has lapsed
    assert held(recs(0, 20, age=8 * DAY) + recs(9, 9, start=20) + recs(0, 1, start=29)) is False  # 9 of the last 10
    assert held(recs(0, 20, age=8 * DAY) + recs(5, 5, start=20))  # too few in the window: the newest 10 decide
    auto = recs(3, 3, start=20, answer_via="auto")
    assert not held(recs(18, 18) + auto)  # its own answers are no evidence either way
    _write(ledger / "autonomy.jsonl", [{"id": r["id"], "act": "auto", "record": r["id"], "undone": 1} for r in auto])
    assert held(recs(18, 18) + auto)  # you undid them: 18 of 21
    (ledger / "autonomy.jsonl").unlink()
    (ledger / "autonomy.jsonl").mkdir()  # unreadable: can't vouch for an answer
    assert held(recs(20, 20))


def test_cleanup_merge_counts_only_when_its_merge_time_is_in_the_window(ledger):
    """A post-merge decision (deploy) that cleanup then removes: the merge came before it, so it isn't this decision's."""
    rec = _rec("1", "ws-a", step="deploy", mr="#7", forge="github", worktree_id="/w/gone/ws-a")  # a path that doesn't exist
    gone = {"ts": T0 + 600, "name": "ws-a", "path": "/w/gone/ws-a", "branch": "b", "reason": "MR #7 merged", "removed": True}
    for merged_at, want in [((T0 - 3600) * 1000, "unknown"), (MERGED_AT * 1000, "merged"), ((T0 + DAY + 60) * 1000, "unknown"),
                            (None, "unknown")]:
        entry = gone | ({"merged_at": merged_at} if merged_at else {})
        assert _score(ledger, [rec], None, logs=[entry], now=T0 + 3 * DAY) == {"1": want}, merged_at
        # a fresh empty scan with the checkout gone: still not a removal this decision caused
        assert _score(ledger, [rec], [], logs=[entry], now=T0 + DAY + 60) == {"1": want}, ("gone", merged_at)
        (ledger / "last.json").unlink()
    # any other removal still is one
    assert _score(ledger, [rec], None, logs=[gone | {"reason": "stale: no MR"}], now=T0 + 3 * DAY) == {"1": "removed"}


def test_conflicting_or_partial_identities_score_unknown(ledger):
    did = "ran gh pr merge 7"
    q = _rec("1", "fix", repo=None, forge="github", mr="acme/widgets#7", worktree_id="/w/fix")
    log = {"ts": T0 + 600, "ws": "fix", "mr": "#7", "did": did, "ok": True}
    # the same path, another project: not this decision's
    assert _score(ledger, [q], None, logs=[log | {"path": "/w/fix", "repo": "other/widgets"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [q], None, logs=[log | {"path": "/w/fix", "repo": "acme/widgets"}], now=T0 + 3 * DAY) == {"1": "merged"}
    # a revert naming no MR at the same path: only the decision's own project's
    revert = {"ts": T0 + 600, "ws": "fix", "path": "/w/fix", "reverted": True}
    assert _score(ledger, [q], None, logs=[revert | {"repo": "other/widgets"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [q], None, logs=[revert | {"repo": "acme/widgets"}], now=T0 + 3 * DAY) == {"1": "reverted"}
    # an entry whose id and path disagree names no one checkout
    p = _rec("1", "fix", forge="github", mr="#7", worktree_id="/w/a")
    assert _score(ledger, [p], None, logs=[log | {"id": "/w/a", "path": "/w/other", "repo": "acme/widgets"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    assert _score(ledger, [p], None, logs=[log | {"id": "/w/a", "path": "/w/a", "repo": "acme/widgets"}], now=T0 + 3 * DAY) == {"1": "merged"}


def test_a_revert_after_a_merge_command_still_counts(ledger):
    rec = _rec("1", "ws-a", forge="github", mr="#7")
    log = {"ts": T0 + 600, "ws": "ws-a", "mr": "#7", "ok": True, "repo": "acme/widgets"}
    for did, want in [("ran gh pr merge 7 then reverted the merge", "reverted"), ("ran gh pr merge 7", "merged"),
                      ("ran python3 /opt/revert-1/audit.py checked-merge github", "merged")]:
        assert _score(ledger, [rec], None, logs=[log | {"did": did}], now=T0 + 3 * DAY) == {"1": want}, did


def test_a_switched_scan_row_found_by_its_path_field(ledger):
    r = _rec("1", "ws-a", branch="alpha", worktree_id="/w/ws-a")
    beta = {**_row("ws-a", "threads", {"ref": "!9"}), "branch": "beta", "path": "/w/ws-a"}
    del beta["id"]
    move = _move("ws-a", "ci_green", wt_h=diag.h(os.path.realpath("/w/ws-a")))
    assert _score(ledger, [r], [beta], events=[move]) == {"1": "unknown"}
    assert _score(ledger, [r], [{**beta, "branch": "alpha"}], events=[move]) == {"1": "advanced"}


# unreadable evidence defers, ambiguity scores unknown, and every cap re-tiers P


def test_unreadable_evidence_defers_scoring_and_an_unreadable_audit_drops_the_proposal(ledger, monkeypatch):
    rec = _rec("1", "ws-a", answer_via="auto")
    revert = {"ts": T0 + 600, "ws": "ws-a", "repo": "acme/widgets", "mr": "!1", "reverted": True}
    _write(ledger / "decisions.jsonl", [rec])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_merged()]}))
    _write(ledger / "log.jsonl", [revert])
    real = decisions._read_strict

    def eio(path):
        if path.name == "log.jsonl":
            raise OSError(5, "EIO")
        return real(path)
    monkeypatch.setattr(decisions, "_read_strict", eio)
    with pytest.raises(OSError):
        decisions.record_outcomes(now=NOW)
    assert "outcome" not in json.loads((ledger / "decisions.jsonl").read_text())  # nothing scored on half the evidence
    monkeypatch.setattr(decisions, "_read_strict", real)
    assert [o["outcome"] for o in decisions.record_outcomes(now=NOW)] == ["reverted"]
    # an audit (autonomy.jsonl) that can't be read can't lose its undo corrections: no proposal at all, so it's asked
    monkeypatch.setattr(decisions, "_read_strict", lambda path: (_ for _ in ()).throw(OSError(5, "EIO"))
                        if path.name == "autonomy.jsonl" else real(path))
    with pytest.raises(OSError):
        decisions.calibrate([rec])
    assert autonomy.quiet_propose("keep-draft", "Draft?\nOptions: keep draft | mark ready") is None


def test_a_rotation_mid_read_never_drops_a_step_move(ledger, monkeypatch):
    r = _rec("1", "ws-a", worktree_id="/w/ws-a")
    move = _move("ws-a", "ci_green", wt_h=diag.h(os.path.realpath("/w/ws-a")))
    _write(ledger / "decisions.jsonl", [r])
    _write(diag.path(), [move])
    real = decisions._read_strict

    def rotating(path):  # the trail rotates (events.jsonl -> .1) right after .1 is read
        out = real(path)
        base = path.with_name("events.jsonl")
        if path.name == "events.jsonl.1" and base.exists():
            os.replace(base, path)
        return out
    monkeypatch.setattr(decisions, "_read_strict", rotating)
    assert [o["outcome"] for o in decisions.record_outcomes(now=T0 + 3 * DAY)] == ["advanced"]


def test_conflicting_or_name_only_identities_score_unknown(ledger):
    # a scan row whose id and path disagree names no checkout
    p = _rec("1", "fix", forge="gitlab", mr="!7", worktree_id="/w/a/fix")
    row = {**_row("fix", "done", {"ref": "!7", "state": "merged", "merged_at": MERGED_AT}), "id": "/w/a/fix"}
    assert _score(ledger, [p], [row]) == {"1": "merged"}
    assert _score(ledger, [p], [{**row, "path": "/w/b/fix"}]) == {"1": "unknown"}
    # two same-named decisions in two projects, one bare revert entry: neither's
    a = _rec("1", "fix", repo="acme/widgets", mr="#7", forge="github", worktree_id="/w/a/fix")
    b = _rec("2", "fix", repo="other/widgets", mr="#7", forge="github", worktree_id="/w/b/fix")
    bare = {"ts": T0 + 600, "ws": "fix", "mr": "#7", "did": "reverted the merge", "ok": True}
    assert _score(ledger, [a, b], None, logs=[bare], now=T0 + 3 * DAY) == {"1": "unknown", "2": "unknown"}
    assert _score(ledger, [a, b], None, logs=[bare | {"repo": "acme/widgets"}], now=T0 + 3 * DAY) == {"1": "reverted", "2": "unknown"}
    # a decision with no project (no repo, a bare ref): a scan row by its name alone isn't proof it's this one
    nameless = _rec("1", "fix", repo=None, mr="#7", forge="github")
    merged = {**_row("fix", "done", {"ref": "#7", "state": "merged", "merged_at": MERGED_AT}), "project": "other/widgets"}
    assert _score(ledger, [nameless], [merged]) == {"1": "unknown"}
    # a qualified ref is the project: another project's step move (by name) isn't this decision's
    q = _rec("1", "fix", repo=None, mr="acme/widgets#7", forge="github")
    mv = {**_move("fix", "ci_green"), "repo_h": diag.h("other/widgets")}
    assert _score(ledger, [q], None, events=[mv]) == {"1": "unknown"}
    assert _score(ledger, [q], None, events=[{**mv, "repo_h": diag.h("acme/widgets")}]) == {"1": "advanced"}
    assert _score(ledger, [q], None, events=[{k: v for k, v in mv.items() if k != "repo_h"}]) == {"1": "unknown"}
    # nor is another project's question at the same checkout path (naming no MR) a re-ask of it
    qp = {**q, "worktree_id": "/w/fix"}
    other = _rec("2", "fix", repo="other/widgets", mr=None, worktree_id="/w/fix", answered=T0 + 600)
    rows = [{**_row("fix", "threads"), "id": "/w/fix", "project": "acme/widgets"}]
    assert _score(ledger, [qp, other], rows)["1"] == "unknown"
    assert _score(ledger, [qp, {**other, "repo": "acme/widgets"}], rows)["1"] == "restuck"


def test_an_mr_that_names_no_mr_decides_nothing(ledger):
    review = _rec("1", "ws-a", step="review", role="review", mr="#7", forge="github")
    for mr in ({"state": "opened", "role": "review"}, {"state": "reverted"}, {"state": "merged", "merged_at": MERGED_AT}):
        assert _score(ledger, [review], [_row("ws-a", "done", mr)]) == {"1": "unknown"}, mr
    assert _score(ledger, [review], [_row("ws-a", "done", {"ref": "#7", "state": "opened", "role": "review"})]) == {"1": "advanced"}
    assert _score(ledger, [_rec("1", "ws-a", mr=None)], [_row("ws-a", "ci_green", {})]) == {"1": "advanced"}  # {}: no MR at all


def test_the_forges_merge_time_outranks_a_command_or_cleanup(ledger):
    rec = _rec("1", "ws-a", forge="github", mr="#7")
    cmd = {"ts": T0 + 600, "ws": "ws-a", "mr": "#7", "repo": "acme/widgets", "did": "ran gh pr merge 7", "ok": True}
    late = _row("ws-a", "done", {"ref": "#7", "state": "merged", "merged_at": T0 + DAY + 100})
    assert _score(ledger, [rec], [late], logs=[cmd]) == {"1": "unknown"}
    assert _score(ledger, [rec], [{**late, "mr": {**late["mr"], "merged_at": MERGED_AT}}], logs=[cmd]) == {"1": "merged"}
    assert _score(ledger, [rec], [_row("ws-a", "threads", {"ref": "#7"})], logs=[cmd]) == {"1": "merged"}
    # a command naming another number isn't this MR's merge
    assert _score(ledger, [rec], None, logs=[cmd | {"did": "ran gh pr merge 8"}], now=T0 + 3 * DAY) == {"1": "unknown"}
    # cleanup logged after +24 h, for a merge inside it, with the checkout gone and an empty scan: merged, not removed
    gone = _rec("1", "ws-a", forge="github", mr="#7", worktree_id="/w/gone/ws-a")
    entry = {"ts": T0 + DAY + 60, "name": "ws-a", "path": "/w/gone/ws-a", "reason": "MR #7 merged", "removed": True,
             "merged_at": MERGED_AT * 1000}
    assert _score(ledger, [gone], [], logs=[entry], now=T0 + DAY + 3600) == {"1": "merged"}


def test_only_an_affirmative_revert_counts(ledger):
    rec = _rec("1", "ws-a")
    base = {"ts": T0 + 600, "ws": "ws-a", "repo": "acme/widgets", "ok": True}
    for did, want in [("added label do-not-revert", "merged"), ("posted a comment asking them not to revert", "merged"),
                      ("reverted the merge", "reverted"), ("ran git revert abc123", "reverted"), ("MR !1 reverts it", "reverted")]:
        assert _score(ledger, [rec], [_merged()], logs=[base | {"did": did}]) == {"1": want}, did


def test_malformed_moves_picks_and_shared_ids_score_nothing(ledger):
    r = _rec("1", "ws-a", worktree_id="/w/ws-a")
    wt = diag.h(os.path.realpath("/w/ws-a"))
    for to in (["ci_green"], True, "threads", None):
        assert _score(ledger, [r], None, events=[_move("ws-a", to, wt_h=wt)]) == {"1": "unknown"}, to
    assert _score(ledger, [r], None, events=[_move("ws-a", "ci_green", wt_h=wt)]) == {"1": "advanced"}
    acts, plain = [{"id": "o0", "label": "dispatch again"}], _rec("1", "ws-a")
    for i in (1, -1, True):
        assert _score(ledger, [{**plain, "acts": acts, "picked": i}], [_merged()]) == {}, i
    assert _score(ledger, [{**plain, "acts": acts, "picked": 0}], [_merged()]) == {"1": "merged"}
    # two records sharing an id: whose outcome is it? neither is scored
    twin = {**_rec("1", "ws-b"), "answer": None, "answered": None}
    assert _score(ledger, [_rec("1", "ws-a"), twin], [_merged()]) == {}
    assert all("outcome_at" not in x for x in decisions.load())


def test_a_cap_that_moves_p_into_another_band_meets_that_bands_caps(ledger):
    def rec(i, prob, choice, outcome):
        return _rec(str(i), f"ws-{i}", kind="keep-draft", options=["keep draft", "mark ready"], answer=["keep draft", "mark ready"][choice],
                    choice=choice, proposal={"choice": "keep draft", "index": 0, "prob": prob}, outcome=outcome)
    recs = [rec(i, .97, 0, "advanced") for i in range(20)] + [rec(100 + i, .7, 1, "restuck") for i in range(10)]
    p = autonomy.propose("keep-draft", "Draft?\nOptions: keep draft | mark ready", recs, {"auto": ["keep-draft"]})
    assert p["prob"] < decisions.T2 and p["tier"] == 3, p  # 20/30 kind-wide lands in suggest, whose 0/10 then caps it


def test_the_agreement_cap_never_skips_the_outcome_cap_of_the_band_p_started_in(ledger, monkeypatch):
    opts = ["keep draft", "mark ready"]

    def rec(i, choice, outcome, prob=None):
        return _rec(str(i), f"ws-{i}", kind="keep-draft", options=opts, answer=opts[choice], choice=choice, outcome=outcome,
                    proposal={"choice": "keep draft", "index": 0, "prob": prob} if prob else None)
    # the auto band: 9 of 10 proposals agreed with (its agreement cap lowers P to .90, the suggest band) but 0 of 10 moved
    # the work on; 90 answers with no proposal did, so the whole kind's outcome rate (90/100) caps nothing at .90
    recs = [rec(i, 0 if i < 9 else 1, "restuck", .98) for i in range(10)] + [rec(100 + i, 0, "advanced") for i in range(90)]
    cal = decisions.calibrate(recs)["keep-draft"]
    assert cal["outcome_bands"]["auto"]["outcome_n"] == 10 and cal["outcome_bands"]["auto"]["outcome_good"] == 0, cal
    p = autonomy.propose("keep-draft", "Draft?\nOptions: keep draft | mark ready", recs, {"auto": ["keep-draft"]})
    assert p["prob"] < decisions.T2 and p["tier"] == 3, p  # never a preselected tier 2 (or a tier 1) answer
    assert "0 of 10 such decisions moved the work on" in p["why"], p
    # Full send: a sure pick from its model (P = .99) starts in the auto band too, and meets the same caps
    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: {"index": 0, "prob": .99, "provider": "fs-model"})
    p = autonomy.propose("keep-draft", "Draft?\nOptions: keep draft | mark ready", recs, {"auto": []}, full_send="fs-model")
    assert p["prob"] < decisions.T2 and p["tier"] == 3 and "full send" not in p["why"], p


def test_bench_groups_agree_or_are_unknown_and_reads_records_without_ts(ledger):
    now = time.time()
    t = now - 3 * DAY

    def orch(ts, ws, repo, harness):
        return {"ts": ts, "v": "abc", "comp": "t", "pid": 1, "kind": "orch", "did": "dispatched", "ws_h": diag.h(ws),
                "repo_h": diag.h(repo), "step": "threads", "harness": harness}
    _write(diag.path(), [orch(t - 900, "fix", "acme/widgets", "codex"), orch(t - 800, "fix", "other/widgets", "codex"),
                         orch(t - 60, "fix", "third/widgets", "claude")])
    group = {**_rec("1", None, answered=t, outcome="merged", repo=None, mr=None), "workspace": None,
             "workspaces": [{"workspace": "fix", "repo": "acme/widgets", "mr": "#7"}, {"workspace": "fix", "repo": "other/widgets", "mr": "#7"}]}
    qualified = _rec("2", "fix", answered=t, outcome="advanced", repo=None, mr="acme/widgets#7")
    no_ts = {k: v for k, v in _rec("3", "fix", answered=t, outcome="restuck").items() if k != "ts"}
    split = {**group, "id": "4", "workspaces": [{"workspace": "fix", "repo": "acme/widgets"}, {"workspace": "fix", "repo": "third/widgets"}]}
    _write(ledger / "decisions.jsonl", [group, qualified, no_ts, split])
    out = bench.compute(t - DAY, now=now)["outcomes"]
    harness = {r["harness"]: r["n"] for r in out["by_harness"]}
    # the group's members agree (codex); the qualified ref's project is acme's, not the later claude dispatch's; a record
    # without ts is still read; a group whose members disagree is unknown
    assert harness == {"codex": 3, "unknown": 1}, out
    assert sum(r["n"] for r in out["by_kind"]) == 4


def test_auto_answers_without_a_proposal_count_in_the_auto_band(ledger):
    """Full send's written answers carry no proposal: their outcomes are the auto band's, and can hold the kind."""
    human = [{**r, "id": f"h{i}", "kind": "keep-draft", "proposal": None, "outcome": "advanced"} for i, r in enumerate(_held_history(20) * 10)]
    auto = [_rec(f"a{i}", f"ws-{i}", kind="keep-draft", answer_via="auto", outcome="restuck") for i in range(10)]
    cal = decisions.calibrate(human + auto)
    assert cal["keep-draft"]["outcome_bands"]["auto"]["outcome_n"] == 10
    assert autonomy.outcome_holds("keep-draft", cal)  # 200 of 210 kind-wide is fine; 0 of 10 automatic answers isn't


def test_a_group_decision_scores_each_member(ledger):
    """decisions.record's shape for a grouped question: no workspace of its own, its members in `workspaces`."""
    group = {**_rec("1", None, mr=None), "workspace": None, "worktree_id": None, "repo": None,
             "workspaces": [{"workspace": "ws-a", "repo": "acme/widgets", "mr": "!1", "step": "threads"},
                            {"workspace": "ws-b", "repo": "acme/widgets", "mr": "!2", "step": "threads"}]}
    assert _score(ledger, [group], [_merged(), _row("ws-b", "threads", {"ref": "!2"})]) == {"1": "merged"}
    reask = _rec("2", "ws-b", mr="!2", answered=T0 + 600)  # the second member asked again on the same step
    assert _score(ledger, [group, reask], [_merged(), _row("ws-b", "threads", {"ref": "!2"})])["1"] == "restuck"


def test_a_failed_copy_read_keeps_the_marker_and_is_repaired_with_its_time(ledger, monkeypatch):
    _write(ledger / "decisions.jsonl", [_rec("1", "ws-a", answer_via="auto")])
    (ledger / "last.json").write_text(json.dumps({"ts": NOW - 60, "rows": [_merged()]}))
    _write(ledger / "autonomy.jsonl", [{"act": "auto", "id": "a1", "record": "1"}])
    decisions.load()  # warm: only the copy's own strict read of decisions.jsonl fails
    real = decisions._read_strict

    def flaky(path):
        if path == decisions.file():
            raise OSError(5, "EIO")
        return real(path)
    monkeypatch.setattr(decisions, "_read_strict", flaky)
    with pytest.raises(OSError):
        decisions.record_outcomes(now=NOW)
    assert (ledger / decisions._PENDING_COPY).exists() and "outcome" not in json.loads((ledger / "autonomy.jsonl").read_text())
    monkeypatch.setattr(decisions, "_read_strict", real)
    assert decisions.record_outcomes(now=NOW) == []
    copied = json.loads((ledger / "autonomy.jsonl").read_text())
    assert (copied["outcome"], copied["outcome_at"]) == ("merged", NOW) and not (ledger / decisions._PENDING_COPY).exists()


def test_reasks_and_window_edges_each_condition(ledger):
    r = _rec("1", "ws-a", worktree_id="/w/ws-a")
    rows = [{**_row("ws-a", "threads", {"ref": "!1"}), "id": "/w/ws-a"}]
    for change, want in [({}, "restuck"), ({"kind": "review"}, "unknown"), ({"step": "ci_green"}, "unknown"),
                         ({"answered": T0 + DAY + 1, "ts": T0 + DAY + 1}, "unknown")]:
        again = _rec("2", "ws-a", worktree_id="/w/ws-a", answered=T0 + 600, mr="!1") | change
        assert _score(ledger, [r, again], rows)["1"] == want, change
    until = T0 + DAY
    cmd = {"ws": "ws-a", "path": "/w/ws-a", "repo": "acme/widgets", "mr": "!1", "did": "ran glab mr merge 1", "ok": True}
    assert _score(ledger, [r], None, logs=[cmd | {"ts": until}], now=T0 + 3 * DAY) == {"1": "merged"}
    assert _score(ledger, [r], None, logs=[cmd | {"ts": until + 1}], now=T0 + 3 * DAY) == {"1": "unknown"}
    mv = _move("ws-a", "ci_green", wt_h=diag.h(os.path.realpath("/w/ws-a")))
    assert _score(ledger, [r], None, events=[mv | {"ts": until}], now=T0 + 3 * DAY) == {"1": "advanced"}
    assert _score(ledger, [r], None, events=[mv | {"ts": until + 1}], now=T0 + 3 * DAY) == {"1": "unknown"}


def test_carried_out_status(ledger):
    tell = [{"id": "tell", "label": "Tell it", "say": "go on"}]
    ran = _rec("1", "ws-a", acts=tell, picked=0, did="over", did_at=T0 + 60)
    assert _score(ledger, [ran], [_merged()]) == {"1": "merged"}  # the tick told it, then the question was over
    assert _score(ledger, [{**ran, "did": None, "did_at": None}], [_merged()]) == {}  # not carried out yet
    for did in ("stale", "failed", "late"):
        assert _score(ledger, [{**_rec("1", "ws-a"), "did": did}], [_merged()]) == {}, did


def test_kind_of_canonicalizes_and_migrates_step_spellings(ledger):
    """Issue #679: ci_green and ci-green canonicalize to one spelling so re-asks restuck and calibrate together."""
    assert decisions.kind_of(None, None, [{"step": "ci_green"}]) == "ci-green"
    assert decisions.kind_of("ci_green", None, []) == "ci-green"
    r1 = _rec("1", "ws-a", worktree_id="/w/ws-a", kind="ci_green", step="ci_green", mr="!1")
    r2 = _rec("2", "ws-a", worktree_id="/w/ws-a", kind="ci-green", step="ci_green", answered=T0 + 600, ts=T0 + 600, mr="!1")
    rows = [{**_row("ws-a", "ci_green", {"ref": "!1"}), "id": "/w/ws-a"}]
    assert _score(ledger, [r1, r2], rows)["1"] == "restuck"
    saved = decisions.load()
    assert [r["kind"] for r in saved] == ["ci-green", "ci-green"]
    cal = decisions.calibrate(saved)
    assert "ci-green" in cal and "ci_green" not in cal


def test_cleanup_log_repo_disambiguates_same_named_workspaces(ledger, tmp_path, monkeypatch, capsys):
    """Issue #680: cleanup Repo/scan/apply logs repo & forge so same-named workspaces in different repos can't collide."""
    import sys
    import cleanup

    # 1. Repo.__init__ populates forge for github/gitlab and leaves it None on unsupported hosts.
    monkeypatch.setattr(cleanup, "run", lambda *a, **k: None)
    urls = {"/r/gh": "https://github.com/acme/widgets.git", "/r/gl": "https://gitlab.com/acme/widgets.git",
            "/r/other": "https://bitbucket.org/acme/widgets.git"}
    monkeypatch.setattr(cleanup, "git", lambda path, *args, **k: urls[path] if args[:2] == ("remote", "get-url") else "origin/main")
    gh_repo, gl_repo, bad_repo = cleanup.Repo("/r/gh"), cleanup.Repo("/r/gl"), cleanup.Repo("/r/other")
    assert (gh_repo.project, gh_repo.forge, gh_repo.error) == ("acme/widgets", "github", None)
    assert (gl_repo.project, gl_repo.forge, gl_repo.error) == ("acme/widgets", "gitlab", None)
    assert bad_repo.forge is None and bad_repo.error

    # 2. cleanup.scan() propagates project & forge (and None on error) and cleanup.main() apply writes them to log.jsonl.
    wt_a, wt_b = tmp_path / "acme" / "fix", tmp_path / "err" / "fix-err"
    wt_a.mkdir(parents=True)
    wt_b.mkdir(parents=True)
    monkeypatch.setattr(cleanup, "LOG", ledger / "log.jsonl")
    monkeypatch.setattr(cleanup, "orca", lambda *a: {"worktrees": [
        {"id": "main-a", "repoId": "ra", "path": "/r/gh", "isMainWorktree": True},
        {"id": "wt-a", "repoId": "ra", "path": str(wt_a), "displayName": "fix", "branch": "feat"},
        {"id": "main-b", "repoId": "rb", "path": "/r/other", "isMainWorktree": True},
        {"id": "wt-b", "repoId": "rb", "path": str(wt_b), "displayName": "fix-err", "branch": "feat"},
    ]} if a[:2] == ("worktree", "list") else {})
    monkeypatch.setattr(cleanup, "busy_terminals", lambda: (set(), set()))
    monkeypatch.setattr(cleanup, "evaluate", lambda ew, repo, busy: ("candidate", "PR #7 closed"))
    monkeypatch.setattr(cleanup, "git", lambda path, *args, **k: urls[path] if args[:2] == ("remote", "get-url") else (
        "origin/main" if args[0] == "symbolic-ref" else ("tip" if args[0] == "rev-parse" else "")))
    scanned = {r["name"]: r for r in cleanup.scan()}
    assert (scanned["fix"]["project"], scanned["fix"]["forge"]) == ("acme/widgets", "github")
    assert (scanned["fix-err"]["project"], scanned["fix-err"]["forge"]) == (None, None)

    monkeypatch.setattr(cleanup, "scan", lambda: [scanned["fix"], scanned["fix-err"]])
    monkeypatch.setattr(cleanup, "still_busy", lambda _row: False)
    monkeypatch.setattr(cleanup, "outside_agent", lambda *a, **k: None)
    monkeypatch.setattr(cleanup, "ask_chief", lambda _rows: None)
    monkeypatch.setattr(cleanup, "_reap_open_sessions", list)
    monkeypatch.setattr(cleanup.time, "time", lambda: T0 + 120)
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "apply", "--json"])
    cleanup.main()
    capsys.readouterr()
    logged = {e["name"]: e for e in map(json.loads, (ledger / "log.jsonl").read_text().splitlines())}
    assert (logged["fix"]["repo"], logged["fix"]["forge"]) == ("acme/widgets", "github")
    assert "repo" not in logged["fix-err"] and "forge" not in logged["fix-err"]

    # 3. End-to-end: decisions.record_outcomes reads that real log.jsonl and disambiguates same-named workspaces across repos.
    r_acme = _rec("1", "fix", worktree_id=None, repo="acme/widgets", forge="github", mr="#7")
    r_other = _rec("2", "fix", worktree_id=None, repo="other/repo", forge="github", mr="#7")
    _write(ledger / "decisions.jsonl", [r_acme, r_other])
    got = {r["id"]: r["outcome"] for r in decisions.record_outcomes(now=NOW)}
    assert got == {"1": "removed", "2": "unknown"}


def test_orchestrate_merge_log_always_includes_mr_ref(ledger, monkeypatch):
    """Issue #681: orchestrate.ref_of uses forge sigil and _act_cmd populates mr on gh/glab/checked-merge logs."""
    import orchestrate

    assert orchestrate.ref_of({"forge": "github", "mr": {"iid": 8}}) == "#8"
    assert orchestrate.ref_of({"forge": "gitlab", "mr": {"iid": 8}}) == "!8"
    assert orchestrate._merge_ref("", ["gh", "pr", "merge", "8", "--squash"]) == "#8"
    assert orchestrate._merge_ref("", ["gh", "pr", "merge", "--squash", "-R", "acme/widgets", "8"]) == "#8"
    assert orchestrate._merge_ref("", ["gh", "pr", "merge", "--match-head-commit", "1234567", "8"]) == "#8"
    assert orchestrate._merge_ref("", ["glab", "mr", "merge", "--yes", "12"]) == "!12"
    assert orchestrate._merge_ref("", ["python3", "/s/audit.py", "checked-merge", "github", "acme/widgets", "8", "main", "abc", "def"]) == "#8"
    assert orchestrate._merge_ref("", ["python3", "/s/audit.py", "checked-merge", "gitlab", "acme/widgets", "12", "main", "abc", "def"]) == "!12"

    # End-to-end through real orchestrate.log -> log.jsonl -> decisions.record_outcomes
    monkeypatch.setattr(orchestrate, "LOG", ledger / "log.jsonl")
    monkeypatch.setattr(orchestrate, "guard_merge", lambda r, cmd, snap, peers: (cmd, None))
    monkeypatch.setattr(orchestrate, "run_cmd", lambda cmd: (True, "merged"))
    monkeypatch.setattr(orchestrate.ws_state, "record_activity", lambda *a, **k: None)
    monkeypatch.setattr(orchestrate.greenlight, "note", lambda *a, **k: None)
    monkeypatch.setattr(orchestrate.time, "time", lambda: T0 + 120)
    row = {"name": "ws-m", "path": "/w/ws-m", "id": "r::/w/ws-m", "project": "acme/widgets", "forge": "github",
           "branch": "feat", "next": {"step": "merge"}, "mr": {}}
    cmd_gh = ["gh", "pr", "merge", "--squash", "8"]
    orchestrate._act_cmd(row, "ws-m", {"cmd": cmd_gh, "action": "merge"}, "ws-m", "", {}, [])
    row2 = {**row, "name": "ws-c", "path": "/w/ws-c", "id": "r::/w/ws-c"}
    cmd_cm = ["python3", "/s/audit.py", "checked-merge", "github", "acme/widgets", "9", "main", "abc", "def"]
    orchestrate._act_cmd(row2, "ws-c", {"cmd": cmd_cm, "action": "merge"}, "ws-c", "", {}, [])

    entries = [json.loads(ln) for ln in (ledger / "log.jsonl").read_text().splitlines()]
    assert [(e["ws"], e["mr"], e["repo"]) for e in entries] == [("ws-m", "#8", "acme/widgets"), ("ws-c", "#9", "acme/widgets")]

    d1 = _rec("1", "ws-m", worktree_id="/w/ws-m", repo="acme/widgets", forge="github", mr="#8", step="merge")
    d2 = _rec("2", "ws-c", worktree_id="/w/ws-c", repo="acme/widgets", forge="github", mr="#9", step="merge")
    _write(ledger / "decisions.jsonl", [d1, d2])
    got = {r["id"]: r["outcome"] for r in decisions.record_outcomes(now=NOW)}
    assert got == {"1": "merged", "2": "merged"}
