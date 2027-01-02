"""Tests for event-driven micro-ticks: microtick.py's queue, orchestrate.py --workspace, pane_log/osc triggers."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from conftest import ROOT

import fullsend
import greenlight
import microtick
import orchestrate
import osc
import pane_log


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
    other = microtick.enqueue(_ws(tmp_path, "other"), "ci", now=1002.0)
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
    microtick.enqueue(ws, "ci", now=1000.0)
    with mock.patch.object(microtick.time, "time", return_value=1005.0):
        out = microtick.run_due(now=1002.0, runner=lambda p, t: microtick.LOCK_BUSY)
    assert out[0]["rc"] == microtick.LOCK_BUSY
    rec = microtick.entries()[0]
    assert rec["pending"] and rec["due"] == 1006 and rec["reasons"] == {"ci": 1}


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
    microtick.enqueue(a, "ci", now=138)
    assert microtick.run_due(now=138, runner=lambda *_: 0)[0]["n"] == 1
    assert microtick.next_due() is None


def test_abandoned_claim_survives_restart_and_success_keeps_late_trigger(gl_home, tmp_path):
    _config(gl_home, debounce=0, cooldown=0, retry=5)
    ws = _ws(tmp_path)
    microtick.enqueue(ws, "ci", now=100)
    assert microtick._claim(microtick.key(ws), 100)  # simulate a dead drainer
    microtick.enqueue(ws, "ci", now=101)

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


@pytest.mark.parametrize("name,fields,enabled,due", [
    ("tick", {"schedule": "1 * * * *"}, True, False),
    ("tick", {}, False, False),
    ("bad name", {"schedule": "* * * * *"}, False, False),
    ("tick", {"schedule": "sometimes"}, False, False),
    ("tick", {"schedule": "* * * * *", "timeout": "later"}, False, False),
    ("tick", {"schedule": "* * * * *", "enabled": False}, False, False),
    ("tick", {"schedule": "* * * * *"}, True, True),
])
def test_named_orchestrator_eligibility(gl_home, name, fields, enabled, due):
    import auto

    (gl_home / "automations.json").write_text(json.dumps({name: {"kind": "orchestrator", **fields}}))
    with mock.patch.object(auto, "spawn") as spawn, mock.patch.object(auto, "poll_microticks", return_value=True), \
            mock.patch.object(auto, "deploy_copy"):
        auto.tick(now=time.mktime((2026, 1, 1, 12, 0, 0, 0, 0, -1)))
    assert spawn.called is due
    assert microtick.orchestrator_enabled() is enabled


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


def test_a_repeated_stall_ping_keeps_tick_json_parseable(gl_home, tmp_path, monkeypatch, capsys):
    row = _row("a", _ws(tmp_path, "a"), next={"step": "ci_green", "owner": "ci", "action": "wait for CI"})
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "script", lambda *args, **kw: (0, ""))
    monkeypatch.setattr(orchestrate.greenlight, "orca", lambda *args: {"worktrees": []})

    def stall(*_a, **_kw):  # the watchdog's own question, asked again within a day
        orchestrate.greenlight.ping("a: stalled agent", "@watchdog:a", [row["id"]], "agent-stalled", ask=True)
        return ["escalated stalled agent on a"]

    monkeypatch.setattr(orchestrate.guardrails, "watchdog", stall)
    monkeypatch.setattr(orchestrate.sys, "argv", ["orchestrate.py", "tick", "--json"])
    stall()
    capsys.readouterr()
    with pytest.raises(SystemExit):
        orchestrate.main()
    said = capsys.readouterr()
    assert json.loads(said.out)["phases"]["watchdog"] == {"ok": True, "done": ["escalated stalled agent on a"]}
    assert "already asked" in said.err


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


# ---- pane_log / osc transitions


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
    microtick.enqueue(ws, "ci", now=110.0)  # due at 135 (cooldown)

    def busy_with_concurrent_event(path, timeout):
        microtick.enqueue(ws, "pane_done", now=136.0)
        return microtick.LOCK_BUSY

    out = microtick.run_due(now=135.0, runner=busy_with_concurrent_event)
    assert out[0]["rc"] == microtick.LOCK_BUSY
    rec = microtick.entries()[0]
    assert rec["pending"] and rec["last_run"] == 105.0
    assert rec["reasons"] == {"ci": 1, "pane_done": 1} and rec["n"] == 2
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


def test_merge_audit_mr_reason_survives_and_removed_webhook_reasons_drain(gl_home, tmp_path):
    """audit.py merge still queues reason='mr'; removed webhook-only reasons ('review', 'comment')
    are no longer valid for new enqueues, while entries already queued under them still drain."""
    ws = _ws(tmp_path, "mr-wake")
    assert greenlight._trigger_verify_microtick("octo/x", 1, workspace=ws, spawn=False, reason="mr") is True
    q = microtick.entries()
    assert len(q) == 1 and q[0]["reasons"] == {"mr": 1}

    assert "review" not in microtick.REASONS and "comment" not in microtick.REASONS
    rec = microtick.enqueue(_ws(tmp_path, "legacy"), "review", now=100.0)
    assert rec is not None and rec["reasons"] == {"manual": 1}
    # A pre-upgrade entry already on disk with a removed webhook reason still drains normally.
    k = microtick.key(rec["path"])
    rec["reasons"] = {"review": 1, "comment": 1}
    microtick._write(k, rec)
    ran = microtick.run_due(now=time.time() + 100.0, runner=lambda _p, _t: 0)
    by_key = {r["key"]: r for r in ran}
    assert by_key[microtick.key(ws)]["reason"] == "mr" and by_key[microtick.key(ws)]["rc"] == 0
    assert by_key[k]["reason"] in ("review", "comment") and by_key[k]["rc"] == 0
    assert not any(e["pending"] for e in microtick.entries())


def test_drift_chains_only_when_confirmed(gl_home, tmp_path):
    row = {"path": _ws(tmp_path)}
    orchestrate.chain_after(row, "drift", ["left row: waiting"])
    assert not microtick.entries()
    orchestrate.chain_after(row, "drift", ["confirmed drift on row (full send)"])
    assert microtick.entries()[0]["due"] <= time.time()


def test_full_send_done_wakes_without_counting_pauses(gl_home, tmp_path, monkeypatch):
    ws = _ws(tmp_path)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    assert not pane_log.trigger_microtick(ws, "pane_done")
    fullsend.set_member(ws, "ws", "ws", True)
    assert not pane_log.trigger_microtick(ws, "pane_waiting")
    assert pane_log.trigger_microtick(ws, "pane_done")
    rec = microtick.entries()[0]
    assert rec["due"] <= time.time() and rec["generation"] == fullsend.generation({"path": ws})


def test_push_wakes_only_after_success(gl_home, tmp_path, monkeypatch):
    import audit

    ws = _ws(tmp_path)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(audit, "origin_push_url", lambda *a: "origin")
    monkeypatch.setattr(audit, "save", lambda *a, **kw: None)
    monkeypatch.setattr(audit, "advance_source_tracking", lambda *a: True)
    args = (ws, {"project": "a/b", "forge": "github"}, {}, False, [], "origin", "", "main", "old", "sha", "branch", False)
    for code in (1, 0):
        monkeypatch.setattr(audit, "push_audited", lambda *a, rc=code, **kw: rc)
        assert audit._execute_push_gate(*args) == code
        assert len(microtick.entries()) == int(code == 0)
    rec = microtick.entries()[0]
    assert rec["due"] <= time.time() and rec["reasons"] == {"mr": 1}


def test_prebake_rechecks_inputs_and_consumes_once(gl_home, tmp_path, monkeypatch):
    ws = _ws(tmp_path)
    job = {"path": ws, "mr": {"sha": "abc"}, "_fs_generation": ""}
    path = orchestrate._prebake_path(ws)
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(orchestrate, "prebake_tryout", lambda job: {"bundle": {"ok": True}})
    with mock.patch.object(orchestrate, "_start_worker", wraps=orchestrate._start_worker) as spawn, mock.patch.object(orchestrate.subprocess, "Popen"):
        assert orchestrate._queue_prebake(job)["pending"]
        assert spawn.call_count == 1
        with path.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert json.load(lock) == job
            assert orchestrate._queue_prebake(job)["pending"] and spawn.call_count == 1
            orchestrate._run_prebake(job)
        assert microtick.entries()[0]["due"] <= time.time()
        assert orchestrate._queue_prebake(job)["bundle"]["ok"]
        assert orchestrate._queue_prebake(job)["pending"] and spawn.call_count == 2
        orchestrate._run_prebake(job)
        assert orchestrate._queue_prebake({**job, "base_sha": "changed"})["pending"] and spawn.call_count == 3
        orchestrate._run_prebake({**job, "_fs_generation": "withdrawn"})
        assert not path.with_suffix(".json").exists()


def test_ready_only_fuses_current_audited_merge(gl_home, tmp_path, monkeypatch):
    mr = {"iid": 42, "sha": "abc", "target_branch": "main", "source_branch": "feature", "draft": True}
    row = {"path": _ws(tmp_path), "project": "a/b", "mr": mr, "name": "ws"}
    live = {**mr, "draft": False}
    cmd = [sys.executable, str(greenlight.HERE / "audit.py"), "checked-merge"]
    nxt = {"step": "merge", "owner": "greenlight", "action": "merge (semantic audit passed)", "cmd": cmd}
    monkeypatch.setattr(fullsend, "generation", lambda r: "gen")
    monkeypatch.setattr(greenlight, "mr_details", lambda *a: live)
    monkeypatch.setattr(greenlight, "evaluate", lambda *a: nxt)
    monkeypatch.setattr(orchestrate, "plan", lambda *a, **kw: [{"do": "cmd", "cmd": cmd, "generation": "gen"}])
    with mock.patch.object(orchestrate, "act_one", return_value=["ran merge"]) as act:
        assert not orchestrate._merge_after_ready(row, "old", [])
        for field, value in (("sha", "other"), ("target_branch", "new"), ("draft", True)):
            with mock.patch.dict(live, {field: value}):
                assert not orchestrate._merge_after_ready(row, "gen", [])
        with mock.patch.dict(nxt, {"owner": "ci"}):
            assert not orchestrate._merge_after_ready(row, "gen", [])
        act.assert_not_called()
        # A merge command that queued (did not set _merged_now) must not mark the parent row merged.
        assert orchestrate._merge_after_ready(row, "gen", []) == ["ran merge"]
        assert act.call_count == 1 and not row.get("_merged_now")
    def _merged_act(r_arg, *_a, **_kw):
        r_arg["_merged_now"] = True
        return ["ran merge"]
    with mock.patch.object(orchestrate, "act_one", side_effect=_merged_act) as act:
        assert orchestrate._merge_after_ready(row, "gen", []) == ["ran merge"]
        assert act.call_count == 1 and row["_merged_now"]


def test_prebake_worker_rejects_missing_or_moved_evidence(gl_home, git_repo, monkeypatch):
    import tryout

    repo = git_repo()
    (repo / ".greenlight-tryout.json").write_text("{}")
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "opt in"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", sha], check=True)
    row = {"path": str(repo), "id": "ws", "project": "owner/repo", "mr": {"sha": sha, "target_branch": "main"}}
    job = orchestrate._prebake_job(row, tryout.make_plan(repo))
    bundle = {"ok": True, "sha": sha, "revision_verified": True}
    monkeypatch.setattr(tryout, "run_tryout", lambda **kw: bundle)
    with mock.patch.object(orchestrate, "TICK_LOCK_FD", 99), mock.patch.object(orchestrate, "_start_worker") as start:
        assert orchestrate.prebake_tryout(row) == {"pending": True}
        assert json.loads(json.dumps(start.call_args.args[1])) == job
    assert orchestrate.prebake_tryout(job)["bundle"] == bundle
    for field, value in (("sha", "other"), ("revision_verified", False)):
        with mock.patch.dict(bundle, {field: value}):
            assert orchestrate.prebake_tryout(job) is None
    assert orchestrate.prebake_tryout({**job, "base_sha": "stale"}) is None
    (repo / "untracked").touch()
    assert orchestrate.prebake_tryout(job) is None


def test_prebake_survives_target_advance_with_same_merge_base(gl_home, git_repo, monkeypatch):
    import diag
    import tryout

    repo = git_repo()
    git = ["git", "-C", str(repo)]
    (repo / ".greenlight-tryout.json").write_text("{}")
    (repo / "Makefile").write_text("lint:\n\ttrue\ntest-ios:\n\ttrue\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    merge_base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", merge_base], check=True)
    (repo / "feature.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "feature"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    row = {"path": str(repo), "id": "ws", "project": "owner/repo", "goal": "ship it",
           "mr": {"iid": 1, "sha": sha, "source_branch": "feat", "target_branch": "main", "title": "Feat"}}
    job = orchestrate._prebake_job(row, tryout.make_plan(repo))
    assert job["base_sha"] == merge_base
    bundle = {"ok": True, "sha": sha, "revision_verified": True}

    def advance_main_during_run(**_kw):
        blob = subprocess.check_output([*git, "hash-object", "-w", "--stdin"], input="moved\n", text=True).strip()
        tree = subprocess.check_output([*git, "mktree"], input=f"100644 blob {blob}\tother.txt\n", text=True).strip()
        new_tip = subprocess.check_output([*git, "commit-tree", tree, "-p", merge_base, "-m", "main moved"], text=True).strip()
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", new_tip], check=True)
        return bundle

    monkeypatch.setattr(tryout, "run_tryout", advance_main_during_run)
    events: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(diag, "event", lambda *a, **kw: events.append((a, kw)))
    got = orchestrate.prebake_tryout(job)
    assert got is not None and got["bundle"] == bundle
    assert orchestrate._prebake_job(row, tryout.make_plan(repo)) == job
    # Voiding when goal, title, target, generation, or merge-base changes emits a token-only diag event.
    with mock.patch.object(orchestrate, "_start_worker"):
        for mutated in (
            {**job, "goal": "changed"},
            {**job, "mr": {**job["mr"], "title": "Renamed"}},
            {**job, "mr": {**job["mr"], "target_branch": "release"}},
            {**job, "_fs_generation": "gen2"},
            {**job, "base_sha": "stale"},
        ):
            events.clear()
            orchestrate._run_prebake(job)
            assert orchestrate._queue_prebake(mutated) == {"pending": True}
            assert any(a == ("prebake",) and kw.get("did") == "voided" and diag.token(kw.get("reason", "")) for a, kw in events)


def test_prebake_retries_failed_ios_once_on_other_host_then_builder_fix(gl_home, git_repo, monkeypatch):
    import diag
    import tryout

    repo = git_repo()
    git = ["git", "-C", str(repo)]
    (repo / ".greenlight-tryout.json").write_text("{}")
    (repo / "Makefile").write_text("lint:\n\ttrue\ntest-ios:\n\ttrue\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    (repo / "ios").mkdir()
    (repo / "ios" / "App.swift").write_text("// change\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "ios"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    row = {"path": str(repo), "id": "ws", "name": "ws", "card": "ws", "project": "owner/repo",
           "goal": "fix ios", "next": {"step": "verified", "owner": "agent", "action": "verify"},
           "mr": {"iid": 7, "sha": sha, "source_branch": "feat", "target_branch": "main", "title": "Fix iOS"}}
    job = orchestrate._prebake_job(row, tryout.make_plan(repo))
    runs = [
        {"ok": False, "sha": sha, "revision_verified": True, "runner": "studio",
         "gates": [{"name": "test-ios", "ok": False, "rc": 1, "test_failed": True,
                    "detail": "Test case 'BoardTests.testAlpha()' failed"}]},
        {"ok": False, "sha": sha, "revision_verified": True, "runner": "mini",
         "gates": [{"name": "test-ios", "ok": False, "rc": 1, "test_failed": True,
                    "detail": "Test case 'ChiefTests.testBeta()' failed"}]},
    ]
    seen_kwargs: list[dict] = []

    def fake_tryout(**kw):
        seen_kwargs.append(kw)
        return runs.pop(0)

    events: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(tryout, "run_tryout", fake_tryout)
    monkeypatch.setattr(diag, "event", lambda *a, **kw: events.append((a, kw)))
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    monkeypatch.setattr(orchestrate, "local_ahead", lambda _r: None)
    monkeypatch.setattr(orchestrate, "local_gate_failure", lambda _r: None)
    with mock.patch.object(orchestrate, "TICK_LOCK_FD", 99), \
            mock.patch.object(orchestrate, "_start_worker") as spawn:
        assert orchestrate._prepare_verified_turn(row, "ws", "ws", "#7", {})[3] == ["left ws: tryout running"]
        assert spawn.call_count == 1
        with mock.patch.object(orchestrate, "TICK_LOCK_FD", None):
            orchestrate._run_prebake(job)
        # First iOS failure retries once on another host.
        assert orchestrate._prepare_verified_turn(row, "ws", "ws", "#7", {})[3] == ["left ws: tryout running"]
        assert spawn.call_count == 2
        assert any(a == ("prebake",) and kw.get("did") == "retry" for a, kw in events)
        with mock.patch.object(orchestrate, "TICK_LOCK_FD", None):
            orchestrate._run_prebake(job)
        assert seen_kwargs[1].get("avoid_host") == "studio"
        # Second iOS failure takes the builder-fix path with failing test names from both runs.
        r2, _, failed, done = orchestrate._prepare_verified_turn(row, "ws", "ws", "#7", {})
        assert done is None and failed == ["test-ios"] and spawn.call_count == 2
        assert r2["mr"]["verify"]["phase"] == "fix"
        joined = " ".join(r2["mr"]["verify"]["defects"])
        assert "BoardTests.testAlpha" in joined and "ChiefTests.testBeta" in joined
        # Never a third worker start on the same commit and merge-base.
        r3, _, failed3, done3 = orchestrate._prepare_verified_turn(row, "ws", "ws", "#7", {})
        assert done3 is None and failed3 == ["test-ios"] and spawn.call_count == 2
        # A new commit starts fresh, and a passing retry clears the retry state.
        (repo / "ios" / "App.swift").write_text("// change 2\n")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "ios 2"], check=True)
        sha2 = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        row2 = {**row, "mr": {**row["mr"], "sha": sha2}}
        job2 = orchestrate._prebake_job(row2, tryout.make_plan(repo))
        assert orchestrate._prepare_verified_turn(row2, "ws", "ws", "#7", {})[3] == ["left ws: tryout running"]
        assert spawn.call_count == 3
        runs.extend([
            {"ok": False, "sha": sha2, "revision_verified": True, "runner": "local+studio",
             "gates": [{"name": "test-ios", "ok": False, "rc": 1, "test_failed": True, "failed_tests": ["BoardTests/testFlake"]}]},
            {"ok": True, "sha": sha2, "revision_verified": True, "runner": "mini",
             "gates": [{"name": "test-ios", "ok": True, "rc": 0}]},
        ])
        with mock.patch.object(orchestrate, "TICK_LOCK_FD", None):
            orchestrate._run_prebake(job2)
        assert orchestrate._prepare_verified_turn(row2, "ws", "ws", "#7", {})[3] == ["left ws: tryout running"]
        assert spawn.call_count == 4
        with mock.patch.object(orchestrate, "TICK_LOCK_FD", None):
            orchestrate._run_prebake(job2)
        r_ok, _, failed_ok, done_ok = orchestrate._prepare_verified_turn(row2, "ws", "ws", "#7", {})
        assert done_ok is None and not failed_ok and r_ok["_tryout_prebake"]["ok"] is True
        assert not orchestrate._prebake_retry_path(str(repo)).exists()
        assert orchestrate._ios_runner_host({"runner": "a->b"}) == "b"


def _ios_evidence(*gates, **bundle):
    return {"bundle": {"ok": all(g.get("ok") for g in gates), "runner": "studio", "gates": list(gates), **bundle}, "plan": {}}


@pytest.mark.parametrize(("second", "failed", "says"), [
    # it passed the retry: only what the retry itself failed goes to the builder, and a busy desktop stays a wait
    (_ios_evidence({"name": "test-ios", "ok": True}, {"name": "test-ui", "ok": False, "rc": 1, "test_failed": True, "detail": "ui broke"}), ["test-ui"], "ui broke"),
    (_ios_evidence({"name": "test-ios", "ok": True}, ok=False, telemetry={"gui_busy": True}), [], ""),
    # the retry never judged it: the first failure still goes to the builder
    (None, ["test-ios"], "BoardTests/testAlpha; run 2: no result"),
    (_ios_evidence(ok=False, telemetry={"gui_busy": True}), ["test-ios"], "BoardTests/testAlpha; run 2: no result"),
])
def test_prebake_ios_retry_that_passes_or_says_nothing(gl_home, tmp_path, monkeypatch, second, failed, says):
    from orch import planner

    job = {"path": str(tmp_path), "mr": {"sha": "a" * 40}, "base_sha": "b" * 40, "_fs_generation": "g1"}
    first = _ios_evidence({"name": "lint", "ok": True},
                          {"name": "test-ios", "ok": False, "rc": 1, "test_failed": True, "failed_tests": ["BoardTests/testAlpha"]})
    result = orchestrate._prebake_path(tmp_path).with_suffix(".json")

    def finish(evidence, job=job):
        result.write_text(json.dumps({"job": job, "ts": time.time(), "evidence": evidence}))
        return orchestrate._queue_prebake(job)

    monkeypatch.setattr(orchestrate.fullsend, "wake", lambda *_a, **_k: None)
    with mock.patch.object(orchestrate, "_start_worker") as spawn:
        assert orchestrate._queue_prebake(job) == {"pending": True}
        assert finish(first) == {"pending": True} and spawn.call_count == 2
        got = finish(second)
        gates = planner.failed_tryout_gates(got["bundle"]["gates"])
        assert [g["name"] for g in gates] == failed and says in "".join(g["detail"] for g in gates)
        assert spawn.call_count == 2 and not got["bundle"]["ok"]
        if failed == ["test-ios"]:  # judged: no third run on this commit and merge-base, until Full send starts over
            assert orchestrate._queue_prebake(job) == got and spawn.call_count == 2
            assert orchestrate._queue_prebake({**job, "_fs_generation": "g2"}) == {"pending": True} and spawn.call_count == 3
        else:
            assert not orchestrate._prebake_retry_path(tmp_path).exists()


def test_prebake_retry_invalidates_on_retarget_goal_or_title_at_same_merge_base(gl_home, git_repo, monkeypatch):
    import diag
    import tryout

    repo = git_repo()
    git = ["git", "-C", str(repo)]
    (repo / ".greenlight-tryout.json").write_text("{}")
    (repo / "Makefile").write_text("lint:\n\ttrue\ntest-ios:\n\ttrue\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    merge_base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", merge_base], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/release", merge_base], check=True)
    (repo / "ios").mkdir()
    (repo / "ios" / "App.swift").write_text("// change\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "ios"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    row = {"path": str(repo), "id": "ws", "project": "owner/repo", "goal": "fix ios",
           "mr": {"iid": 7, "sha": sha, "source_branch": "feat", "target_branch": "main", "title": "Fix iOS"}}
    main_job = orchestrate._prebake_job(row, tryout.make_plan(repo, base="origin/main"))
    release_row = {**row, "mr": {**row["mr"], "target_branch": "release"}}
    release_job = orchestrate._prebake_job(release_row, tryout.make_plan(repo, base="origin/release"))
    assert main_job["base_sha"] == release_job["base_sha"] == merge_base
    first = _ios_evidence({"name": "test-ios", "ok": False, "rc": 1, "test_failed": True,
                           "failed_tests": ["BoardTests/testAlpha"]})
    second = _ios_evidence({"name": "test-ios", "ok": False, "rc": 1, "test_failed": True,
                            "failed_tests": ["BoardTests/testBeta"]}, runner="mini")
    result = orchestrate._prebake_path(repo).with_suffix(".json")
    events: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(diag, "event", lambda *a, **kw: events.append((a, kw)))
    monkeypatch.setattr(orchestrate.fullsend, "wake", lambda *_a, **_k: None)

    def finish(job, evidence):
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(json.dumps({"job": job, "ts": time.time(), "evidence": evidence}))
        return orchestrate._queue_prebake(job)

    with mock.patch.object(orchestrate, "_start_worker") as spawn:
        # First failure on main: retargeting before the retry finishes voids main's first evidence.
        assert finish(main_job, first) == {"pending": True} and spawn.call_count == 1
        assert orchestrate._load_prebake_retry(main_job)["avoid_host"] == "studio"
        assert orchestrate._load_prebake_retry(release_job) == {}
        assert orchestrate._queue_prebake(release_job) == {"pending": True} and spawn.call_count == 2
        assert not orchestrate._prebake_retry_path(repo).exists()
        assert any(a == ("prebake",) and kw.get("did") == "voided" and kw.get("reason") == "target_changed" for a, kw in events)

        # Fail twice on main to store final evidence, then advance origin/main with an unrelated commit.
        assert finish(main_job, first) == {"pending": True} and spawn.call_count == 3
        final = finish(main_job, second)
        assert not final["bundle"]["ok"] and spawn.call_count == 3
        blob = subprocess.check_output([*git, "hash-object", "-w", "--stdin"], input="moved\n", text=True).strip()
        tree = subprocess.check_output([*git, "mktree"], input=f"100644 blob {blob}\tother.txt\n", text=True).strip()
        new_tip = subprocess.check_output([*git, "commit-tree", tree, "-p", merge_base, "-m", "main moved"], text=True).strip()
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", new_tip], check=True)
        moved_main_job = orchestrate._prebake_job(row, tryout.make_plan(repo, base="origin/main"))
        assert moved_main_job == main_job
        assert orchestrate._queue_prebake(moved_main_job) == final and spawn.call_count == 3

        # Retarget to release at the same merge-base, or change only goal or title: never reuse main's final failure.
        for mutated, expected_reason in (
            (release_job, "target_changed"),
            ({**main_job, "goal": "new goal"}, "inputs_changed"),
            ({**main_job, "mr": {**main_job["mr"], "title": "Renamed"}}, "inputs_changed"),
        ):
            if not orchestrate._prebake_retry_path(repo).exists():
                assert finish(main_job, first) == {"pending": True}
                assert finish(main_job, second) == final
            events.clear()
            before = spawn.call_count
            assert orchestrate._queue_prebake(mutated) == {"pending": True}
            assert spawn.call_count == before + 1
            assert not orchestrate._prebake_retry_path(repo).exists()
            assert any(a == ("prebake",) and kw.get("did") == "voided" and kw.get("reason") == expected_reason for a, kw in events)


def test_prebake_real_worker_releases_tick_and_wakes(gl_home, git_repo, monkeypatch):
    repo = git_repo()
    git = ["git", "-C", str(repo)]
    barrier = gl_home / "continue"
    (repo / "Makefile").write_text(f'lint:\n\t@i=0; while [ "$$i" -lt 200 ]; do test -f "{barrier}" && exit 0; sleep 0.1; i=$$((i+1)); done; exit 1\n')
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "targets"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    (repo / "example.md").write_text("docs\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "docs"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    row = {"path": str(repo), "id": "ws", "project": "owner/repo", "mr": {"sha": sha, "target_branch": "main"}}
    (gl_home / "automations.json").write_text(json.dumps({"tick": {"kind": "orchestrator", "enabled": True, "schedule": "*/30 * * * *"}}))
    with (gl_home / "orchestrate.lock").open("w") as tick_lock:
        fcntl.flock(tick_lock, fcntl.LOCK_EX)
        monkeypatch.setattr(orchestrate, "TICK_LOCK_FD", tick_lock.fileno())
        assert orchestrate.prebake_tryout(row) == {"pending": True}
    with (gl_home / "orchestrate.lock").open("w") as tick_lock:
        fcntl.flock(tick_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert orchestrate.prebake_tryout(row) == {"pending": True}
        barrier.touch()
        deadline = time.monotonic() + 20
        while not microtick.entries() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert microtick.entries()[0]["reasons"] == {"verify": 1}
        result = orchestrate.prebake_tryout(row)
        assert result["pure_docs"] and result["bundle"]["revision_verified"] and result["bundle"]["sha"] == sha


def test_prebake_killed_worker_releases_lock_while_gate_lives(gl_home, git_repo, monkeypatch):
    import contextlib
    import signal

    repo = git_repo()
    git = ["git", "-C", str(repo)]
    child_pid_file = gl_home / "child.pid"
    (repo / "Makefile").write_text(
        f'lint:\n\t@python3 -c \'import os, time; '
        f'p = os.fork(); '
        f'(open("{child_pid_file}", "w").write(str(os.getpid())), time.sleep(30)) if p == 0 else time.sleep(30)\'\n'
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "targets"], check=True)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    (repo / "example.md").write_text("docs\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "docs"], check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    row = {"path": str(repo), "id": "ws", "project": "owner/repo", "mr": {"sha": sha, "target_branch": "main"}}

    worker_pid: int | None = None
    real_popen = subprocess.Popen

    def capture_popen(*a, **kw):
        nonlocal worker_pid
        proc = real_popen(*a, **kw)
        worker_pid = proc.pid
        return proc

    monkeypatch.setattr(orchestrate.subprocess, "Popen", capture_popen)
    child_pid: int | None = None
    try:
        with (gl_home / "orchestrate.lock").open("w") as tick_lock:
            fcntl.flock(tick_lock, fcntl.LOCK_EX)
            monkeypatch.setattr(orchestrate, "TICK_LOCK_FD", tick_lock.fileno())
            assert orchestrate.prebake_tryout(row) == {"pending": True}
        assert worker_pid is not None
        deadline = time.monotonic() + 15
        while not (child_pid_file.exists() and child_pid_file.read_text().strip().isdigit()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid_file.exists() and child_pid_file.read_text().strip().isdigit(), "gate child did not start"
        child_pid = int(child_pid_file.read_text().strip())
        # Kill only the prebake worker; leave the orphaned gate child alive.
        os.kill(worker_pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        lock_path = orchestrate._prebake_path(str(repo))
        acquired = False
        while time.monotonic() < deadline:
            with lock_path.open("r+") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    time.sleep(0.05)
        assert acquired, "prebake workspace lock stayed held after worker died"
        # Confirm the orphaned gate child is still alive while the lock was acquired.
        os.kill(child_pid, 0)
    finally:
        if child_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(child_pid, signal.SIGKILL)
        if worker_pid is not None:
            with contextlib.suppress(OSError):
                os.killpg(worker_pid, signal.SIGKILL)

    # Verify the update-base worker also moves its lock off stdin onto a close-on-exec fd.
    upd_lock = orchestrate._prebake_path(str(repo)).with_suffix(".update")
    upd_lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    upd_job = {"generation": "gone", "head": sha, "target": sha, "card": "ws", "identity": "id"}
    with upd_lock.open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        json.dump(upd_job, fh)
        fh.seek(0)
        proc = subprocess.Popen([sys.executable, str(orchestrate.HERE / "orchestrate.py"), "update-base"],
                                cwd=str(repo), stdin=fh, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    assert proc.wait(timeout=15) == 0
    with upd_lock.open("r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_job_completion_wakes_same_generation_once_even_when_event_lost(gl_home, tmp_path, monkeypatch):
    import guardrails
    path = _ws(tmp_path)
    _scan(gl_home, {"id": "ws", "path": path, "next": {"owner": "working"}})
    gen = fullsend.set_member(path, "ws", "ws", True)[0]["generation"]
    job = {"generation": gen, "path": path, "waits": [1234]}
    guardrails._save_watch({"ws": {"job": job}})
    kill = mock.Mock()
    monkeypatch.setattr(os, "kill", kill)
    microtick.poll({path: {"working"}})
    assert not microtick.entries()
    job["waits"] = [1234, 1235]
    guardrails._save_watch({"ws": {"job": job}})
    kill.side_effect = [PermissionError, ProcessLookupError]
    microtick.poll({path: {"working"}})
    microtick._wake_finished_jobs()
    assert kill.call_count == 3
    guardrails._save_watch({})
    microtick._wake_finished_jobs()
    assert not (microtick.qdir() / ".jobs.json").exists()
    queued, = microtick.entries()
    assert queued["generation"] == gen and queued["reasons"] == {"job_done": 1}
    assert queued["due"] == queued["first"]
    fullsend.set_member(path, "ws", "ws", False)
    runner = mock.Mock()
    microtick.run_due(runner=runner)
    assert not runner.called


def test_targeted_prune_needs_current_forge_and_handoff(gl_home, tmp_path, monkeypatch):
    path = _ws(tmp_path)
    closed = {"path": path, "id": "ws", "branch": "branch", "mr": {"state": "closed", "iid": 1131}}
    fullsend.set_member(path, "ws", "ws", True, wid="ws", branch="branch")
    first = fullsend.members()
    assert not fullsend.prune([], targeted=first)
    assert not fullsend.prune([closed | {"_stale_forge": True}], targeted=first)
    assert not fullsend.prune([closed | {"mr": None}], targeted=first)
    fullsend.set_member(path, "ws", "ws", False)
    fullsend.set_member(path, "ws", "ws", True, wid="ws", branch="branch")
    assert not fullsend.prune([closed], targeted=first)
    for flag in ("_mr_inconclusive", "rebase"):
        assert not fullsend.prune([closed | {flag: True}], targeted=fullsend.members())
    _scan(gl_home, closed | {"name": "ws"})
    monkeypatch.setattr(orchestrate, "phase_auth", list)
    monkeypatch.setattr(orchestrate, "script", lambda *a: (0, ""))
    rows, _ = orchestrate._scan_tick({"phases": {}}, path, fullsend.generation(closed))
    assert not fullsend.members() and "_fs_generation" not in rows[0]


def test_job_detection_failure_still_drains_queue(gl_home, tmp_path, monkeypatch):
    import guardrails
    path = _ws(tmp_path)
    claimed = microtick.enqueue(path, "job_done", now=10, immediate=True)
    monkeypatch.setattr(guardrails, "_load_watch", mock.Mock(side_effect=OSError))
    monkeypatch.setattr(microtick.time, "time", lambda: 13)
    monkeypatch.setattr(microtick, "run_tick", mock.Mock(return_value=0))
    with mock.patch.object(microtick.diag, "event") as event:
        microtick.watch(once=True)
    assert claimed["job_done_at"] == 10 and not microtick.entries()[0]["pending"]
    assert any(call.kwargs.get("wait_secs") == 3 for call in event.call_args_list)
