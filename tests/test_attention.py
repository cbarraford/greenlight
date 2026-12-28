"""The one rule for interrupting (attention.py): what goes out, why, and never twice."""
from __future__ import annotations

import json
import os
import time

import pytest

import attention
import away
import decisions
import fullsend
import greenlight
import peers

NOW = 1_800_000_000.0
NEVER = {"enabled": True, "start": 0, "end": 0, "tz": "UTC", "interrupt": [], "at": 1}


def row(n, owner="me", *, on=None, goal="", **more):
    return {"id": f"w{n}", "name": f"ws{n}", "path": f"/w/{n}", "project": "acme/app", "forge": "github", "branch": f"b{n}", "goal": goal,
            "next": {"owner": owner, "step": "threads", "action": ""},
            "mr": {"iid": n, "ref": f"#{n}", "state": "opened", "target_branch": f"b{on}" if on else "main"}} | more


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"away": NEVER}))
    members: set[str] = set()
    elsewhere: dict = {}
    monkeypatch.setattr(fullsend, "members", dict)
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: r["id"] in members or None)
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": elsewhere})

    class Host:
        full_send, others = members, elsewhere

        def ask(self, n, kind="agent-stalled", key=None, **more):
            with decisions.book() as recs:
                recs.append(decisions.record("What now?", "ping", key or f"w{n}", [f"ws{n}"] if n else [], kind)
                            | {"id": f"q{len(recs) + 1}", "worktree_id": f"w{n}" if n else None} | more)

        def scan(self, *rows):
            (tmp_path / "last.json").write_text(json.dumps({"rows": rows}))

        def sent(self):
            f = tmp_path / "outbox.jsonl"
            return [(e["interrupt"], e["why"], e["stuck"]) for e in map(json.loads, f.read_text().splitlines())] if f.exists() else []
    return Host()


def test_two_stuck_is_one_interruption_a_third_one_reminder_and_a_fourth_nothing(host):
    rows = [row(1), row(2, "dependency", goal="Ship it (after #1)"), row(3, "greenlight", on=1)]
    host.scan(*rows)
    host.ask(1)
    assert attention.check(NOW) == ["blocking"] and attention.check(NOW + 60) == []
    host.scan(*rows, row(4, "me", on=3))  # behind w3, so behind w1 too
    assert attention.check(NOW + 120) == ["reminder"]
    host.scan(*rows, row(4, "me", on=3), row(5, "me", on=1))
    assert attention.check(NOW + 180) == []
    assert host.sent() == [("q1", "blocking", 2), ("q1", "reminder", 3)]


def test_gitlab_s_own_blockers_count(host):
    child = row(2, "dependency")
    child["mr"]["_blocked_by"] = [1]
    host.scan(row(1), child)
    host.ask(1)
    assert attention.check(NOW) == ["blocking"]


@pytest.mark.parametrize("child", [
    row(2, "working", on=1), row(2, "parked", on=1), row(2, "done", on=1), row(2, "me", on=1, project="acme/other"), row(2, "me")])
def test_a_lone_stalled_agent_is_silent(host, child):
    host.scan(row(1), child, row(3, "agent"))
    host.full_send.update({"w1", "w3"})  # w3 moves, so the work hasn't stopped
    host.ask(1)
    assert attention.check(NOW) == [] and host.sent() == []


def test_a_cheap_question_goes_out_once_work_piles_up_behind_it(host):
    host.scan(row(1), row(2, "working", on=1))
    host.ask(1)
    assert attention.check(NOW) == []
    host.scan(row(1), row(2, "greenlight", on=1))
    assert attention.check(NOW + 60) == ["blocking"]


def test_what_answers_itself_is_closed_or_nobody_knows_is_silent(host):
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1, deadline={"at": NOW + 900})
    host.ask(1, key="b", closed="resolved")
    host.ask(1, key="c", kind="made-up")
    assert attention.check(NOW) == []


def test_away_hours_send_nothing_and_what_still_holds_goes_out_after(host):
    away.save(NEVER | {"start": 180, "end": 480, "interrupt": ["agent-stalled"], "at": 2})
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1)
    night = NOW // 86400 * 86400 + 4 * 3600
    assert attention.check(night) == []
    assert attention.check(night + 5 * 3600) == ["blocking"]


def test_all_full_send_work_stopped_is_said_once(host):
    host.scan(row(1), row(2), row(3, "dependency"))
    host.full_send.update({"w1", "w2", "w3"})
    host.ask(1)
    host.ask(2)
    assert attention.check(NOW) == ["stopped"] and attention.check(NOW + 60) == []
    with decisions.book() as recs:
        recs[0]["answer"] = "yes"
    host.scan(row(1, "working"), row(2), row(3, "dependency"))
    assert attention.check(NOW + 120) == []
    host.scan(row(1, "done"), row(2), row(3, "dependency"))
    assert attention.check(NOW + 180) == ["stopped"]
    assert [q for q, _, _ in host.sent()] == ["q1", "q2"]


def test_work_moving_on_another_host_is_not_stopped(host):
    host.scan(row(1))
    host.full_send.add("w1")
    host.ask(1)
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "agent"}]}
    assert attention.check(NOW) == []
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "me"}, {"full_send": "", "owner": "agent"}]}
    assert attention.check(NOW) == ["stopped"]


def test_a_question_asked_again_is_not_sent_again(host):
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1)
    attention.check(NOW)
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
    host.ask(1)
    assert attention.check(NOW + 60) == []
    with decisions.book() as recs:
        recs[1]["closed"] = "resolved"
    host.ask(1)  # it cleared up and came back: a new question
    assert attention.check(NOW + 120) == ["blocking"]


def test_a_forge_outage_is_silent_but_an_expired_login_that_stops_the_work_is_not(host):
    host.full_send.add("w1")
    host.ask(0, kind="forge-outage", key="@github-down")
    host.scan(row(1, "agent", _stale_down=True, _stale_class="network"))
    assert attention.check(NOW) == []
    host.scan(row(1, "agent", _stale_down=True, _stale_class="auth"))
    assert attention.check(NOW) == ["stopped"]


def test_a_failed_automation_counts_only_when_the_work_stopped(host):
    (greenlight.STATE / "automations.json").write_text(json.dumps({"greenlight": {"kind": "orchestrator"}, "weekly": {"prompt": "x"}}))
    host.scan(row(1, "agent"))
    host.full_send.add("w1")
    host.ask(0, kind="automation-failed", key="@auto-fail:weekly")
    host.ask(0, kind="automation-failed", key="@auto-fail:greenlight")
    now = time.time()
    assert attention.check(now) == []  # starts the clock
    assert attention.check(now + 60) == []
    os.utime(attention._worked_file(), (now - attention.STOPPED_SECS,) * 2)
    assert attention.check(now) == ["stopped"] and host.sent()[0][0] == "q2"
    attention.check(now, worked=True)
    assert time.time() - attention._worked_file().stat().st_mtime < 60


def test_a_dead_timer_counts_when_that_host_has_full_send_work(host):
    host.scan()
    host.ask(0, kind="automation-failed", key="@timer:mini")
    host.others["mini"] = {"rows": [{"full_send": "", "owner": "agent"}]}
    assert attention.check(NOW) == []
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "agent"}]}
    assert attention.check(NOW) == ["stopped"]


def test_no_judgment_calls_stops_the_work(host):
    host.scan(row(1, "agent"))
    host.ask(0, kind="auth-outage", key="@auth-outage:1")
    assert attention.check(NOW) == []
    host.full_send.add("w1")
    assert attention.check(NOW) == ["stopped"]


def test_after_workspace_with_actionable_review_fixes_is_not_stuck(host):
    host.scan(row(1), row(2, "agent", goal="Ship it (after #1)"))  # default step is "threads" (allowed by _after_allows)
    host.ask(1)
    assert attention.check(NOW) == []
    host.scan(row(1), row(2, "dependency", goal="Ship it (after #1)"))
    assert attention.check(NOW + 60) == ["blocking"]


def test_dead_timer_and_host_outages_wait_while_another_host_moves(host):
    (greenlight.STATE / "automations.json").write_text(json.dumps({"greenlight": {"kind": "orchestrator"}}))
    host.scan(row(1, "agent"))
    host.full_send.add("w1")
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "agent"}]}
    host.ask(0, kind="automation-failed", key="@timer:mini")
    assert attention.check(NOW) == []  # local host w1 is still moving
    host.scan(row(1, "me"))
    host.others["box2"] = {"rows": [{"full_send": "yes", "owner": "agent"}]}
    assert attention.check(NOW + 60) == []  # another peer is still moving
    host.others["box2"] = {"rows": [{"full_send": "yes", "owner": "me"}]}
    assert attention.check(NOW + 120) == ["stopped"]

    # Local auth-outage and orchestrator-down also wait while a peer moves
    with decisions.book() as recs:
        recs[0]["answer"] = "ok"
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "agent"}]}
    host.ask(0, kind="auth-outage", key="@auth-outage:1")
    assert attention.check(NOW + 180) == []
    host.others["mini"] = {"rows": [{"full_send": "yes", "owner": "me"}]}
    assert attention.check(NOW + 240) == ["stopped"]


def test_superseded_chain_across_away_hours_and_clock_step_is_not_sent_again(host):
    away.save(NEVER | {"start": 180, "end": 480, "at": 2})
    night = NOW // 86400 * 86400 + 4 * 3600
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1)
    assert attention.check(night - 7200) == ["blocking"]
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
    host.ask(1)  # q2 during away hours (never seen by attention.check)
    assert attention.check(night) == []
    with decisions.book() as recs:
        recs[1]["closed"] = "superseded"
    host.ask(1, ts=int(night) - 7200)  # q3 after backward clock step
    assert attention.check(night + 5 * 3600) == []
    assert decisions.load()[2]["attention"]["origin"] == "q1"


def test_a_different_question_on_the_same_key_still_interrupts(host):
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1, step="reviewed", sha="aaa")
    assert attention.check(NOW) == ["blocking"]
    with decisions.book() as recs:
        recs[0]["closed"] = "superseded"
    host.ask(1, step="verified", sha="bbb")
    assert attention.check(NOW + 60) == ["blocking"]


def test_stuck_behind_is_order_independent_when_soft_and_hard_edges_meet():
    # w3 has actionable review fixes (soft "(after #1)" allowed) AND is hard-stacked on w2 (which waits on w1).
    # Regardless of row order, w3 is blocked by w2.
    w1 = row(1, "me")
    w2 = row(2, "working", on=1)
    w3 = row(3, "agent", on=2, goal="Ship it (after #1)")
    assert attention.stuck_behind({"w1"}, [w1, w2, w3]) == ["w3"]
    assert attention.stuck_behind({"w1"}, [w3, w2, w1]) == ["w3"]
    assert attention.stuck_behind({"w1", "w2"}, [w2, w1, w3]) == ["w3"]
    assert attention.stuck_behind({"w1", "w2"}, [w1, w2, w3]) == ["w3"]


def test_legacy_attention_record_without_origin_backfills_origin_on_supersede(host):
    host.scan(row(1), row(2, "me", on=1))
    host.ask(1)
    with decisions.book() as recs:
        recs[0]["attention"] = {"why": "blocking", "ts": int(NOW), "stuck": ["w2"]}  # pre-upgrade shape
        recs[0]["closed"] = "superseded"
    host.ask(1)
    assert attention.check(NOW + 60) == []
    assert decisions.load()[1]["attention"]["origin"] == "q1"


def test_in_place_reopen_clears_stale_attention_and_versions_origin(host):
    now = time.time()
    host.scan(row(1), row(2, "me", on=1))
    q1 = decisions.asked("Agent stuck v1?\nOptions: Retry | Park", "ping", key="w1", ws=["ws1"], kind="agent-stalled")
    assert attention.check(now) == ["blocking"]
    # Supersede q1 with q2 (inherits q1's attention), then resolve and reopen q2 in place via match_ping
    q2 = decisions.asked("Agent stuck v2?\nOptions: Retry | Park", "ping", key="w1", ws=["ws1"], kind="agent-stalled")
    assert q2 != q1 and attention.check(now + 30) == []
    decisions.resolve("w1", "cleared")
    got = decisions.match_ping("Agent stuck v2?\nOptions: Retry | Park", key="w1", ws=["ws1"], kind="agent-stalled", now=now + 60)
    assert got["deduped"] and got["reopened"] and got["id"] == q2
    # Must NOT inherit q1's stale attention when nothing is stuck, and must interrupt fresh with versioned origin when stuck
    host.scan(row(1))
    assert attention.check(now + 90) == []
    assert next(r for r in decisions.load() if r["id"] == q2)["attention"] is None
    host.scan(row(1), row(2, "me", on=1))
    assert attention.check(now + 120) == ["blocking"]
    assert next(r for r in decisions.load() if r["id"] == q2)["attention"]["origin"] == f"{q2}#1"

    # Manual reopen_record() also clears attention, increments attention_gen, re-interrupts directly with versioned origin,
    # and stops a superseding record from inheriting q1
    decisions.resolve("w1", "cleared again")
    assert decisions.reopen_record(q2)["ok"]
    reopened = next(r for r in decisions.load() if r["id"] == q2)
    assert reopened["attention"] is None and reopened["attention_gen"] == 2
    assert attention.check(now + 150) == ["blocking"]
    assert next(r for r in decisions.load() if r["id"] == q2)["attention"]["origin"] == f"{q2}#2"

    decisions.resolve("w1", "cleared third time")
    assert decisions.reopen_record(q2)["ok"]
    q3 = decisions.asked("Agent stuck v3?\nOptions: Retry | Park", "ping", key="w1", ws=["ws1"], kind="agent-stalled")
    assert q3 != q2 and attention.check(now + 180) == ["blocking"]

    # Malformed persisted attention_gen values never crash match_ping or reopen_record
    for bad in ("invalid", {"a": 1}, -1, True):
        decisions.resolve("w1", "reset")
        with decisions.book() as recs:
            next(r for r in recs if r["id"] == q3)["attention_gen"] = bad
        got_bad = decisions.match_ping("Agent stuck v3?\nOptions: Retry | Park", key="w1", ws=["ws1"], kind="agent-stalled", now=now + 200)
        assert got_bad["reopened"] and next(r for r in decisions.load() if r["id"] == q3)["attention_gen"] == 1
        decisions.resolve("w1", "reset2")
        with decisions.book() as recs:
            next(r for r in recs if r["id"] == q3)["attention_gen"] = bad
        assert decisions.reopen_record(q3)["ok"]
        assert next(r for r in decisions.load() if r["id"] == q3)["attention_gen"] == 1
