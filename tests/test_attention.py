"""The one rule for interrupting (attention.py): what goes out, why, and never twice."""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

import asks
import attention
import autonomy
import away
import dash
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


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: None)  # a question goes out in its plain form: never a real model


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
    rows = [row(1), row(2, "dependency", goal="Ship it (after #1)"), row(3, "dependency", on=1)]
    host.scan(*rows)
    host.ask(1)
    assert attention.check(NOW) == ["blocking"] and attention.check(NOW + 60) == []
    host.scan(*rows, row(4, "me", on=3))  # behind w3, so behind w1 too
    assert attention.check(NOW + 120) == ["reminder"]
    host.scan(*rows, row(4, "me", on=3), row(5, "me", on=1))
    assert attention.check(NOW + 180) == []
    assert host.sent() == [("q1", "blocking", 2), ("q1", "reminder", 3)]


def test_gitlab_s_own_blockers_count(host):
    child = row(2, "dependency", forge="gitlab")
    child["mr"]["blocked_by"] = [1]
    host.scan(row(1, forge="gitlab"), child)
    host.ask(1)
    assert attention.check(NOW) == ["blocking"]


def test_cross_forge_same_project_and_iid_do_not_collide(host):
    child = row(2, "dependency", forge="gitlab", goal="Ship it (after #1)")
    child["mr"]["blocked_by"] = [1]
    host.scan(row(1, forge="github"), child)  # same project ("acme/app") & iid (1), different forge
    host.ask(1)
    assert attention.check(NOW) == []


def test_malformed_blocked_by_does_not_crash(host):
    child = row(2, "dependency")
    child["mr"]["blocked_by"] = 1
    host.scan(row(1), child)
    host.ask(1)
    assert attention.check(NOW) == []


@pytest.mark.parametrize("child", [
    row(2, "working", on=1), row(2, "ci", on=1), row(2, "agent", on=1), row(2, "greenlight", on=1),
    row(2, "reviewers", on=1), row(2, "parked", on=1), row(2, "done", on=1),
    row(2, "me", on=1, project="acme/other"), row(2, "me")])
def test_a_lone_stalled_agent_is_silent(host, child):
    host.scan(row(1), child, row(3, "agent"))
    host.full_send.update({"w1", "w3"})  # w3 moves, so the work hasn't stopped
    host.ask(1)
    assert attention.check(NOW) == [] and host.sent() == []


def test_a_cheap_question_goes_out_once_work_piles_up_behind_it(host):
    host.scan(row(1), row(2, "working", on=1))
    host.ask(1)
    assert attention.check(NOW) == []
    host.scan(row(1), row(2, "dependency", on=1))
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
    # w3 has a disallowed soft "(after #1)" step (no_conflicts) AND is hard-stacked on w2 (which waits on w1).
    # Regardless of row order, the soft hold still marks w3 stuck, while an allowed prep step (threads) stays moving.
    w1 = row(1, "me")
    w2 = row(2, "working", on=1)
    w3_blocked = row(3, "agent", on=2, goal="Ship it (after #1)", next={"owner": "agent", "step": "no_conflicts", "action": ""})
    assert attention.stuck_behind({"w1"}, [w1, w2, w3_blocked]) == ["w3"]
    assert attention.stuck_behind({"w1"}, [w3_blocked, w2, w1]) == ["w3"]
    assert attention.stuck_behind({"w1", "w2"}, [w2, w1, w3_blocked]) == ["w3"]
    assert attention.stuck_behind({"w1", "w2"}, [w1, w2, w3_blocked]) == ["w3"]
    w3_moving = row(3, "agent", on=2, goal="Ship it (after #1)")  # default step is "threads" (moving)
    assert attention.stuck_behind({"w1"}, [w1, w2, w3_moving]) == []
    assert attention.stuck_behind({"w1", "w2"}, [w2, w1, w3_moving]) == []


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


def _asked_lines(tmp_path):
    """What the app is sent, in order: each question's kind and whether it has a deadline, or "interrupt"."""
    return ["interrupt" if "interrupt" in e else (e["ping_kind"], bool(e.get("deadline")))
            for e in map(json.loads, (tmp_path / "outbox.jsonl").read_text().splitlines())]


@pytest.mark.parametrize("dedupe", [True, False])
def test_the_same_open_question_under_a_new_kind_is_weighed_afresh(host, tmp_path, dedupe):
    """The host keeps the record, and the app drops its interrupt with the old kind: it has to hear the new kind, then the interrupt."""
    host.scan(row(1), row(2, "me", on=1))

    def ask(kind):
        return greenlight.ping("Agent stuck?\nOptions: Retry | Park", key="w1", kind=kind, dedupe=dedupe)
    rid = ask("agent-stalled")["asked"]
    assert attention.check(NOW) == ["blocking"]
    ask("agent-stalled")
    assert attention.check(NOW + 30) == []  # only asked again: told once
    ask("ci-outage")
    assert attention.check(NOW + 60) == ["blocking"]
    assert [r["id"] for r in decisions.load()] == [rid]
    assert decisions.load()[0]["attention"]["origin"] == f"{rid}#1"  # a new one for the phone too
    assert attention.check(NOW + 90) == []
    ask("agent-stalled")
    assert attention.check(NOW + 120) == ["blocking"]  # and back again
    assert _asked_lines(tmp_path) == [("agent-stalled", False), "interrupt", ("ci-outage", False), "interrupt", ("agent-stalled", False), "interrupt"]


def test_the_same_open_question_with_a_deadline_is_weighed_afresh_once_it_goes(host, tmp_path, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    first = row(1)
    first["next"] |= {"step": "ready", "action": "mark ready"}
    first["mr"]["draft"] = True
    host.scan(first, row(2, "me", on=1))

    def ask(*deadline_kinds):
        autonomy.save_settings({"deadline": list(deadline_kinds), "round_times": ["16:00"], "round_tz": "UTC"})
        return greenlight.ping("ws1: PR #1 is ready.\nOptions: mark ready | keep draft", key="w1", kind="keep-draft", dedupe=False)["asked"]
    rid = ask()
    assert attention.check(NOW) == ["blocking"]
    assert ask("keep-draft") == rid and attention.check(NOW + 30) == []  # it answers itself at the round
    assert ask() == rid and attention.check(NOW + 60) == ["blocking"]
    assert decisions.load()[0]["attention"]["origin"] == f"{rid}#1"
    assert _asked_lines(tmp_path) == [("keep-draft", False), "interrupt", ("keep-draft", True), ("keep-draft", False), "interrupt"]


@pytest.mark.parametrize("last", ["reworded", "reworded again"])
def test_a_question_reworded_with_a_deadline_ends_the_old_interrupt(host, monkeypatch, last):
    """The app dropped it when the deadline came: whatever is asked once the deadline goes can interrupt again."""
    monkeypatch.setattr(autonomy, "decide", None)
    first = row(1)
    first["next"] |= {"step": "ready", "action": "mark ready"}
    first["mr"]["draft"] = True
    host.scan(first, row(2, "me", on=1))

    def ask(words, *deadline_kinds):
        autonomy.save_settings({"deadline": list(deadline_kinds), "round_times": ["16:00"], "round_tz": "UTC"})
        greenlight.ping(f"ws1: PR #1 is {words}.\nOptions: mark ready | keep draft", key="w1", kind="keep-draft", dedupe=False)
    ask("ready")
    assert attention.check(NOW) == ["blocking"]
    ask("reworded", "keep-draft")
    assert decisions.load()[-1]["deadline"] and attention.check(NOW + 30) == []
    ask(last)
    assert attention.check(NOW + 60) == ["blocking"]


def test_the_app_hears_a_kind_that_comes_back_even_when_the_options_were_spaced_otherwise(host, tmp_path):
    for options, kind in (("Yes | No", "agent-stalled"), ("Yes|No", "ci-outage"), ("Yes | No", "agent-stalled")):
        greenlight.ping(f"Retry?\nOptions: {options}", key="w1", kind=kind, dedupe=False)
    assert len(decisions.load()) == 1
    assert _asked_lines(tmp_path) == [("agent-stalled", False), ("ci-outage", False), ("agent-stalled", False)]


def test_the_app_hears_that_a_reopened_question_lost_its_deadline(host, tmp_path, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    first = row(1)
    first["next"] |= {"step": "ready", "action": "mark ready"}
    first["mr"]["draft"] = True
    host.scan(first)

    def ask(*deadline_kinds, dedupe=False):
        autonomy.save_settings({"deadline": list(deadline_kinds), "round_times": ["16:00"], "round_tz": "UTC"})
        greenlight.ping("ws1: PR #1 is ready.\nOptions: mark ready | keep draft", key="w1", kind="keep-draft", dedupe=dedupe)
    ask()
    greenlight.resolve("w1", "green")
    ask("keep-draft", dedupe=True)
    ask()
    sent = [json.loads(x) for x in (tmp_path / "outbox.jsonl").read_text().splitlines()]
    assert len(decisions.load()) == 1 and "deadline" not in decisions.load()[0]
    assert [("reopen" in e, bool(e.get("deadline"))) for e in sent if "resolve" not in e] == [(False, False), (True, True), (False, False)]


def test_a_reworded_question_that_changes_kind_and_back_does_not_inherit_the_old_interrupt(host):
    host.scan(row(1), row(2, "me", on=1))

    def ask(text, kind="agent-stalled"):
        return greenlight.ping(f"{text}\nOptions: Retry | Park", key="w1", kind=kind, dedupe=False)["asked"]
    ask("Agent stuck?")
    assert attention.check(NOW) == ["blocking"]
    new = ask("Agent still stuck?")  # the app moves the interrupt to it, and no check has run yet
    assert ask("Agent still stuck?", "ci-outage") == new and ask("Agent still stuck?") == new  # the app drops it here
    assert attention.check(NOW + 60) == ["blocking"]


def test_a_check_waits_until_the_app_has_been_sent_the_question(host, tmp_path, monkeypatch):
    """A check between a question's record and its outbox line would interrupt for something the app hasn't heard yet."""
    host.scan(row(1), row(2, "me", on=1))
    real, checks = greenlight.outbox, []

    def slow_outbox(ev):
        if "text" in ev:
            checks.append(threading.Thread(target=attention.check, args=(NOW,)))
            checks[0].start()
            checks[0].join(0.5)
        real(ev)
    monkeypatch.setattr(greenlight, "outbox", slow_outbox)
    greenlight.ping("Agent stuck?\nOptions: Retry | Park", key="w1", kind="agent-stalled")
    checks[0].join(10)
    assert _asked_lines(tmp_path) == [("agent-stalled", False), "interrupt"]


def _setup_gitlab_scan(tmp_path, monkeypatch, mrs_by_iid, *, blocks_by_iid=None, fail_class=None):
    """Wire a real greenlight.scan(save=True) over a single-forge GitLab workspace pair without network."""
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setenv("GREENLIGHT_ME", "octo")
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"away": NEVER}))
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": {}})
    wts = []
    for iid, mr in sorted(mrs_by_iid.items()):
        p = tmp_path / "wt" / f"ws{iid}"
        p.mkdir(parents=True, exist_ok=True)
        wts.append({
            "worktreeId": f"w{iid}", "displayName": f"ws{iid}", "path": str(p), "repoId": "r1",
            "branch": f"refs/heads/{mr['source_branch']}", "comment": f"Merge !{iid}: ws{iid}",
            "linkedGitLabMR": iid, "agents": [],
        })
    full = [{"id": "r1", "repoId": "r1", "projectId": "git:gitlab.com/acme/widgets"}]
    blocks = blocks_by_iid or {}

    def fake_orca(*a, **_kw):
        if a[:2] == ("worktree", "ps"):
            return {"worktrees": wts}
        if a[:2] == ("worktree", "list"):
            return {"worktrees": full}
        return {"terminals": []}

    def fake_gl_all(path):
        if fail_class and fail_class[0]:
            raise greenlight._cmd_error(f"glab api {path}: failed", tool="glab", msg_class=fail_class[0], rc=1, err=fail_class[0])
        if "merge_requests?state=opened" in path:
            return [{k: m[k] for k in ("iid", "state", "source_branch", "target_branch", "author",
                                       "updated_at", "sha", "detailed_merge_status", "has_conflicts", "draft")}
                    for m in mrs_by_iid.values()]
        if path.endswith("/discussions"):
            return []
        if "/jobs" in path:
            return [{"name": "unit", "stage": "test", "web_url": "https://gitlab.com/job/1", "id": 1, "status": "failed", "allow_failure": False}]
        return []

    def fake_gl(path):
        iid = int(path.split("/merge_requests/")[1].split("/")[0])
        if path.endswith("/approvals"):
            return {"approved_by": [{"user": {"username": "alice"}}], "approvals_required": 1, "approvals_left": 0}
        if path.endswith("/blocks"):
            return [{"blocking_merge_request": {"iid": b, "state": "opened"}} for b in blocks.get(iid, ())]
        return json.loads(json.dumps(mrs_by_iid[iid]))

    monkeypatch.setattr(greenlight, "orca", fake_orca)
    monkeypatch.setattr(greenlight, "gl_all", fake_gl_all)
    monkeypatch.setattr(greenlight, "gl", fake_gl)
    monkeypatch.setattr(greenlight, "release_milestone", lambda *_a, **_kw: None)
    monkeypatch.setattr(greenlight.lifestage, "blocks", dict)
    monkeypatch.setattr(greenlight, "_repo_default_branch", lambda *_a, **_kw: "main")


def _gl_mr(iid, **kw):
    return {
        "iid": iid, "state": "opened", "title": f"MR {iid}",
        "web_url": f"https://gitlab.com/acme/widgets/-/merge_requests/{iid}",
        "author": {"username": "octo"}, "draft": False, "has_conflicts": False, "assignees": [], "reviewers": [],
        "milestone": None, "head_pipeline": {"id": 9, "status": "success", "web_url": "https://gitlab.com/p/9"},
        "blocking_discussions_resolved": True, "detailed_merge_status": "mergeable",
        "sha": f"sha{iid}", "source_branch": f"feat-{iid}", "target_branch": "main", "_default_branch": "main",
        "updated_at": f"2026-12-28T00:0{iid}:00Z",
    } | kw


def test_gitlab_blocker_interrupts_through_real_saved_scan(tmp_path, monkeypatch):
    mrs = {
        1: _gl_mr(1),
        2: _gl_mr(2, detailed_merge_status="merge_request_blocked"),
    }
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs, blocks_by_iid={2: [1]})
    greenlight.scan(save=True)
    saved = {r["id"]: r for r in json.loads((tmp_path / "last.json").read_text())["rows"]}
    assert saved["w2"]["mr"]["blocked_by"] == [["acme/widgets", 1]]
    assert saved["w2"]["next"]["owner"] == "dependency"
    assert "waiting on !1 to merge first" in saved["w2"]["next"]["action"]
    decisions.asked("Merge !1 now?\nOptions: Merge | Hold", "ping", key="w1", ws=["ws1"], kind="merge")
    assert attention.check(NOW) == ["blocking"]


def test_gitlab_cross_project_blocker_matches_only_its_project(tmp_path, monkeypatch):
    mrs = {
        1: _gl_mr(1, project_id=42),
        2: _gl_mr(2, project_id=42, detailed_merge_status="merge_request_blocked"),
    }
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs)
    orig_gl = greenlight.gl

    def gl_with_cross_project_block(path):
        if path.endswith("/merge_requests/2/blocks"):
            return [{"blocking_merge_request": {
                "iid": 1, "state": "opened", "project_id": 999,
                "references": {"full": "acme/other!1"},
            }}]
        return orig_gl(path)

    monkeypatch.setattr(greenlight, "gl", gl_with_cross_project_block)
    greenlight.scan(save=True)
    saved = {r["id"]: r for r in json.loads((tmp_path / "last.json").read_text())["rows"]}
    assert saved["w2"]["mr"]["blocked_by"] == [["acme/other", 1]]
    assert saved["w2"]["next"]["action"] == "waiting on acme/other!1 to merge first"
    # Same-project !1 (acme/widgets) must NOT match a blocker from acme/other!1
    decisions.asked("Merge !1 now?\nOptions: Merge | Hold", "ping", key="w1", ws=["ws1"], kind="merge")
    assert attention.check(NOW) == []
    # A real tracked workspace for acme/other!1 DOES match (case-insensitively) and interrupts
    other_row = row(1, "me", forge="gitlab", project="Acme/Other", id="w99", name="ws99")
    (tmp_path / "last.json").write_text(json.dumps({"rows": [*saved.values(), other_row]}))
    decisions.asked("Merge other !1?\nOptions: Merge | Hold", "ping", key="w99", ws=["ws99"], kind="merge")
    assert attention.check(NOW + 60) == ["blocking"]

    # Same project_id keeps the workspace's own project path even when GitLab's references.full differs in case or was renamed
    from gl_core import forge as gl_forge
    assert gl_forge._blocker_project({"project_id": 42, "references": {"full": "acme/widgets!1"}}, {"project_id": 42}, "old/Widgets") == "old/Widgets"
    # Pre-upgrade cached MR without _blocked_by_refs does not mislabel bare iids as same-project
    assert "blocked_by" not in greenlight.mr_summary(
        {"forge": "gitlab", "project": "acme/widgets"},
        _gl_mr(2) | {"_blocked_by": [1], "_discussions": [], "_approved_by": []},
    )


def test_gitlab_blocker_in_a_project_it_doesnt_name_isnt_shown_as_this_ones(tmp_path, monkeypatch):
    _setup_gitlab_scan(tmp_path, monkeypatch, {2: _gl_mr(2, project_id=42, detailed_merge_status="merge_request_blocked")})
    orig_gl = greenlight.gl
    monkeypatch.setattr(greenlight, "gl", lambda path: [
        {"blocking_merge_request": {"iid": 1, "state": "opened", "project_id": 999}},
        {"blocking_merge_request": {"iid": 3, "state": "opened", "project_id": 42}},
    ] if path.endswith("/merge_requests/2/blocks") else orig_gl(path))
    greenlight.scan(save=True)
    saved = next(r for r in json.loads((tmp_path / "last.json").read_text())["rows"] if r["id"] == "w2")
    assert saved["next"]["action"] == "waiting on !1 in another project, !3 to merge first"
    assert saved["mr"]["blocked_by"] == [["acme/widgets", 3]]


def test_one_forge_expired_login_interrupts_when_all_listings_fail(tmp_path, monkeypatch):
    import orchestrate

    mrs = {
        1: _gl_mr(1, head_pipeline={"id": 11, "status": "failed", "web_url": "https://gitlab.com/p/11"}),
        2: _gl_mr(2, head_pipeline={"id": 12, "status": "failed", "web_url": "https://gitlab.com/p/12"}),
    }
    fail: list[str | None] = [None]
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs, fail_class=fail)
    greenlight.scan(save=True)
    monkeypatch.setattr(fullsend, "members", lambda: {"w1": {}, "w2": {}})
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: r["id"] in {"w1", "w2"} or None)

    # Network outage on a one-forge host raises without rewriting last.json, and stays silent
    fail[0] = "network"
    with pytest.raises(RuntimeError) as exc_net:
        greenlight.scan(save=True)
    assert getattr(exc_net.value, "_gl_class", None) == "network"
    assert attention.check(NOW) == []

    # When the outage becomes an expired login, @gitlab-down upgrades to auth and interrupts immediately
    fail[0] = "auth"
    with pytest.raises(RuntimeError) as exc_auth:
        greenlight.scan(save=True)
    assert getattr(exc_auth.value, "_gl_class", None) == "auth"
    open_outage = [r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down"]
    assert len(open_outage) == 1 and open_outage[0].get("outage_class") == "auth"
    assert attention.check(NOW + 60) == ["stopped"]
    assert attention.check(NOW + 120) == []  # never twice

    # Same path through real orchestrate.tick_and_auth() when scan fails with auth
    with decisions.book() as recs:
        recs.clear()
    (tmp_path / "pinged.json").unlink(missing_ok=True)
    (tmp_path / "outbox.jsonl").unlink(missing_ok=True)

    def fake_script(name, *args):
        if name == "greenlight.py":
            try:
                greenlight.scan(save=True)
            except RuntimeError as e:
                return 2, str(e)
        return 0, ""

    monkeypatch.setattr(orchestrate, "script", fake_script)
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(peers, "boards", lambda *_a, **_kw: {})
    out = orchestrate.tick_and_auth()
    assert out["error"] == "scan failed: nothing dispatched"
    assert out["phases"]["attention"]["done"] == ["stopped"]


def test_outage_ping_transitions_legacy_answered_and_downgraded(tmp_path, monkeypatch):
    mrs = {1: _gl_mr(1, head_pipeline={"id": 11, "status": "failed", "web_url": "https://gitlab.com/p/11"})}
    fail: list[str | None] = [None]
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs, fail_class=fail)
    greenlight.scan(save=True)
    monkeypatch.setattr(fullsend, "members", lambda: {"w1": {}})
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: r["id"] == "w1" or None)

    # 1. Pre-upgrade open @gitlab-down ping (no outage_class) records network class on a network failure
    # (preventing stale _stale_class="auth" rows from firing), and upgrades to auth when login expires
    greenlight.ping("GitLab unreachable.\nOptions: Fixed it — rescan | Ignore for now",
                    key="@gitlab-down", kind="forge-outage", ask=True, dedupe=False)
    fail[0] = "network"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    open_net = [r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down"]
    assert len(open_net) == 1 and open_net[0].get("outage_class") == "network"
    fail[0] = "auth"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    assert attention.check(NOW) == ["stopped"]

    # 2. Answered/ignored network outage still upgrades when login later expires, while an ignored auth outage does not re-ask
    with decisions.book() as recs:
        recs.clear()
    (tmp_path / "pinged.json").unlink(missing_ok=True)
    fail[0] = "network"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    net_id = next(r["id"] for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down")
    assert decisions.land(lambda recs: (next(r for r in recs if r["id"] == net_id), "Ignore for now"), "inbox")["did"] in ("tick", "chief")
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == net_id))
    fail[0] = "auth"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    assert attention.check(NOW + 60) == ["stopped"]
    auth_id = next(r["id"] for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down")
    assert decisions.land(lambda recs: (next(r for r in recs if r["id"] == auth_id), "Ignore for now"), "inbox")["did"] in ("tick", "chief")
    assert not decisions.is_open(next(r for r in decisions.load() if r["id"] == auth_id))
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    assert not [r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down"]
    assert attention.check(NOW + 120) == []

    # 3. Open auth outage downgraded to network stops treating the forge as expired login
    with decisions.book() as recs:
        recs.clear()
    (tmp_path / "pinged.json").unlink(missing_ok=True)
    fail[0] = "auth"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    auth_rec = next(r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down")
    assert "glab auth login" in auth_rec["question"]
    fail[0] = "network"
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    open_after = [r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down"]
    assert len(open_after) == 1 and open_after[0].get("outage_class") == "network"
    assert attention.check(NOW + 180) == []
    # and says so, without a second banner: the app swaps its card for the new one, which its answer then names
    asks = [e for e in greenlight.outbox_events() if e.get("text")]
    assert open_after[0]["question"] == "GitLab unreachable: check your connection, then ↻."
    assert (asks[-2]["record"], asks[-2]["delivery"]) == (auth_rec["id"], "banner")
    assert (asks[-1]["record"], asks[-1]["delivery"]) == (open_after[0]["id"], "desk")
    assert "auth login" not in asks[-1]["text"]
    with pytest.raises(RuntimeError):
        greenlight.scan(save=True)
    assert len([e for e in greenlight.outbox_events() if e.get("text")]) == len(asks)  # said once


def test_forge_outage_respects_other_forge_progress_and_non_auth_pings(host):
    host.full_send.update({"w1", "w2"})
    host.scan(row(1, "agent", forge="gitlab"), row(2, "agent", forge="github"))
    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="auth")
    assert attention.check(NOW) == []  # GitHub work is still moving

    # When GitHub is only waiting (me/dependency), GitLab's expired login stops all full-send work
    host.scan(row(1, "agent", forge="gitlab"), row(2, "dependency", forge="github"))
    assert attention.check(NOW + 60) == ["stopped"]

    # A network outage on GitHub never fires even when GitLab is waiting
    with decisions.book() as recs:
        recs.clear()
    host.scan(row(1, "me", forge="gitlab"), row(2, "agent", forge="github"))
    host.ask(0, kind="forge-outage", key="@github-down", outage_class="network")
    assert attention.check(NOW + 120) == []

    # A newer auth outage ping overrides an older saved _stale_down/network row (when the later scan raised),
    # and a newer downgraded network outage ping overrides an older saved _stale_down/auth row
    with decisions.book() as recs:
        recs.clear()
    host.scan(row(1, "agent", forge="gitlab", _stale_down=True, _stale_class="network"),
              row(2, "me", forge="github"))
    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="auth")
    assert attention.check(NOW + 180) == ["stopped"]

    with decisions.book() as recs:
        recs.clear()
    host.scan(row(1, "agent", forge="gitlab", _stale_down=True, _stale_class="auth"),
              row(2, "me", forge="github"))
    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="network")
    assert attention.check(NOW + 240) == []


def test_stacked_child_still_moving_does_not_interrupt_through_real_scan_and_plan(tmp_path, monkeypatch):
    import orchestrate

    mrs = {
        1: _gl_mr(1),
        2: _gl_mr(2, target_branch="feat-1", head_pipeline={"id": 20, "status": "running", "web_url": "https://gitlab.com/p/20"}),
    }
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs)
    greenlight.scan(save=True)
    decisions.asked("Merge !1 now?\nOptions: Merge | Hold", "ping", key="w1", ws=["ws1"], kind="merge")
    # Child's CI is running (owner == "ci"): still moving, must not interrupt
    assert attention.check(NOW) == []

    # Child's CI failed (owner == "agent", step == "ci_green"): orchestrate.plan_tick plans dispatch, must not interrupt
    mrs[2] = _gl_mr(2, target_branch="feat-1", head_pipeline={"id": 21, "status": "failed", "web_url": "https://gitlab.com/p/21"},
                    updated_at="2026-12-28T00:05:00Z")
    greenlight.scan(save=True)
    rows = json.loads((tmp_path / "last.json").read_text())["rows"]
    child_row = next(r for r in rows if r["id"] == "w2")
    assert child_row["next"]["owner"] == "agent" and child_row["next"]["step"] == "ci_green"
    acts = orchestrate.plan_tick(rows, {}, judge=False, peers=rows)
    assert any(a["id"] == "w2" and a["do"] == "dispatch" for a in acts), acts
    assert attention.check(NOW + 60) == []

    # Once child passes CI and reaches merge, evaluator marks it owner == "dependency" waiting on !1: now it interrupts
    mrs[2] = _gl_mr(2, target_branch="feat-1", head_pipeline={"id": 22, "status": "success", "web_url": "https://gitlab.com/p/22"},
                    updated_at="2026-12-28T00:06:00Z")
    greenlight.scan(save=True)
    rows = json.loads((tmp_path / "last.json").read_text())["rows"]
    child_row = next(r for r in rows if r["id"] == "w2")
    assert child_row["next"]["owner"] == "dependency"
    assert attention.check(NOW + 120) == ["blocking"]


def test_expired_login_interrupts_beside_older_open_question_when_other_work_was_moving(host):
    # Three GitLab full-send workspaces: w1 (me, open merge question already sent as blocking w2),
    # w2 (dependency stacked on w1), w3 (still moving in CI). When GitLab login expires, @gitlab-down
    # must interrupt with stopped instead of being suppressed by q1.
    host.full_send.update({"w1", "w2", "w3"})
    rows = [
        row(1, "me", forge="gitlab"),
        row(2, "dependency", on=1, forge="gitlab"),
        row(3, "ci", forge="gitlab"),
    ]
    host.scan(*rows)
    host.ask(1, kind="merge")
    assert attention.check(NOW) == ["blocking"]
    assert host.sent() == [("q1", "blocking", 1)]

    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="auth")
    assert attention.check(NOW + 60) == ["stopped"]
    assert host.sent() == [("q1", "blocking", 1), ("q2", "stopped", 0)]
    assert attention.check(NOW + 120) == []  # sent once

    # When the older merge question was NOT yet sent (nothing stuck behind w1), the stopped interrupt
    # must name @gitlab-down rather than blaming the merge question while w3 was only stopped by login.
    with decisions.book() as recs:
        recs.clear()
    (greenlight.STATE / "outbox.jsonl").unlink(missing_ok=True)
    host.scan(row(1, "me", forge="gitlab"), row(2, "dependency", forge="gitlab"), row(3, "ci", forge="gitlab"))
    host.ask(1, kind="merge")
    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="auth")
    assert attention.check(NOW + 180) == ["stopped"]
    assert host.sent() == [("q2", "stopped", 0)]

    # When both q1 (newly blocking w2) and @gitlab-down open in the same tick while w3 was moving in CI,
    # both fire immediately (q1 as blocking, @gitlab-down as stopped).
    with decisions.book() as recs:
        recs.clear()
    (greenlight.STATE / "outbox.jsonl").unlink(missing_ok=True)
    host.scan(*rows)
    host.ask(1, kind="merge")
    host.ask(0, kind="forge-outage", key="@gitlab-down", outage_class="auth")
    assert attention.check(NOW + 240) == ["blocking", "stopped"]
    assert host.sent() == [("q1", "blocking", 1), ("q2", "stopped", 0)]

    # Control: when every workspace already waits without the login exemption (no moving w3),
    # an already-sent question on w1 still satisfies "one says it" and suppresses a second stopped ping.
    with decisions.book() as recs:
        recs.clear()
    (greenlight.STATE / "outbox.jsonl").unlink(missing_ok=True)
    host.scan(row(1, "me", forge="gitlab"), row(2, "dependency", on=1, forge="gitlab"), row(3, "me", forge="gitlab"))
    host.ask(3, kind="merge")
    host.ask(1, kind="merge")
    assert attention.check(NOW + 300) == ["blocking"]
    assert host.sent() == [("q2", "blocking", 1)]
    assert attention.check(NOW + 360) == []


def test_expired_login_beside_blocking_question_through_real_scan_and_tick(tmp_path, monkeypatch):
    import orchestrate

    mrs = {
        1: _gl_mr(1),
        2: _gl_mr(2, target_branch="feat-1", head_pipeline={"id": 22, "status": "success", "web_url": "https://gitlab.com/p/22"}),
        3: _gl_mr(3, head_pipeline={"id": 30, "status": "running", "web_url": "https://gitlab.com/p/30"}),
    }
    fail: list[str | None] = [None]
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs, fail_class=fail)
    greenlight.scan(save=True)
    monkeypatch.setattr(fullsend, "members", lambda: {"w1": {"since": 1}, "w2": {"since": 1}, "w3": {"since": 1}})
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: {"since": 1} if r["id"] in {"w1", "w2", "w3"} else None)

    q1 = decisions.asked("Merge !1 now?\nOptions: Merge | Hold", "ping", key="w1", ws=["ws1"], kind="merge")
    assert attention.check(NOW) == ["blocking"]
    assert next(r for r in decisions.load() if r["id"] == q1)["attention"]["why"] == "blocking"

    # Expire GitLab login and run two ticks: @gitlab-down opens with outage_class="auth" and interrupts once
    fail[0] = "auth"

    def fake_script(name, *args):
        if name == "greenlight.py":
            try:
                greenlight.scan(save=True)
                return 0, ""
            except RuntimeError as e:
                return 2, str(e)
        return 0, ""

    monkeypatch.setattr(orchestrate, "script", fake_script)
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(peers, "boards", lambda *_a, **_kw: {})
    out1 = orchestrate.tick_and_auth()
    assert out1["error"] == "scan failed: nothing dispatched"
    assert out1["phases"]["attention"]["done"] == ["stopped"]
    outage = next(r for r in decisions.load() if decisions.is_open(r) and r.get("key") == "@gitlab-down")
    assert outage.get("outage_class") == "auth"
    assert outage["attention"]["why"] == "stopped"

    out2 = orchestrate.tick_and_auth()
    assert out2["phases"]["attention"]["done"] == []


@pytest.mark.parametrize("action", ["escalate", "kill"])
def test_a_stalled_agent_that_stops_everything_interrupts_through_real_scan_watchdog_and_tick(tmp_path, monkeypatch, action):
    """The watchdog's `me` lives in its tick's rows only: last.json still says `working` (or `agent`, once killed)."""
    import ade_basement
    import guardrails
    import orchestrate

    mrs = {1: _gl_mr(1, head_pipeline={"id": 10, "status": "failed", "web_url": "https://gitlab.com/p/10"}),
           2: _gl_mr(2, head_pipeline={"id": 20, "status": "running", "web_url": "https://gitlab.com/p/20"})}
    _setup_gitlab_scan(tmp_path, monkeypatch, mrs)
    working = {"state": "working", "agentType": "claude", "paneKey": "basement:%7", "terminal": "%7", "updatedAt": NOW * 1000}
    agents, orca = [working], greenlight.orca

    def with_agent(*a, **kw):
        if a[:2] == ("terminal", "list"):
            return {"terminals": [{"handle": "%7", "tabId": "basement", "leafId": "%7", "session": "mc-0123abcd"}] if agents else []}
        if a[:2] == ("terminal", "read"):
            return {"terminal": {"tail": ["Thinking"]}}
        out = orca(*a, **kw)
        for w in out.get("worktrees") or ():
            if w.get("worktreeId") == "w1":
                w["agents"] = list(agents)
        return out

    clock, watchdog = [NOW], guardrails.watchdog
    monkeypatch.setattr(greenlight, "orca", with_agent)
    monkeypatch.setattr(guardrails, "watchdog", lambda *a, **kw: watchdog(*a, now=clock[0], **kw))
    monkeypatch.setattr(guardrails, "_asleep", lambda: 0)
    monkeypatch.setattr(guardrails.ade_common, "git", lambda _p, *a: "a" * 40 if a[0] == "rev-parse" else "")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a, **_kw: agents.clear() or "" if a[0] == "kill-session" else "")
    members = {"w1": {"since": 1}, "w2": {"since": 1}}
    monkeypatch.setattr(fullsend, "members", lambda **_kw: members)
    monkeypatch.setattr(fullsend, "entry", lambda r, snapshot=None: members.get(r["id"]))
    monkeypatch.setattr(fullsend, "member", lambda _path, _card, wid, *_a, **_kw: members.get(wid))
    monkeypatch.setitem(orchestrate.OPTS, "watchdog_minutes", 30)
    monkeypatch.setitem(orchestrate.OPTS, "watchdog_action", action)
    monkeypatch.setattr(orchestrate, "script", lambda name, *_a: (0, "" if name != "greenlight.py" else str(bool(greenlight.scan(save=True)))))
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "plan_tick", lambda *_a, **_kw: [])  # what it would dispatch isn't under test
    monkeypatch.setattr(peers, "boards", lambda *_a, **_kw: {})

    def tick():
        out = orchestrate.tick_and_auth()
        assert out["phases"]["watchdog"]["ok"] and out["phases"]["attention"]["ok"], out["phases"]
        return out["phases"]["watchdog"]["done"], out["phases"]["attention"]["done"]

    assert tick() == ([], [])
    clock[0] += 31 * 60
    assert tick() == ([f"{'killed' if action == 'kill' else 'escalated'} stalled agent on ws1"], [])  # ws2's CI still runs
    mrs.pop(2)
    members.pop("w2")
    assert tick() == ([], ["stopped"])
    saved = next(r for r in json.loads((tmp_path / "last.json").read_text())["rows"] if r["id"] == "w1")
    assert saved["next"]["owner"] == ("agent" if action == "kill" else "working")
    assert tick() == ([], [])  # said once

    # Its board tells another host too, whose own last question then stops everything: a `working` row there would hold it back.
    listed = [r for r in peers._rows(dash.board_json()) if r["full_send"]]
    assert [(r["name"], r["owner"], r.get("stalled")) for r in listed] == [("ws1", saved["next"]["owner"], "yes")]
    with decisions.book() as recs:
        next(r for r in recs if r["kind"] == "agent-stalled").pop("attention")
    for theirs, sent in ([listed[0] | {"stalled": ""}], []), (listed, ["stopped"]):
        monkeypatch.setattr(peers, "read_cache", lambda theirs=theirs: {"peers": {"box": {"rows": theirs}}})
        assert attention.check(clock[0]) == sent

    # Turned off, nothing would see the agent recover: its question closes, and here and on the board the row is as scanned.
    monkeypatch.setitem(orchestrate.OPTS, "watchdog_minutes", 0)
    assert tick()[0] == ["closed 1 stalled-agent question: the watchdog is off"]
    assert attention.stalled(decisions.load()) == set() and "@watchdog:ws1" not in greenlight.pinged()
    assert [r.get("stalled") or "" for r in peers._rows(dash.board_json()) if r["full_send"]] == [""]
    assert tick()[0] == []
    monkeypatch.setitem(orchestrate.OPTS, "watchdog_minutes", 30)  # back on: the stall is timed from now, and asked about again
    agents[:] = [working]
    assert tick()[0] == []
    clock[0] += 31 * 60
    assert len(tick()[0]) == 1 and attention.stalled(decisions.load()) == {"w1"}


@pytest.mark.parametrize("next_val", [None, "omit"])
def test_stalled_row_with_missing_or_null_next_does_not_crash(host, next_val):
    r = row(1, "working")
    if next_val == "omit":
        r.pop("next")
    else:
        r["next"] = None
    host.full_send.add("w1")
    host.scan(r)
    host.ask(1, kind="agent-stalled", key="@watchdog:w1")
    assert attention.check(NOW) == ["stopped"]
