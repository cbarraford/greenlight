"""Tests for event-driven micro-ticks: microtick.py's queue, orchestrate.py --workspace, pane_log/osc triggers, webhooks.py."""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from conftest import ROOT

import fullsend
import microtick
import orchestrate
import osc
import pane_log
import webhooks


def _config(home: Path, **mt) -> None:
    (home / "config.json").write_text(json.dumps({"microticks": mt}))


def _ws(tmp_path: Path, name: str = "ws") -> str:
    d = tmp_path / name
    (d / "sub").mkdir(parents=True, exist_ok=True)
    (d / ".git").write_text("gitdir: elsewhere\n")  # a worktree's .git is a file
    return str(d.resolve())


# ---- queue: debounce, coalescing, cooldown


def test_schedule_debounces_and_caps_a_burst():
    cfg = microtick.DEFAULTS | {"debounce": 8, "max_wait": 20, "cooldown": 30}
    rec = microtick.schedule({}, 100.0, cfg)
    assert rec["pending"] and rec["due"] == 108 and rec["n"] == 1 and not rec["coalesced"]
    rec = microtick.schedule(rec, 105.0, cfg)
    assert rec["due"] == 113 and rec["n"] == 2 and rec["coalesced"]  # trailing debounce
    rec = microtick.schedule(rec, 118.0, cfg)
    assert rec["due"] == 120  # never more than max_wait past the first trigger


def test_schedule_respects_cooldown_after_a_run():
    cfg = microtick.DEFAULTS | {"debounce": 5, "cooldown": 30}
    rec = microtick.schedule({"pending": False, "last_run": 100.0}, 101.0, cfg)
    assert rec["due"] == 130


def test_enqueue_coalesces_per_workspace(gl_home, tmp_path):
    _config(gl_home, debounce=5, cooldown=30)
    ws = _ws(tmp_path)
    a = microtick.enqueue(ws + "/sub", "pane_done", now=1000.0)
    b = microtick.enqueue(ws, "ci", now=1002.0)
    assert a["path"] == ws and b["path"] == ws  # a subdirectory pane folds into its worktree
    queue = microtick.entries()
    assert len(queue) == 1 and queue[0]["n"] == 2 and queue[0]["due"] == 1007
    assert queue[0]["reasons"] == {"pane_done": 1, "ci": 1}
    other = microtick.enqueue(_ws(tmp_path, "other"), "mr", now=1002.0)
    assert other["n"] == 1 and len(microtick.entries()) == 2
    st = os.stat(gl_home / "microticks" / f"{microtick.key(ws)}.json")
    assert st.st_mode & 0o077 == 0


def test_enqueue_rejects_unknown_reason_and_empty_path(gl_home, tmp_path):
    assert microtick.enqueue("", "ci") is None
    rec = microtick.enqueue(_ws(tmp_path), "rm -rf /", now=1.0)
    assert rec["reasons"] == {"manual": 1}


def test_step_chain_is_capped_until_a_real_trigger(gl_home, tmp_path):
    """A mechanical step queues the next (reason "step"), CHAIN_MAX in a row; any other trigger starts the count again."""
    ws = _ws(tmp_path)
    for i in range(microtick.CHAIN_MAX):
        assert microtick.enqueue(ws, "step", now=1000.0 + i)["chain"] == i + 1
    assert microtick.enqueue(ws, "step", now=1100.0) is None  # capped: a step that doesn't move the row can't loop
    assert microtick.enqueue(ws, "pane_done", now=1101.0)["chain"] == 0
    assert microtick.enqueue(ws, "step", now=1102.0)["chain"] == 1


def test_a_mechanical_step_that_went_through_chains_a_micro_tick(gl_home, tmp_path):
    ws = _ws(tmp_path)
    row = {"id": ws, "path": ws, "name": "w", "card": "w", "next": {"step": "ready", "owner": "greenlight"}}
    for result, queued in ((["ran w: mark ready for review"], True), (["FAILED w: mark ready for review (x)"], False)):
        for f in (gl_home / "microticks").glob("*.json"):
            f.unlink()
        with mock.patch.object(orchestrate, "act_one", return_value=result):
            orchestrate.act([row], {}, [{"do": "cmd", "id": ws, "ws": "w", "cmd": ["gh", "pr", "ready", "1"], "action": "mark ready"}])
        assert bool(microtick.entries()) is queued, result


def test_enqueue_nonblocking_gives_up_on_a_held_lock(gl_home, tmp_path):
    ws = _ws(tmp_path)
    k = microtick.key(ws)
    with microtick._locked(k) as got:
        assert got
        assert microtick.enqueue(ws, "pane_done", blocking=False) is None
    assert microtick.enqueue(ws, "pane_done", blocking=False) is not None


def test_run_due_runs_due_entries_once_then_cools_down(gl_home, tmp_path):
    _config(gl_home, debounce=5, cooldown=30)
    ws = _ws(tmp_path)
    ran = []
    runner = lambda path, timeout: ran.append(path) or 0  # noqa: E731
    microtick.enqueue(ws, "pane_done", now=1000.0)
    assert microtick.run_due(now=1003.0, runner=runner) == []  # still debouncing
    out = microtick.run_due(now=1006.0, runner=runner)
    assert ran == [ws] and out[0]["rc"] == 0 and out[0]["reason"] == "pane_done"
    assert microtick.run_due(now=1007.0, runner=runner) == [] and ran == [ws]  # claimed: not run twice
    rec = microtick.enqueue(ws, "ci", now=1010.0)
    assert rec["due"] == 1036  # cooldown from the run's start
    assert microtick.run_due(now=1020.0, runner=runner) == []
    microtick.run_due(now=1036.0, runner=runner)
    assert ran == [ws, ws]


def test_run_due_waits_for_a_held_orchestrator_lock(gl_home, tmp_path):
    _config(gl_home, debounce=1, retry=10)
    ws = _ws(tmp_path)
    microtick.enqueue(ws, "ci", now=1000.0)
    ran = []
    with open(gl_home / "orchestrate.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = microtick.run_due(now=1002.0, runner=lambda p, t: ran.append(p) or 0)
        assert out[0]["rc"] == microtick.LOCK_BUSY and ran == []
    rec = microtick.entries()[0]
    assert rec["pending"] and rec["due"] == 1012 and "last_run" not in rec  # retried, never counted as a run
    microtick.run_due(now=1012.0, runner=lambda p, t: ran.append(p) or 0)
    assert ran == [ws]


def test_run_due_requeues_when_the_tick_reports_the_lock_busy(gl_home, tmp_path):
    _config(gl_home, debounce=1, retry=4)
    ws = _ws(tmp_path)
    microtick.enqueue(ws, "review", now=1000.0)
    with mock.patch.object(microtick.time, "time", return_value=1005.0):
        out = microtick.run_due(now=1002.0, runner=lambda p, t: microtick.LOCK_BUSY)
    assert out[0]["rc"] == microtick.LOCK_BUSY
    rec = microtick.entries()[0]
    assert rec["pending"] and rec["due"] == 1006 and rec["reasons"] == {"review": 1}


@pytest.mark.parametrize("failure", [1, 124, OSError("runner unavailable")])
def test_failed_tick_retries_a_fresh_scan_without_blocking_others(gl_home, tmp_path, failure):
    _config(gl_home, debounce=0, cooldown=0, retry=5)
    a, b = _ws(tmp_path, "a"), _ws(tmp_path, "b")
    microtick.enqueue(a, "ci", now=100)
    microtick.enqueue(b, "agent_done", now=101)

    def run(path, timeout):
        if path == b:
            return 0
        microtick.enqueue(a, "answer", now=102)
        if isinstance(failure, Exception):
            raise failure
        return failure

    results = microtick.run_due(now=102, runner=run)
    assert [x["rc"] for x in results] == [124 if failure == 124 else 1, 0]
    rec = microtick._read(microtick.key(a))
    assert rec["reasons"] == {"ci": 1, "answer": 1} and rec["last_run"] == 102
    assert rec["due"] == 107 and "claim" not in rec
    assert microtick.run_due(now=106, runner=run) == []
    for due in (107, 117):
        assert microtick.run_due(now=due, runner=lambda *_: 1)[0]["n"] == 2
    assert microtick.next_due() == 137
    assert microtick.run_due(now=137, runner=lambda *_: 1)[0]["rc"] == 1
    assert microtick.next_due() is None
    microtick.enqueue(a, "review", now=138)
    assert microtick.run_due(now=138, runner=lambda *_: 0)[0]["n"] == 1
    assert microtick.next_due() is None


def test_abandoned_claim_survives_restart_and_success_keeps_late_trigger(gl_home, tmp_path):
    _config(gl_home, debounce=0, cooldown=0, retry=5)
    ws = _ws(tmp_path)
    microtick.enqueue(ws, "ci", now=100)
    assert microtick._claim(microtick.key(ws), 100)  # simulate a dead drainer
    microtick.enqueue(ws, "review", now=101)

    def succeed(path, timeout):
        microtick.enqueue(path, "answer", now=106)
        return 0

    assert microtick.run_due(now=102, runner=succeed) == []
    assert microtick.run_due(now=105, runner=succeed)[0]["n"] == 2
    rec = microtick.entries()[0]
    assert rec["reasons"] == {"answer": 1} and "claim" not in rec and "failures" not in rec
    assert microtick.run_due(now=106, runner=lambda *_: 0)[0]["reason"] == "answer"
    assert microtick.next_due() is None


def test_only_one_drainer_at_a_time(gl_home, tmp_path):
    microtick.enqueue(_ws(tmp_path), "ci", now=1.0)
    with microtick._locked("drain") as got:
        assert got
        assert microtick.run_due(now=1e9, runner=lambda p, t: 0) == []


def test_real_runner_against_a_held_lock_exits_75(gl_home, tmp_path):
    """orchestrate.py tick --workspace never runs beside another tick: it exits 75 for the queue to retry."""
    with open(gl_home / "orchestrate.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = microtick.run_tick(_ws(tmp_path), timeout=60)
    assert rc == microtick.LOCK_BUSY == orchestrate.LOCK_BUSY


def test_auto_tick_drains_due_micro_ticks(gl_home, tmp_path, monkeypatch):
    import auto
    microtick.enqueue(_ws(tmp_path), "ci", now=1.0)
    with mock.patch.object(auto.subprocess, "Popen") as popen:
        assert not auto.drain_microticks(now=1e9), "a test never starts a real tick"
        popen.assert_not_called()
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.delenv("GREENLIGHT_NO_MICROTICK", raising=False)
    with mock.patch.object(auto.subprocess, "Popen") as popen:
        assert auto.drain_microticks(now=1e9)
        assert popen.call_args[0][0][-1] == "drain"
    with mock.patch.object(auto.subprocess, "Popen") as popen:
        assert not auto.drain_microticks(now=0)
        popen.assert_not_called()


def test_auto_tick_polls_every_minute_unless_turned_off(gl_home):
    """The poll runs only where a scheduled orchestrator tick would: config "poll" on and an enabled orchestrator."""
    import auto

    def tick():
        with mock.patch.object(auto.subprocess, "Popen") as popen, mock.patch.object(auto, "drain_microticks") as drain, \
                mock.patch.object(auto, "deploy_copy"), mock.patch.object(auto, "spawn"):
            auto.tick(now=0)
        return [c[0][0][-1] for c in popen.call_args_list], drain.call_count
    _scan(gl_home, orchestrator=True)
    assert tick() == (["poll"], 0)  # the poll drains; no second drainer
    for off in (False, None):  # turned off in the app (auto.py edit --disabled), or an agentic greenlight only
        (gl_home / "automations.json").unlink()
        _scan(gl_home, orchestrator=off)
        if off is None:
            (gl_home / "automations.json").write_text(json.dumps({"greenlight": {"schedule": "* * * * *", "prompt": "x",
                                                                                 "enabled": True}}))
        assert tick() == ([], 1)
        assert not microtick.poll_enabled()
    _scan(gl_home, orchestrator=True)
    _config(gl_home, poll=False)
    assert tick() == ([], 1)


def test_diag_events_carry_no_paths(gl_home, tmp_path):
    ws = _ws(tmp_path)
    microtick.enqueue(ws, "ci", now=1.0)
    microtick.run_due(now=1e9, runner=lambda p, t: 0)
    trail = (gl_home / "diag" / "events.jsonl").read_text()
    assert ws not in trail and str(tmp_path) not in trail
    events = [json.loads(line) for line in trail.splitlines() if '"microtick"' in line]
    assert {e["op"] for e in events} >= {"enqueue", "run"} and not any(e.get("dropped") for e in events)


# ---- orchestrate.py tick --workspace


def _row(name, path, **kw):
    return {"id": f"id-{name}", "name": name, "path": path, "branch": name, "project": "octo/app", "forge": "github",
            "goal": "", "comment": "", "agent": {"state": "none"},
            "next": {"step": "ready", "owner": "greenlight", "action": "mark ready", "cmd": ["gh", "pr", "ready", "1"]}} | kw


def test_rejoin_does_not_inherit_a_revoked_scans_backoff(gl_home, tmp_path):
    ws = _ws(tmp_path)
    old, _ = fullsend.set_member(ws, "ws", "ws", True)
    microtick.enqueue(ws, "full_send", now=10, immediate=True, generation=old["generation"])
    key = microtick.key(ws)
    assert microtick._claim(key, 10)
    assert fullsend.remove_if_same(ws, old)
    new, _ = fullsend.set_member(ws, "ws", "ws", True)
    microtick.enqueue(ws, "full_send", now=11, immediate=True, generation=new["generation"])
    microtick._finish(key, 1, 12, microtick.config())
    assert microtick.enqueue(ws, "recheck", now=13, generation=old["generation"]) is None
    rec = microtick._read(key)
    assert rec["generation"] == new["generation"] and rec["due"] == 11 and not rec.get("failures")
    assert rec["reasons"] == {"full_send": 1}
    assert microtick._claim(key, 14)
    microtick._finish(key, 1, 15, microtick.config())
    assert fullsend.remove_if_same(ws, new)
    third, _ = fullsend.set_member(ws, "ws", "ws", True)
    rec = microtick.enqueue(ws, "full_send", now=16, immediate=True, generation=third["generation"])
    assert rec["due"] == 16 and not rec.get("failures")


def test_queued_handoff_matches_the_worktree_and_generation_again_after_scanning(gl_home, tmp_path, monkeypatch):
    workspace = _ws(tmp_path)
    link = tmp_path / "alias"
    link.symlink_to(workspace, target_is_directory=True)
    row = _row("ws", str(link))
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "script", lambda *a: (0, ""))
    entry, _ = fullsend.set_member(row["path"], "ws", "ws", True, wid=row["id"], branch="ws")
    generation = entry["generation"]
    fullsend.wake(row, joined=True)
    with mock.patch.object(microtick.subprocess, "Popen") as proc:
        proc.return_value.wait.return_value = 0
        assert microtick.run_due()[0]["rc"] == 0
        assert proc.call_args.args[0][-4:] == ["--workspace", workspace, "--full-send-generation", generation]
    rows, _ = orchestrate._scan_tick({"phases": {}}, workspace, generation)
    assert len(rows) == 1 and rows[0]["_fs_generation"] == generation
    assert fullsend.remove_if_same(row["path"], entry)
    fullsend.set_member(row["path"], "ws", "ws", True, wid=row["id"], branch="ws")
    assert "skipped" in orchestrate.tick(workspace, generation)


def test_tick_workspace_targets_one_workspace(gl_home, tmp_path):
    a, b = _ws(tmp_path, "a"), _ws(tmp_path, "b")
    (gl_home / "last.json").write_text(json.dumps({"rows": [_row("a", a), _row("b", b)]}))
    seq, carded, planned, acted = [], [], [], []
    with mock.patch.object(orchestrate, "script", side_effect=lambda n, *args, timeout=0: (seq.append((n, args)), (0, ""))[1]), \
            mock.patch.object(orchestrate, "phase_cards", side_effect=lambda rows: (carded.extend(r["name"] for r in rows), ({}, []))[1]), \
            mock.patch.object(orchestrate, "phase_me", return_value=[]), \
            mock.patch.object(orchestrate, "plan", side_effect=lambda rows, cards, judge=True: planned.extend(r["name"] for r in rows) or []), \
            mock.patch.object(orchestrate, "act", side_effect=lambda rows, cards, acts: acted.extend(r["name"] for r in rows) or []):
        out = orchestrate.tick(workspace=b + "/")
    assert [n for n, _ in seq] == ["greenlight.py"]  # no adopt, no cleanup in a micro-tick
    assert seq[0][1] == ("report", "--workspace", b + "/")  # greenlight.py rescans just this one
    assert carded == ["b"] and planned == ["b"]
    assert acted == ["a", "b"]  # every row stays a peer for merge guards
    assert out["workspace"] and "error" not in out and "cleanup" not in out["phases"]


def test_workspace_tick_only_clears_the_observed_idle_timer(gl_home, tmp_path, monkeypatch):
    waiting = {"step": "ci_green", "owner": "ci", "action": "wait for CI"}
    a, b = [_row(name, _ws(tmp_path, name), next=waiting) for name in ("a", "b")]
    (gl_home / "last.json").write_text(json.dumps({"rows": [a, b]}))
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "script", lambda *args: (0, ""))
    monkeypatch.setattr(orchestrate.greenlight, "orca", lambda *args: {"worktrees": []})
    monkeypatch.setitem(orchestrate.OPTS, "watchdog_minutes", 10)
    timers = {row["id"]: {"since": 10, "changed": 20} for row in (a, b)}
    guardrails = orchestrate.guardrails
    guardrails._save_watch(timers)
    with mock.patch.object(guardrails, "watchdog", wraps=guardrails.watchdog) as watch:
        out = orchestrate.tick(workspace=b["path"])
    assert watch.call_args.kwargs["full"] is False
    assert out["phases"]["watchdog"] == {"ok": True, "done": []}
    assert guardrails._load_watch() == {a["id"]: timers[a["id"]]}


def test_tick_workspace_that_finished_runs_cleanup(gl_home, tmp_path):
    a = _ws(tmp_path, "a")
    done = {"step": "done", "owner": "done", "action": "MR merged: cleanup.py removes it"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [_row("a", a, next=done)]}))
    seq = []
    with mock.patch.object(orchestrate, "script", side_effect=lambda n, *args, timeout=0: (seq.append(n), (0, ""))[1]), \
            mock.patch.object(orchestrate, "phase_cards", return_value=({}, [])), \
            mock.patch.object(orchestrate, "phase_me", return_value=[]), \
            mock.patch.object(orchestrate, "plan", return_value=[]), \
            mock.patch.object(orchestrate, "act", return_value=[]):
        out = orchestrate.tick(workspace=a)
    assert seq == ["greenlight.py", "cleanup.py"] and out["phases"]["cleanup"]["ok"]  # the merge doesn't wait for the next tick
    (gl_home / "cleanup.lock").touch()  # an apply started just now: the next micro-tick leaves it be
    seq.clear()
    with mock.patch.object(orchestrate, "script", side_effect=lambda n, *args, timeout=0: (seq.append(n), (0, ""))[1]), \
            mock.patch.object(orchestrate, "phase_cards", return_value=({}, [])), \
            mock.patch.object(orchestrate, "phase_me", return_value=[]), \
            mock.patch.object(orchestrate, "plan", return_value=[]), \
            mock.patch.object(orchestrate, "act", return_value=[]):
        orchestrate.tick(workspace=a)
    assert seq == ["greenlight.py"]


def test_tick_workspace_passes_flag_when_greenlight_supports_it(gl_home, tmp_path):
    with mock.patch.object(orchestrate.greenlight, "SCAN_WORKSPACE", True, create=True):
        assert orchestrate.scan_args("/w") == ("report", "--workspace", "/w")
    assert orchestrate.scan_args(None) == ("report",)


def test_tick_workspace_unknown_path_is_a_clean_skip(gl_home, tmp_path):
    (gl_home / "last.json").write_text(json.dumps({"rows": [_row("a", _ws(tmp_path, "a"))]}))
    with mock.patch.object(orchestrate, "script", return_value=(0, "")), \
            mock.patch.object(orchestrate, "plan") as plan:
        out = orchestrate.tick(workspace=str(tmp_path / "gone"))
    assert out["skipped"] and "error" not in out
    plan.assert_not_called()


def test_full_tick_still_runs_every_phase(gl_home, tmp_path):
    (gl_home / "last.json").write_text(json.dumps({"rows": [_row("a", _ws(tmp_path, "a"))]}))
    seq = []
    with mock.patch.object(orchestrate, "script", side_effect=lambda n, *a, timeout=0: (seq.append(n), (0, ""))[1]), \
            mock.patch.object(orchestrate, "phase_cards", return_value=({}, [])), \
            mock.patch.object(orchestrate, "phase_me", return_value=[]), \
            mock.patch.object(orchestrate, "plan", return_value=[]):
        orchestrate.tick()
    assert seq == ["adopt.py", "greenlight.py", "cleanup.py"]


def test_flag_value():
    assert orchestrate.flag_value(["tick", "--workspace", "/p"], "--workspace") == "/p"
    assert orchestrate.flag_value(["tick", "--workspace=/p"], "--workspace") == "/p"
    assert orchestrate.flag_value(["tick", "--workspace", "--json"], "--workspace") == ""
    assert orchestrate.flag_value(["tick"], "--workspace") is None


def test_full_tick_skip_stays_exit_0(gl_home):
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home)}
    _config(gl_home, lock_wait=1)
    with open(gl_home / "orchestrate.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "orchestrate.py"), "tick"], env=env,
                           capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "skipped" in p.stdout
    assert not (gl_home / microtick.WANT).exists()


def test_a_scheduled_tick_waits_for_a_micro_tick_and_goes_first(gl_home, tmp_path):
    """A scheduled tick that finds a micro-tick holding orchestrate.lock waits for it (no 30-minute skip of adopt, cleanup
    and the full scan), and while it waits the queue starts no other micro-tick."""
    _config(gl_home, lock_wait=20)
    lock = gl_home / "orchestrate.lock"
    holder = open(lock, "w")  # noqa: SIM115 - released from the thread below
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    microtick.enqueue(_ws(tmp_path), "ci", now=1.0, immediate=True)
    ran: list[str] = []
    got: list[bool] = []

    def scheduled():
        with open(lock, "w") as lk:
            got.append(orchestrate.take_tick_lock(lk, None))
            fcntl.flock(lk, fcntl.LOCK_UN)
    t = threading.Thread(target=scheduled)
    t.start()
    deadline = time.time() + 5
    while not microtick.scheduled_waiting() and time.time() < deadline:
        time.sleep(0.05)
    assert microtick.scheduled_waiting() and microtick.orchestrator_busy()
    assert [r["rc"] for r in microtick.run_due(runner=lambda p, t: ran.append(p) or 0)] == [microtick.LOCK_BUSY]
    assert ran == []  # requeued, not started
    with open(lock, "w") as lk:
        assert not orchestrate.take_tick_lock(lk, "/some/ws")  # a micro-tick steps aside, even with the lock free
    fcntl.flock(holder, fcntl.LOCK_UN)
    holder.close()
    t.join(10)
    assert got == [True] and not microtick.scheduled_waiting()


def test_a_scheduled_tick_skips_when_a_deploy_replaced_its_code_while_it_waited(gl_home, monkeypatch):
    """update.py deploy copies a new version over the skill under orchestrate.lock: a tick that waited through it must not
    run the old code it imported against the new scripts on disk."""
    _config(gl_home, lock_wait=20)
    lock = gl_home / "orchestrate.lock"
    monkeypatch.setattr(orchestrate, "STARTED_AS", "old")
    monkeypatch.setattr(orchestrate, "_skill_version", lambda: "new")
    holder = open(lock, "w")  # noqa: SIM115 - released below, while the tick waits
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    got: list[bool] = []
    t = threading.Thread(target=lambda: got.append(orchestrate.take_tick_lock(open(lock, "w"), None)))  # noqa: SIM115
    t.start()
    deadline = time.time() + 5
    while not microtick.scheduled_waiting() and time.time() < deadline:
        time.sleep(0.05)
    fcntl.flock(holder, fcntl.LOCK_UN)
    holder.close()
    t.join(10)
    assert got == [False] and not microtick.orchestrator_busy()  # skipped, and the lock is free again


def test_the_lock_wait_leaves_the_tick_two_thirds_of_its_timeout(gl_home, monkeypatch):
    import auto
    assert microtick.lock_wait() == 600
    monkeypatch.setenv("GREENLIGHT_TICK_TIMEOUT", "600")
    assert microtick.lock_wait() == 200
    monkeypatch.setenv("GREENLIGHT_TICK_TIMEOUT", "junk")
    assert microtick.lock_wait() == 600
    proc = mock.Mock(returncode=0, communicate=mock.Mock(return_value=("", None)))
    with mock.patch.object(auto.subprocess, "Popen", return_value=proc) as popen:
        auto.orchestrator({"timeout": 10}, mock.Mock())
    assert popen.call_args.kwargs["env"]["GREENLIGHT_TICK_TIMEOUT"] == "600"


def test_a_waiting_marker_its_owner_stopped_touching_expires(gl_home):
    (gl_home / microtick.WANT).touch()
    assert microtick.scheduled_waiting()
    assert not microtick.scheduled_waiting(now=time.time() + 11)


# ---- Phase 1: pane_log / osc transitions


def test_finish_transition_edges():
    assert osc.finish_transition("working", "done") == "done"
    assert osc.finish_transition("working", "waiting") == "waiting"
    assert osc.finish_transition("done", "done") is None  # a redraw never re-fires
    assert osc.finish_transition(None, "done") is None
    assert osc.finish_transition("waiting", "working") is None


def test_record_osc_triggers_on_working_to_done_when_enabled(gl_home, tmp_path):
    ws = _ws(tmp_path)
    seen = {"agent": None, "cwd": ws}
    working, done = osc.format_status("working", app="claude"), osc.format_status("done", app="claude")
    pane_log._record_osc("sess-a", working + done, "", gl_home, seen)
    assert microtick.entries() == []  # off by default
    _config(gl_home, local=True)
    seen["agent"] = None
    pane_log._record_osc("sess-a", working, "", gl_home, seen)
    assert microtick.entries() == [] and seen["agent"] == "working"
    pane_log._record_osc("sess-a", done, "", gl_home, seen)
    pane_log._record_osc("sess-a", done, "", gl_home, seen)  # redraw: no second trigger
    q = microtick.entries()
    assert len(q) == 1 and q[0]["reasons"] == {"pane_done": 1} and q[0]["path"] == ws
    pane_log._record_osc("sess-a", working + osc.format_status("blocked", kind="permission"), "", gl_home, seen)
    assert microtick.entries()[0]["reasons"] == {"pane_done": 1, "pane_waiting": 1}


def test_trigger_never_raises(gl_home, tmp_path):
    _config(gl_home, local=True)
    with mock.patch.object(microtick, "enqueue", side_effect=OSError("disk full")):
        assert pane_log.trigger_microtick(_ws(tmp_path), "pane_done") is False
    assert pane_log.trigger_microtick("", "pane_done") is False


def test_record_stream_triggers_done_and_exit(gl_home, tmp_path):
    _config(gl_home, local=True)
    ws = _ws(tmp_path)
    r, w = os.pipe()
    os.write(w, (osc.format_status("working") + "hello\n" + osc.format_status("done")).encode())
    os.close(w)
    try:
        pane_log.record(session="sess-b", cwd=ws, agent="claude", log_dir=gl_home / "pane-logs", in_fd=r)
    finally:
        os.close(r)
    q = microtick.entries()
    assert len(q) == 1 and q[0]["reasons"] == {"pane_done": 1, "pane_exit": 1}


# ---- Phase 2: webhooks


TEST_HMAC_KEY = "fixture-hmac-key"


def _gh(event, payload, key=TEST_HMAC_KEY, sig=None):
    body = json.dumps(payload).encode()
    want = "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event}
    if sig is not False:
        headers["X-Hub-Signature-256"] = want if sig is None else sig
    return headers, body


@pytest.fixture()
def secrets_env(monkeypatch):
    monkeypatch.setenv("GREENLIGHT_WEBHOOK_GITHUB_SECRET", TEST_HMAC_KEY)
    monkeypatch.setenv("GREENLIGHT_WEBHOOK_GITLAB_SECRET", TEST_HMAC_KEY)


def _rows(tmp_path):
    return [_row("feat", _ws(tmp_path, "feat"), branch="feat", mr={"iid": 7}),
            _row("lab", _ws(tmp_path, "lab"), branch="lab", forge="gitlab", project="grp/sub/app", mr={"iid": 3})]


def test_github_hmac_verification(gl_home, secrets_env, tmp_path):
    rows = _rows(tmp_path)
    payload = {"action": "completed", "repository": {"full_name": "Octo/App"},
               "check_suite": {"head_branch": "feat", "pull_requests": []}}
    assert webhooks.handle(*_gh("check_suite", payload), rows=rows) == (202, "queued")
    assert microtick.entries()[0]["reasons"] == {"ci": 1}
    assert webhooks.handle(*_gh("check_suite", payload, sig=False), rows=rows)[0] == 401
    assert webhooks.handle(*_gh("check_suite", payload, sig="sha256=" + "0" * 64), rows=rows)[0] == 403
    assert webhooks.handle(*_gh("check_suite", payload, key="wrong"), rows=rows)[0] == 403
    h, body = _gh("check_suite", payload)
    assert webhooks.handle(h, body + b" ", rows=rows)[0] == 403  # the body is what's signed


def test_github_without_a_configured_secret_is_refused(gl_home, monkeypatch, tmp_path):
    monkeypatch.delenv("GREENLIGHT_WEBHOOK_GITHUB_SECRET", raising=False)
    assert webhooks.handle(*_gh("pull_request", {}), rows=_rows(tmp_path))[0] == 403
    (gl_home / "webhooks").mkdir()
    (gl_home / "webhooks" / "github.secret").write_text(TEST_HMAC_KEY + "\n")
    payload = {"action": "synchronize", "repository": {"full_name": "octo/app"},
               "pull_request": {"number": 7, "head": {"ref": "other"}}}
    assert webhooks.handle(*_gh("pull_request", payload), rows=_rows(tmp_path)) == (202, "queued")  # by PR number


def test_gitlab_token_verification(gl_home, secrets_env, tmp_path):
    rows = _rows(tmp_path)
    payload = {"object_kind": "pipeline", "project": {"path_with_namespace": "grp/sub/app"},
               "object_attributes": {"status": "failed", "ref": "lab"}}
    body = json.dumps(payload).encode()
    ok = {"X-Gitlab-Event": "Pipeline Hook", "X-Gitlab-Token": TEST_HMAC_KEY}
    assert webhooks.handle(ok, body, rows=rows) == (202, "queued")
    assert webhooks.handle({"X-Gitlab-Event": "Pipeline Hook"}, body, rows=rows)[0] == 401
    assert webhooks.handle({**ok, "X-Gitlab-Token": TEST_HMAC_KEY + "x"}, body, rows=rows)[0] == 403
    running = json.dumps(payload | {"object_attributes": {"status": "running", "ref": "lab"}}).encode()
    assert webhooks.handle(ok, running, rows=rows) == (202, "ignored_event")
    note = {"object_kind": "note", "project": {"path_with_namespace": "grp/sub/app"},
            "object_attributes": {"noteable_type": "MergeRequest"}, "merge_request": {"iid": 3, "source_branch": "x"}}
    assert webhooks.handle(ok, json.dumps(note).encode(), rows=rows) == (202, "queued")


def test_unknown_repos_and_events_are_ignored(gl_home, secrets_env, tmp_path):
    rows = _rows(tmp_path)
    other = {"action": "completed", "repository": {"full_name": "someone/else"}, "workflow_run": {"head_branch": "feat"}}
    assert webhooks.handle(*_gh("workflow_run", other), rows=rows) == (202, "unknown_repo")
    assert webhooks.handle(*_gh("push", {"repository": {"full_name": "octo/app"}}), rows=rows) == (202, "ignored_event")
    plain_issue = {"repository": {"full_name": "octo/app"}, "issue": {"number": 7}}
    assert webhooks.handle(*_gh("issue_comment", plain_issue), rows=rows) == (202, "ignored_event")
    assert webhooks.handle({}, b"{}", rows=rows) == (400, "no_forge")
    h, _ = _gh("pull_request", {})
    bad = b"not json"
    h["X-Hub-Signature-256"] = "sha256=" + hmac.new(TEST_HMAC_KEY.encode(), bad, hashlib.sha256).hexdigest()
    assert webhooks.handle(h, bad, rows=rows) == (400, "bad_json")
    assert microtick.entries() == []


def test_webhook_trail_holds_no_secret_or_payload(gl_home, secrets_env, tmp_path):
    payload = {"action": "submitted", "repository": {"full_name": "octo/app"},
               "pull_request": {"number": 7, "head": {"ref": "feat"}}, "review": {"body": "private words"}}
    webhooks.handle(*_gh("pull_request_review", payload), rows=_rows(tmp_path))
    trail = (gl_home / "diag" / "events.jsonl").read_text()
    for leak in (TEST_HMAC_KEY, "private words", "octo/app", "feat"):
        assert leak not in trail
    ev = [json.loads(line) for line in trail.splitlines() if '"webhook"' in line][-1]
    assert ev["forge"] == "github" and ev["reason"] == "review" and ev["outcome"] == "queued" and "repo_h" in ev


def test_http_server_limits(gl_home, secrets_env, tmp_path):
    (gl_home / "last.json").write_text(json.dumps({"rows": _rows(tmp_path)}))
    srv = webhooks.server("127.0.0.1", 0)
    assert srv.server_address[0] == "127.0.0.1"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/hook"

    def post(headers, body):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        payload = {"action": "opened", "repository": {"full_name": "octo/app"},
                   "pull_request": {"number": 7, "head": {"ref": "feat"}}}
        assert post(*_gh("pull_request", payload)) == 202
        assert post(*_gh("pull_request", payload, sig=False)) == 401
        # Oversized Content-Length returns 413 without reading the body; send headers only so macOS
        # doesn't race TCP RST (Errno 54) while writing 256 KB into a socket the server closes.
        import http.client
        big_h, big = _gh("pull_request", {"pad": "x" * (webhooks.MAX_BODY + 10)})
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        try:
            conn.putrequest("POST", "/hook")
            for k, v in big_h.items():
                conn.putheader(k, v)
            conn.putheader("Content-Length", str(len(big)))
            conn.endheaders()
            assert conn.getresponse().status == 413
        finally:
            conn.close()
        with pytest.raises(urllib.error.HTTPError) as get_err:
            urllib.request.urlopen(url, timeout=10)
        assert get_err.value.code == 405
        # Missing or non-ASCII Content-Length returns 411 instead of raising ValueError
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        try:
            conn.putrequest("POST", "/hook")
            conn.endheaders()
            assert conn.getresponse().status == 411
        finally:
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(microtick.entries()) == 1


def test_default_bind_is_loopback():
    assert webhooks.DEFAULT_BIND == "127.0.0.1"


def test_serve_refuses_when_disabled(gl_home, capsys):
    assert webhooks.main(["serve"]) == 2
    assert webhooks.main(["check"]) == 0
    assert TEST_HMAC_KEY not in capsys.readouterr().out


# ---- Additional edge-case & CLI coverage


def test_microtick_cli_watch_prune_and_timeout(gl_home, tmp_path, capsys):
    ws = _ws(tmp_path, "cli")
    _config(gl_home, debounce=0, cooldown=0, retry=5)
    assert microtick.main(["enqueue", ws, "--reason=ci"]) == 0
    assert json.loads(capsys.readouterr().out)["reasons"] == {"ci": 1}
    assert microtick.main(["list"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    ran = []
    with mock.patch.object(microtick, "run_tick", side_effect=lambda p, t: ran.append(p) or 0):
        assert microtick.main(["drain"]) == 0
        out = json.loads(capsys.readouterr().out)
    assert ran == [ws] and out[0]["rc"] == 0
    assert microtick.drain(now=1e9, runner=lambda p, t: 0) == []
    # Idle entry older than KEEP_SECS is pruned on drain without unlinking the lock file
    microtick.run_due(now=time.time() + microtick.KEEP_SECS + 10, runner=lambda p, t: 0)
    assert microtick.entries() == []
    # watch(once=True) drains due entries and survives errors
    with mock.patch.object(microtick, "run_due", side_effect=RuntimeError("boom")):
        microtick.watch(interval=0.1, once=True)
    # help exits 2
    assert microtick.main(["unknown"]) == 2
    # run_tick kills timed-out subprocess group and returns 124
    fake_proc = mock.MagicMock(pid=999999)
    fake_proc.wait.side_effect = [subprocess.TimeoutExpired(["orchestrate.py"], 0.1), -9]
    with mock.patch.object(microtick.subprocess, "Popen", return_value=fake_proc), \
            mock.patch.object(microtick.os, "killpg") as killpg:
        assert microtick.run_tick(ws, timeout=0.1) == 124
        assert mock.call(999999, microtick.signal.SIGKILL) in killpg.call_args_list  # the tick's own group dies


def test_microtick_requeue_merges_concurrent_triggers_and_preserves_last_run(gl_home, tmp_path):
    _config(gl_home, debounce=1, cooldown=30, retry=5)
    ws = _ws(tmp_path, "rq")
    microtick.enqueue(ws, "ci", now=100.0)
    assert microtick.run_due(now=105.0, runner=lambda p, t: 0)[0]["rc"] == 0
    microtick.enqueue(ws, "mr", now=110.0)  # due at 135 (cooldown)

    def busy_with_concurrent_event(path, timeout):
        microtick.enqueue(ws, "pane_done", now=136.0)
        return microtick.LOCK_BUSY

    out = microtick.run_due(now=135.0, runner=busy_with_concurrent_event)
    assert out[0]["rc"] == microtick.LOCK_BUSY
    rec = microtick.entries()[0]
    assert rec["pending"] and rec["last_run"] == 105.0
    assert rec["reasons"] == {"mr": 1, "pane_done": 1} and rec["n"] == 2
    # schedule() respects retry_at when a new trigger arrives before retry_at
    after = microtick.schedule(rec, 136.0, microtick.DEFAULTS | {"debounce": 1})
    assert after["due"] >= rec["retry_at"]


def test_microtick_symlinks_and_config_cache(gl_home, tmp_path):
    # Bad JSON in config falls back to DEFAULTS
    (gl_home / "config.json").write_text("{not-json")
    assert microtick.config()["debounce"] == microtick.DEFAULTS["debounce"]
    # Symlinked queue dir is refused
    target = tmp_path / "elsewhere"
    target.mkdir()
    (gl_home / "microticks").symlink_to(target)
    with pytest.raises(OSError):
        microtick.enqueue(_ws(tmp_path), "ci")
    (gl_home / "microticks").unlink()
    # Symlinked entry JSON is ignored
    (gl_home / "microticks").mkdir()
    (gl_home / "microticks" / "abc.json").symlink_to(target)
    assert microtick._read("abc") == {}


def test_osc133_prompt_return_triggers_pane_done(gl_home, tmp_path):
    _config(gl_home, local=True)
    ws = _ws(tmp_path, "osc133")
    seen = {"agent": None, "cwd": ws}
    # Plain shell prompt without prior working state never fires
    pane_log._record_osc("sess-shell", "\x1b]133;A\x07$ ", "", gl_home, seen)
    assert microtick.entries() == []
    # Agent starts working, then exits back to shell prompt (OSC 133;A or D)
    pane_log._record_osc("sess-shell", osc.format_status("working", app="claude"), "", gl_home, seen)
    assert seen["agent"] == "working"
    pane_log._record_osc("sess-shell", "\x1b]133;D;0\x07\x1b]133;A\x07$ ", "", gl_home, seen)
    q = microtick.entries()
    assert len(q) == 1 and q[0]["reasons"] == {"pane_done": 1} and seen["agent"] == "done"


def test_orchestrate_empty_workspace_flag_and_plan_workspace(gl_home, tmp_path):
    env = {**os.environ, "GREENLIGHT_HOME": str(gl_home)}
    a, b = _ws(tmp_path, "a"), _ws(tmp_path, "b")
    (gl_home / "last.json").write_text(json.dumps({"rows": [_row("a", a), _row("b", b)]}))
    p_bad = subprocess.run([sys.executable, str(ROOT / "scripts" / "orchestrate.py"), "tick", "--workspace="],
                           env=env, capture_output=True, text=True, timeout=60)
    assert p_bad.returncode != 0 and "usage:" in p_bad.stderr
    p_plan = subprocess.run([sys.executable, str(ROOT / "scripts" / "orchestrate.py"), "plan", "--json", "--workspace", b],
                            env=env, capture_output=True, text=True, timeout=60)
    assert p_plan.returncode == 0
    acts = json.loads(p_plan.stdout)
    assert acts and {act["ws"] for act in acts} == {"b"}


def test_webhook_events_malformed_payloads_and_serve_cli(gl_home, secrets_env, tmp_path):
    rows = _rows(tmp_path)
    # GitHub status, issue_comment on PR, check_run via check_suite.pull_requests
    st = {"state": "success", "repository": {"full_name": "octo/app"}, "branches": [{"name": "feat"}]}
    assert webhooks.handle(*_gh("status", st), rows=rows) == (202, "queued")
    ic = {"repository": {"full_name": "octo/app"}, "issue": {"number": 7, "pull_request": {"url": "u"}}}
    assert webhooks.handle(*_gh("issue_comment", ic), rows=rows) == (202, "queued")
    cr = {"action": "completed", "repository": {"full_name": "octo/app"},
          "check_run": {"check_suite": {"head_branch": "other", "pull_requests": [{"number": 7}]}}}
    assert webhooks.handle(*_gh("check_run", cr), rows=rows) == (202, "queued")
    # Malformed non-dict sub-object & bool PR number do not crash or match
    bad_gh = {"action": "completed", "repository": {"full_name": "octo/app"}, "check_suite": "not-a-dict"}
    assert webhooks.handle(*_gh("check_suite", bad_gh), rows=rows) == (202, "ignored_event")
    bool_pr = {"action": "opened", "repository": {"full_name": "octo/app"},
               "pull_request": {"number": True, "head": {"ref": "none"}}}
    assert webhooks.handle(*_gh("pull_request", bool_pr), rows=rows) == (202, "unknown_repo")
    # GitLab merge_request (open & approved), MR pipeline with source_branch, malformed object_attributes
    gl_h = {"X-Gitlab-Event": "Merge Request Hook", "X-Gitlab-Token": TEST_HMAC_KEY}
    mr_open = {"object_kind": "merge_request", "project": {"path_with_namespace": "grp/sub/app"},
               "object_attributes": {"action": "open", "iid": 3, "source_branch": "lab"}}
    assert webhooks.handle(gl_h, json.dumps(mr_open).encode(), rows=rows) == (202, "queued")
    mr_app = {"object_kind": "merge_request", "project": {"path_with_namespace": "grp/sub/app"},
              "object_attributes": {"action": "approved", "iid": 3, "source_branch": "lab"}}
    assert webhooks.handle(gl_h, json.dumps(mr_app).encode(), rows=rows) == (202, "queued")
    mr_pipe = {"object_kind": "pipeline", "project": {"path_with_namespace": "grp/sub/app"},
               "object_attributes": {"status": "success", "ref": "refs/merge-requests/999/head"},
               "merge_request": {"source_branch": "lab"}}
    assert webhooks.handle(gl_h, json.dumps(mr_pipe).encode(), rows=rows) == (202, "queued")
    bad_gl = {"object_kind": "pipeline", "project": {"path_with_namespace": "grp/sub/app"}, "object_attributes": "oops"}
    assert webhooks.handle(gl_h, json.dumps(bad_gl).encode(), rows=rows) == (202, "ignored_event")
    # Symlinked secret file is refused
    (gl_home / "webhooks").mkdir()
    real = tmp_path / "real.secret"
    real.write_text(TEST_HMAC_KEY)
    (gl_home / "webhooks" / "github.secret").symlink_to(real)
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("GREENLIGHT_WEBHOOK_GITHUB_SECRET", None)
        assert webhooks.secret("github") is None
    # serve CLI path when enabled
    _config(gl_home, webhooks={"enabled": True, "bind": "127.0.0.1", "port": 0})
    fake_srv = mock.MagicMock()
    fake_srv.serve_forever.side_effect = KeyboardInterrupt()
    with mock.patch.object(webhooks, "server", return_value=fake_srv) as mk:
        assert webhooks.main(["serve", "--bind=127.0.0.1", "--port=0"]) == 0
        mk.assert_called_once_with("127.0.0.1", 0)
        fake_srv.server_close.assert_called_once()
    assert webhooks.main(["help"]) == 2


def _scan(home: Path, *rows: dict, orchestrator: bool | None = True) -> None:
    """last.json with these rows, and (unless None) an orchestrator automation, enabled or not (poll_enabled)."""
    (home / "last.json").write_text(json.dumps({"rows": list(rows)}))
    if orchestrator is not None:
        (home / "automations.json").write_text(json.dumps({"greenlight": {"schedule": "*/30 * * * *", "kind": "orchestrator",
                                                                          "enabled": orchestrator}}))


def test_poll_queues_a_workspace_whose_agent_stopped_working(gl_home, tmp_path):
    """Any harness in any ADE: poll() diffs the ADE's agent states against its last run (first sight is never an edge),
    and queues a workspace once its agent has stayed stopped `settle` s (default 120); one that resumes starts over."""
    a, b, c, d = (_ws(tmp_path, n) for n in "abcd")
    _scan(gl_home, *({"id": p, "path": p, "next": {"owner": "agent"}} for p in (a, b, c, d)))
    stranger = _ws(tmp_path, "not-scanned")
    first = {a: {"working"}, b: {"working", "done"}, c: {"done"}, d: {"working"}, stranger: {"working"}}
    assert microtick.poll(first, now=1000) == []
    stopped = {a: {"done"}, b: {"waiting", "done"}, c: {"working"}, d: {"done"}, stranger: {"done"}}
    assert microtick.poll(stopped, now=1060) == []  # settling
    assert microtick.poll(stopped | {d: {"working"}}, now=1120) == []  # d resumed: a pause, not the end
    assert microtick.poll(stopped, now=1179) == []
    assert sorted(microtick.poll(stopped, now=1180)) == [(a, "agent_done"), (b, "agent_waiting")]
    assert {e["path"]: e["reasons"] for e in microtick.entries()} == {a: {"agent_done": 1}, b: {"agent_waiting": 1}}
    assert microtick.poll(stopped, now=1239) == []  # once per edge; d's wait began again at 1180
    assert microtick.poll(stopped, now=1300) == [(d, "agent_done")]


def test_poll_forgets_agent_states_it_hasnt_read_for_ten_minutes(gl_home, tmp_path):
    """Off, asleep or the ADE down: an agent that stopped long ago is first sight, not a burst of stale edges."""
    a, b = _ws(tmp_path, "a"), _ws(tmp_path, "b")
    _scan(gl_home, *({"id": p, "path": p, "next": {"owner": "agent"}} for p in (a, b)))
    assert microtick.poll({a: {"working"}, b: {"working"}}, now=1000) == []
    assert microtick.poll({a: {"done"}, b: {"working"}}, now=1060) == []  # a settling, b busy
    gone = 1060 + microtick.POLL_FORGET + 1
    assert microtick.poll({a: {"done"}, b: {"done"}}, now=gone) == []
    assert microtick.poll({a: {"done"}, b: {"done"}}, now=gone + 600) == []  # never seen working since: nothing fires
    assert microtick.poll({a: {"working"}}, now=5000) == []
    with mock.patch.object(microtick, "_agent_states", return_value=None):
        for t in range(5060, 5060 + microtick.POLL_FORGET + 120, 60):  # the ADE down for over ten minutes
            assert microtick.poll(None, lambda r: None, now=t) == []
    assert microtick.poll({a: {"done"}}, now=6000) == []
    assert microtick.poll({a: {"done"}}, now=6200) == []
    assert microtick.poll({a: {"working"}}, now=6260) == []  # still read at the normal pace: edges fire again
    assert microtick.poll({a: {"done"}}, now=6320) == []
    assert microtick.poll({a: {"done"}}, now=6440) == [(a, "agent_done")]


def test_poll_keeps_its_last_states_when_the_ade_cannot_say(gl_home, tmp_path, monkeypatch):
    a = _ws(tmp_path, "a")
    _scan(gl_home, {"id": a, "path": a, "next": {"owner": "agent"}})
    _config(gl_home, settle=0)
    assert microtick.poll({a: {"working"}}) == []
    real = microtick._agent_states
    monkeypatch.setattr(microtick, "_agent_states", lambda: None)
    assert microtick.poll() == []  # an ADE error isn't "stopped working"
    assert microtick.poll({a: {"done"}}) == [(a, "agent_done")]
    import greenlight
    monkeypatch.setattr(greenlight, "orca", lambda *_: {"worktrees": [{"path": "/w", "agents": [{"state": "working"}, {}]}, {}]})
    assert real() == {"/w": {"working", "None"}}

    def down(*a):
        raise RuntimeError("ADE down")
    monkeypatch.setattr(greenlight, "orca", down)
    assert real() is None


def test_poll_cli_drains_even_when_the_poll_fails(gl_home, monkeypatch, capsys):
    """auto.py leaves draining to `microtick.py poll`: a broken poll must not stop the step/verify micro-ticks."""
    monkeypatch.setattr(microtick, "poll", mock.Mock(side_effect=RuntimeError("x")))
    monkeypatch.setattr(microtick, "run_due", mock.Mock(return_value=[]))
    assert microtick.main(["poll"]) == 0
    microtick.run_due.assert_called_once()
    assert json.loads(capsys.readouterr().out) == {"queued": [], "ran": []}


def test_poll_queues_a_ci_row_once_its_pipeline_finishes(gl_home, tmp_path):
    a, b = _ws(tmp_path, "a"), _ws(tmp_path, "b")
    _scan(gl_home, {"id": a, "path": a, "next": {"owner": "ci"}}, {"id": b, "path": b, "next": {"owner": "agent"}})
    heads: dict[str, str | None] = {a: None, b: "never-asked"}
    assert microtick.poll({}, lambda r: heads[r["path"]]) == []  # still running; b isn't waiting on CI
    heads[a] = "sha1"
    assert microtick.poll({}, lambda r: heads[r["path"]]) == [(a, "ci")]
    assert microtick.entries()[0]["due"] <= time.time()  # immediate: the poll drains it right after
    assert microtick.poll({}, lambda r: heads[r["path"]]) == []  # the same head never queues twice
    heads[a] = "sha2"
    assert microtick.poll({}, lambda r: heads[r["path"]]) == [(a, "ci")]  # a new push's pipeline does
    heads[a] = None
    assert microtick.poll({}, lambda r: heads[r["path"]]) == []  # re-run at the same head...
    heads[a] = "sha2"
    assert microtick.poll({}, lambda r: heads[r["path"]]) == [(a, "ci")]  # ...queues again when it finishes
    _scan(gl_home, {"id": a, "path": a, "next": {"owner": "agent"}})  # the tick moved on (e.g. a CI retry at sha2)
    assert microtick.poll({}, lambda r: heads[r["path"]]) == []
    _scan(gl_home, {"id": a, "path": a, "next": {"owner": "ci"}})  # the retry ran and finished between two polls
    assert microtick.poll({}, lambda r: heads[r["path"]]) == [(a, "ci")]

    def boom(r):
        raise RuntimeError("forge down")
    assert microtick.poll({}, boom) == []


def test_poll_off_and_ci_settled_per_forge(gl_home, tmp_path, monkeypatch):
    a = _ws(tmp_path, "a")
    _scan(gl_home, {"id": a, "path": a, "next": {"owner": "ci"}})
    _config(gl_home, poll=False)
    assert microtick.poll({}, lambda r: "sha") == []
    import greenlight
    gh = {"headRefOid": "h1", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}, {"state": "SUCCESS"}]}
    monkeypatch.setattr(greenlight, "gh", lambda *a: gh)
    row = {"project": "o/r", "forge": "github", "mr": {"iid": 7}}
    assert microtick.ci_settled(row) == "h1"  # finished, whatever the result
    gh["statusCheckRollup"].append({"status": "IN_PROGRESS", "conclusion": "SUCCESS", "completedAt": "2026-12-07T23:00:35Z"})
    assert microtick.ci_settled(row) == "h1"  # GitHub can leave status IN_PROGRESS once conclusion is set
    gh["statusCheckRollup"].append({"status": "IN_PROGRESS", "conclusion": ""})
    assert microtick.ci_settled(row) is None
    gh["statusCheckRollup"][-1] = {"status": "IN_PROGRESS"}
    assert microtick.ci_settled(row) is None
    gh["statusCheckRollup"] = [{"state": "PENDING"}]
    assert microtick.ci_settled(row) is None
    gh["statusCheckRollup"] = []
    assert microtick.ci_settled(row) is None  # no checks yet
    # GitHub may never start a pipeline on a conflicting draft.
    row["next"] = {"step": "no_conflicts", "owner": "ci"}
    gh["mergeable"] = "UNKNOWN"
    assert microtick.ci_settled(row) is None
    gh["mergeStateStatus"] = "DIRTY"
    assert microtick.ci_settled(row) == "h1"
    gh.pop("mergeStateStatus")
    for state in ("CONFLICTING", "MERGEABLE"):
        gh["mergeable"] = state
        assert microtick.ci_settled(row) == "h1"
    queued, fired = microtick._ci_edges({a: row}, {"ci": {a: "h1"}}, microtick.ci_settled)
    assert queued == [(a, "ci")]
    assert microtick._ci_edges({a: row}, {"ci": fired}, microtick.ci_settled)[0] == []
    row["next"]["step"] = "ci_green"
    gh["statusCheckRollup"] = [{"state": "SUCCESS"}]
    assert microtick._ci_edges({a: row}, {"ci": fired}, microtick.ci_settled)[0] == [(a, "ci")]
    gl = {"sha": "g1", "head_pipeline": {"status": "running"}}
    monkeypatch.setattr(greenlight, "gl", lambda path: gl)
    monkeypatch.setattr(greenlight, "pid", lambda project: "1")
    row = {"project": "g/r", "forge": "gitlab", "mr": {"iid": 3}}
    assert microtick.ci_settled(row) is None
    gl["head_pipeline"]["status"] = "failed"
    assert microtick.ci_settled(row) == "g1"
    assert microtick.ci_settled({"project": "g/r", "mr": {}}) is None


def test_a_stale_plan_and_an_answer_queue_a_micro_tick(gl_home, tmp_path):
    import decisions
    ws = _ws(tmp_path)
    row = {"id": "wid", "path": ws, "name": "w", "card": "w", "next": {"step": "ci_green", "owner": "agent"}}
    for result, reason in ((["left w: MR head or lifecycle step changed since scan"], "stale"),
                           (["left w: a new MR opened since scan; dispatch needs a fresh plan"], "stale"),
                           (["left w: the goal changed since the scan"], "stale"),  # guard_merge's wording
                           (["left w: a linked workspace goal changed during final check"], "stale"),
                           (["left w: an agent started or is waiting since scan"], None),
                           (["left w: workspace gone since the scan"], None)):
        for f in (gl_home / "microticks").glob("*.json"):
            f.unlink()
        with mock.patch.object(orchestrate, "act_one", return_value=result):
            orchestrate.act([row], {}, [{"do": "dispatch", "id": "wid", "ws": "w", "sig": "s"}])
        assert [list(e["reasons"]) for e in microtick.entries()] == ([[reason]] if reason else []), result
    for i in range(microtick.CHAIN_MAX):  # capped like "step"
        microtick.enqueue(ws, "stale", now=2000.0 + i)
    assert microtick.enqueue(ws, "stale", now=2100.0) is None
    for f in (gl_home / "microticks").glob("*.json"):
        f.unlink()
    _scan(gl_home, row, orchestrator=False)  # greenlight turned off: an answer waits like everything else
    rec = decisions.record("w: greenlight won't continue on its own", "ping", ws=["wid"], infer_ws=False)
    decisions.settle(rec, "dispatch again", "inbox")
    assert microtick.entries() == []
    _scan(gl_home, row)
    decisions.settle(rec, "dispatch again", "inbox")
    assert [(e["path"], list(e["reasons"])) for e in microtick.entries()] == [(ws, ["answer"])]
    assert microtick.entries()[0]["chain"] == 0
    for i in range(microtick.CHAIN_MAX):  # greenlight answering itself doesn't reset the step/stale cap...
        microtick.enqueue(ws, "step", now=3000.0 + i)
    decisions.settle(rec, "dispatch again", "auto")
    assert microtick.entries()[0]["reasons"].get("auto_answer") is None  # ...it is capped with them
    assert microtick.enqueue(ws, "step", now=3100.0) is None
    decisions.settle(rec, "dispatch again", "chat")  # the user's own answer is a real trigger
    assert microtick.entries()[0]["reasons"]["answer"] == 2
    _config(gl_home, poll=False)  # "poll": false is the poll's switch only
    decisions.settle(rec, "dispatch again", "chat")
    assert microtick.entries()[0]["reasons"]["answer"] == 3


def test_a_ci_retry_queues_a_micro_tick(gl_home, tmp_path):
    """The re-run's own scan shows it running, so the row is `ci`-owned and the poll sees it finish."""
    ws = _ws(tmp_path)
    row = {"id": "wid", "path": ws, "name": "w", "card": "w", "next": {"step": "ci_green", "owner": "agent"}}
    _scan(gl_home, row | {"next": {"owner": "ci"}})
    assert microtick.poll({}, lambda r: "sha1") == [(ws, "ci")]
    with mock.patch.object(orchestrate, "act_one", return_value=["ci-retried w: unit (flake)"]):
        orchestrate.act([row], {}, [{"do": "ci_retry", "id": "wid", "ws": "w", "sig": "s"}])
    assert sorted(list(e["reasons"]) for e in microtick.entries()) == [["ci", "step"]]
    # a watcher's micro-tick rescanned it `ci`-owned and the re-run finished before any poll saw it running
    assert microtick.poll({}, lambda r: "sha1") == [(ws, "ci")]
    before = microtick._read(".poll")
    microtick.forget_ci(None)
    microtick.forget_ci("/not/polled")
    assert microtick._read(".poll") == before and before["ci"] == {ws: "sha1"}


def test_every_stale_scan_message_in_orchestrate_is_classified():
    """A reworded "left …" reason must not silently stop re-queueing: every message about the scan going stale either
    matches orchestrate.STALE or is one of the deliberate exceptions."""
    src = Path(orchestrate.__file__).read_text(encoding="utf-8")
    msgs = set(re.findall(r'"([^"\n(]*(?:since (?:the )?scan|during final check)[^"\n]*)"', src))  # "(": STALE itself
    assert len(msgs) >= 12, msgs
    unmatched = {m for m in msgs if not orchestrate.STALE.search(m)}
    assert unmatched == {"left full send since the scan: the merge is the user's again", "workspace gone since the scan",
                         "dispatch failed on {name}: workspace gone since scan",
                         "left {name}: an agent started or is waiting since scan"}, unmatched


def test_run_tick_timeout_kills_a_child_in_its_own_session(tmp_path, monkeypatch):
    """A local gate runs in its own session (local_gates.execute): a timed-out tick must not leave it running."""
    marker = tmp_path / "gate-survived"
    child = f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')"
    (tmp_path / "orchestrate.py").write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
        "time.sleep(60)\n")
    monkeypatch.setattr(microtick, "HERE", tmp_path)
    t = time.monotonic()
    assert microtick.run_tick(str(tmp_path), timeout=1) == 124
    assert time.monotonic() - t < 10
    time.sleep(3.5)
    assert not marker.exists()
