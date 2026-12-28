"""Unit tests for performance optimization caches, fast paths, and term_bridge turn RPC."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


def test_git_upstream_sha_caches_and_invalidates(tmp_path: Path) -> None:
    import dash

    dash._UPSTREAM_SHA_CACHE.clear()
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)

    sha1 = dash._git_upstream_sha(str(repo))
    assert sha1 and len(sha1) == 40

    # Second call with unchanged refs must hit cache without calling subprocess.run.
    with mock.patch.object(dash.subprocess, "run", side_effect=AssertionError("expected cache hit")):
        assert dash._git_upstream_sha(str(repo)) == sha1

    # Pushing a new commit updates the loose upstream ref and invalidates the cache.
    (repo / "a.txt").write_text("two\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-am", "second"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push"], check=True, capture_output=True)
    sha2 = dash._git_upstream_sha(str(repo))
    assert sha2 and sha2 != sha1

    # Missing repo returns None cleanly.
    assert dash._git_upstream_sha(str(tmp_path / "missing")) is None


def test_waiting_term_fast_native_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ade_basement
    import dash

    ws_dir = tmp_path / "ws-a"
    ws_dir.mkdir()
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(json.dumps({"rows": [{"id": "wt-1", "name": "ws-a", "path": str(ws_dir)}]}))

    fake_wt = {"worktreeId": str(ws_dir), "path": str(ws_dir), "displayName": "ws-a", "agents": [{"state": "waiting", "paneKey": "t:1"}]}
    fake_terms = [{"worktreeId": str(ws_dir), "tabId": "t", "leafId": "1", "handle": "h1", "lastOutputAt": 10}]
    monkeypatch.setattr(ade_basement, "scan_worktrees", lambda p: ([fake_wt], fake_terms))

    fast = dash._waiting_term_fast_native("ws-a", None)
    assert fast is not None
    w, ag, terms = fast
    assert w["displayName"] == "ws-a"
    assert ag["state"] == "waiting"
    assert terms == fake_terms

    # Unknown workspace returns None so caller falls back to full scan.
    assert dash._waiting_term_fast_native("ws-missing", None) is None


def test_waiting_term_refuses_a_name_two_workspaces_share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ade_basement
    import dash

    rows = [{"name": "fix", "path": str(tmp_path / d), "id": str(tmp_path / d)} for d in ("api", "web", "gone")]
    for r in rows[:2]:
        Path(r["path"]).mkdir()
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(json.dumps({"rows": rows}))
    monkeypatch.setattr(ade_basement, "scan_worktrees", lambda p: ([{"worktreeId": p, "path": p, "agents": []}], []))
    assert "more than one workspace here is named fix" in str(dash.waiting_term("fix"))
    assert dash.waiting_term("fix", wid=rows[1]["id"]) == "its agent isn't waiting on you any more"  # an id says which
    Path(rows[0]["path"]).rmdir()
    assert dash.waiting_term("fix") == "its agent isn't waiting on you any more"  # one was removed: the name is the other's


def test_codex_day_entries_caches_quiescent_past_day(tmp_path: Path) -> None:
    import agent_sessions

    agent_sessions._CODEX_DAY_CACHE.clear()
    now = time.time()
    old = now - 86400 * 5
    day_dir = tmp_path / "2026" / "11" / "10"
    day_dir.mkdir(parents=True)
    f = day_dir / "rollout-2026-11-10T10-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    f.write_text('{"type":"session_meta","payload":{"id":"s1","cwd":"/tmp/ws"}}\n')
    os.utime(f, (old, old))
    os.utime(day_dir, (old, old))

    rows1 = agent_sessions._codex_day_entries(day_dir, False, now)
    assert len(rows1) == 1

    # Second call within TTL must hit cache without os.scandir.
    with mock.patch.object(agent_sessions.os, "scandir", side_effect=AssertionError("expected cache hit")):
        rows2 = agent_sessions._codex_day_entries(day_dir, False, now + 10.0)
    assert rows2 == rows1

    # Missing directory clears cache and returns [].
    assert agent_sessions._codex_day_entries(tmp_path / "nope", False, now) == []


def test_term_bridge_turn_op_sync_and_bg(monkeypatch: pytest.MonkeyPatch) -> None:
    import dash
    import term_bridge

    sent: list[dict] = []
    bridge = term_bridge.TermBridge(in_fd=0, out_fd=1)
    bridge.send = sent.append  # type: ignore[method-assign]
    monkeypatch.setattr(dash, "turn", lambda session: {"state": "done", "prob": 0.9})

    # Invalid session replies immediately with invalid_session so callbacks never leak.
    bridge._handle_message({"op": "turn", "id": "t-1", "session": "bad session!"})
    assert sent[-1] == {"e": "turn", "id": "t-1", "result": {"error": "invalid_session"}}

    # Sync path (no _bg_thread).
    bridge._handle_message({"op": "turn", "id": "t-2", "session": "mc-abc123"})
    assert sent[-1] == {"e": "turn", "id": "t-2", "result": {"session": "mc-abc123", "state": "done", "prob": 0.9}}

    # Background worker path.
    bridge._start_bg()
    try:
        bridge._handle_message({"op": "turn", "id": "t-3", "session": "mc-abc123"})
        res = bridge._bg_results.get(timeout=5.0)
        assert res == {"e": "turn", "id": "t-3", "result": {"session": "mc-abc123", "state": "done", "prob": 0.9}}
    finally:
        bridge._bg_jobs.put(None)
        if bridge._bg_thread is not None:
            bridge._bg_thread.join(timeout=2.0)
        for fd in (bridge._bg_wake_r, bridge._bg_wake_w):
            if fd is not None:
                os.close(fd)


def test_decisions_load_outcome_context_skips_old_rotated_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import decisions

    monkeypatch.setattr(decisions, "STATE", tmp_path)
    (tmp_path / "diag").mkdir()
    now = time.time()
    min_t0 = now - 3600
    (tmp_path / "log.jsonl").write_text("")
    (tmp_path / "diag" / "events.jsonl").write_text(json.dumps({"ts": now - 10, "kind": "step_move", "ws_h": "w1"}) + "\n")
    old_rot = tmp_path / "diag" / "events.jsonl.1"
    old_rot.write_text("not-json-would-fail-if-read\n")
    os.utime(old_rot, (now - 86400 * 2, now - 86400 * 2))

    ctx = decisions._load_outcome_context([], min_t0, now)
    assert "w1" in ctx["events"]
