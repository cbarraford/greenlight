"""Regression tests for agy inter-turn flicker, session attribution, duplicate launch guards, and stuck-stage suppression."""
import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement
import ade_common
import dash
import dashboard_rows
import ws_state


def _fake_git_info(path):
    return {
        "path": path,
        "branch": "refs/heads/feat/agy-fix",
        "isMainWorktree": False,
        "repoId": "/w/repo",
        "repo": "repo",
        "projectId": "git:github.com/acme/repo",
    }


def test_agy_inter_turn_flicker_holds_working_until_grace_expires(tmp_path):
    """A recently working agy pane stays 'working' with runStartedAt intact across a brief empty `>` frame,
    does not bump `active` while settling, and cleanly flips to 'done' once RUN_IDLE_GRACE_MS elapses."""
    run_file = tmp_path / "run-starts.json"
    now = [1_700_000_000.0]
    rule = "─" * 50
    bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main)"
    working_tail = "\n".join(["⠋ Working (5s · esc to cancel)", rule, ">", rule, bar])
    quiet_tail = "\n".join(["Interim step finished.", rule, ">", rule, bar])
    rate_limit_tail = "\n".join(["You've hit your usage limit", rule, ">", rule, bar])
    pane = {"title": "◈ agy", "at": "1700000000", "tail": working_tail}

    def fake_tmux(*args):
        if args[:2] == ("list-panes", "-a"):
            return "\t".join(["%7", "mc-agy", "/w/widgets", pane["title"], pane["at"], "agy", "1700000000", "4242"]) + "\n"
        if args[0] == "capture-pane":
            return pane["tail"]
        return ""

    def agent():
        return ade_basement.worktrees()[0]["agents"][0]

    with (
        mock.patch.object(ade_basement, "STARTS", tmp_path / "work-starts.json"),
        mock.patch.object(ade_basement, "RUN_STARTS", run_file),
        mock.patch.object(ade_basement, "REPOS", tmp_path / "repos.json"),
        mock.patch("ade_common.GOALS", tmp_path / "goals.json"),
        mock.patch("importers.first_run"),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(ade_basement, "git", return_value="worktree /w/widgets\n"),
        mock.patch.object(ade_basement, "git_info", side_effect=_fake_git_info),
        mock.patch.object(ade_basement.external, "by_worktree_safe", return_value={}),
        mock.patch.object(ade_basement, "_note_live", return_value={}),
        mock.patch.object(ade_basement.time, "time", side_effect=lambda: now[0]),
    ):
        # 1. Actively working at T0
        ag = agent()
        assert ag["state"] == "working"
        assert ag["runStartedAt"] == 1_700_000_000_000
        assert not ag.get("settling")

        # 2. Brief empty `>` frame at T0 + 10s -> held in "working" with settling=True and original runStartedAt
        now[0] = 1_700_000_010.0
        pane.update(at="1700000010", tail=quiet_tail)
        ag = agent()
        assert ag["state"] == "working"
        assert ag["settling"] is True
        assert ag["runStartedAt"] == 1_700_000_000_000
        # active timestamp must NOT have been bumped to T0+10s
        persisted = json.loads(run_file.read_text())["mc-agy:%7"]
        assert persisted["active"] == 1_700_000_000_000

        # pane_states() also keeps it working during grace
        states = ade_basement.pane_states(listing=[{
            "handle": "%7", "session": "mc-agy", "cwd": "/w/widgets",
            "title": "◈ agy", "at": "1700000010", "cmd": "agy", "created": "1700000000", "pid": "4242",
        }])
        assert states["mc-agy"]["state"] == "working"

        # 3. Hard stop (rate_limited) is NEVER masked by settling grace
        now[0] = 1_700_000_015.0
        pane.update(at="1700000015", tail=rate_limit_tail)
        ag = agent()
        assert ag["state"] == "done"

        # 4. Back to quiet frame past RUN_IDLE_GRACE_MS (T0 + 35s) -> cleanly transitions to "done"
        now[0] = 1_700_000_035.0
        pane.update(at="1700000035", tail=quiet_tail)
        ag = agent()
        assert ag["state"] == "done"
        assert ag["runStartedAt"] is None
        assert json.loads(run_file.read_text()) == {}


def test_agy_session_attribution_does_not_leak_active_pane_said(tmp_path, monkeypatch):
    """A second idle agy pane in the same worktree must not inherit an active sibling pane's `said` summary."""
    agy_home = tmp_path / "agy"
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setenv("AGY_HOME", str(agy_home))

    # Create two agy transcripts for the same worktree: sid-active (newer) and sid-idle (older)
    for sid, text, mtime in (
        ("sid-idle", "Idle pane own summary", 1_700_000_100),
        ("sid-active", "Active pane in-progress summary", 1_700_000_200),
    ):
        log = agy_home / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": text}) + "\n")
        os.utime(log, (mtime, mtime))

    db_path = agy_home / "conversation_summaries.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT)")
        uri = wt.resolve().as_uri()
        conn.execute("INSERT INTO conversation_summaries VALUES (?, ?)", ("sid-idle", json.dumps([uri])))
        conn.execute("INSERT INTO conversation_summaries VALUES (?, ?)", ("sid-active", json.dumps([uri])))

    # Direct session_id lookup returns only that session's reply
    assert ade_common.agy_turn(str(wt), session_id="sid-idle") == "Idle pane own summary"
    assert ade_common.agy_turn(str(wt), session_id="sid-active") == "Active pane in-progress summary"
    # exclude_sids skips the active session's transcript
    assert ade_common.agy_turn(str(wt), exclude_sids={"sid-active"}) == "Idle pane own summary"

    # Case A: active pane has known sessionId, idle sibling does NOT -> idle sibling excludes active pane's sid
    row_a = {
        "path": str(wt),
        "agents": [
            {"agentType": "agy", "state": "working", "sessionId": "sid-active", "createdAt": 1_700_000_050_000},
            {"agentType": "agy", "state": "done", "createdAt": 1_700_000_050_000},
        ],
    }
    ade_basement._attach_agy_said(row_a)
    assert row_a["agents"][1].get("said") == "Idle pane own summary"

    # Case B: active pane has NO sessionId, idle sibling has NO sessionId -> idle sibling does NOT steal active pane's said
    row_b = {
        "path": str(wt),
        "agents": [
            {"agentType": "agy", "state": "working", "createdAt": 1_700_000_050_000},
            {"agentType": "agy", "state": "done", "createdAt": 1_700_000_050_000},
        ],
    }
    ade_basement._attach_agy_said(row_b)
    assert "said" not in row_b["agents"][1]


def test_prepare_run_rejects_sibling_active_or_settling_pane(tmp_path, monkeypatch):
    """dash._prepare_run() rejects launching when ANY pane in the worktree is working, waiting, or settling."""
    monkeypatch.setattr(ade_basement, "RUN_STARTS", tmp_path / "run-starts.json")
    now_ms = 1_700_000_020_000
    monkeypatch.setattr(dash.time, "time", lambda: now_ms / 1000.0)

    def _live(agents, primary):
        w = {"worktreeId": "/w/wt1", "displayName": "wt1", "path": "/w/wt1", "branch": "feat/x", "agents": agents}
        return {"/w/wt1": (w, primary)}

    # 1. Primary reported done, but sibling pane is working -> rejected
    done_ag = {"state": "done", "agentType": "agy", "session": "mc-1", "handle": "%1"}
    working_sibling = {"state": "working", "agentType": "agy", "session": "mc-2", "handle": "%2"}
    monkeypatch.setattr(dash, "live_agents", lambda: _live([done_ag, working_sibling], done_ag))
    res = dash._prepare_run("wt1", "Fix CI", "/w/wt1", "ci", False, False)
    assert "error" in res and "still working" in res["error"]

    # 2. Sibling pane is waiting -> rejected
    waiting_sibling = {"state": "waiting", "agentType": "claude", "session": "mc-2", "handle": "%2"}
    monkeypatch.setattr(dash, "live_agents", lambda: _live([done_ag, waiting_sibling], done_ag))
    res = dash._prepare_run("wt1", "Fix CI", "/w/wt1", "ci", False, False)
    assert "error" in res and "waiting on an answer" in res["error"]

    # 3. Pane just finished and is within post-activity settle grace (recentActiveAt) -> rejected
    settling_ag = {"state": "done", "agentType": "agy", "session": "mc-1", "handle": "%1", "recentActiveAt": now_ms - 5_000}
    monkeypatch.setattr(dash, "live_agents", lambda: _live([settling_ag], settling_ag))
    res = dash._prepare_run("wt1", "Fix CI", "/w/wt1", "ci", False, False)
    assert "error" in res and "settling" in res["error"]

    # 4. Settle grace detected via run-starts.json even without recentActiveAt on the agent dict -> rejected
    (tmp_path / "run-starts.json").write_text(json.dumps({
        "mc-1:%1": {"start": now_ms - 20_000, "active": now_ms - 10_000, "state": "done"},
    }))
    monkeypatch.setattr(dash, "live_agents", lambda: _live([done_ag], done_ag))
    res = dash._prepare_run("wt1", "Fix CI", "/w/wt1", "ci", False, False)
    assert "error" in res and "settling" in res["error"]


def test_stage_attempts_never_stuck_while_sibling_working_and_ignores_concurrent_abort(tmp_path, monkeypatch):
    """stage_attempts() never marks a stage stuck while a sibling pane is working and skips concurrent-launch self-aborts."""
    monkeypatch.setattr(ws_state, "STATE", tmp_path)
    monkeypatch.setattr(ws_state, "DIR", tmp_path / "state")
    ws_state.clear_caches()

    row_idle = {
        "name": "wt1",
        "path": str(tmp_path / "wt1"),
        "next": {"step": "ci_green", "owner": "agent", "action": "fix CI"},
        "agent": {"state": "done", "type": "agy", "last": ""},
        "mr": {"iid": 42, "sha": "sha1"},
    }
    c = ws_state.record_attempt("wt1", step="ci_green", sig="ci_green@sha1", agent="agy", source="center", kind="ci", sha="sha1", mr_iid=42)
    c = ws_state.record_attempt("wt1", step="ci_green", sig="ci_green@sha1", agent="agy", source="center", kind="ci", sha="sha1", mr_iid=42)

    # With a sibling pane actively working in the worktree -> never stuck!
    att_sibling = ws_state.stage_attempts(
        c, row_idle,
        live_agents=[{"state": "done", "agentType": "agy"}, {"state": "working", "agentType": "agy"}],
    )
    assert att_sibling is not None
    assert att_sibling["stuck"] is False

    # With a concurrent-launch self-abort message on the newest dispatch while the original pane is still working -> None
    row_abort = {
        **row_idle,
        "agent": {"state": "done", "type": "agy", "last": "Another agent session is already running in this worktree; aborting."},
    }
    att_abort = ws_state.stage_attempts(
        c, row_abort,
        live_agents=[{"state": "done", "agentType": "agy"}, {"state": "working", "agentType": "agy"}],
    )
    assert att_abort is None

    # Explicit concurrent_abort flag on a dispatch is also never counted as a failed attempt
    c_flag = ws_state.blank("wt2")
    c_flag["dispatches"] = [
        {"ts": 100, "agent": "agy", "step": "ci_green", "sig": "ci_green@sha1", "sha": "sha1", "mr_iid": 42, "concurrent_abort": True},
    ]
    assert ws_state.stage_attempts(c_flag, row_idle) is None


def test_dashboard_rows_propagates_sibling_active_pane_state():
    """update_agent() marks any_active / active_panes and keeps state='working' when a live sibling pane is active."""
    row = {
        "name": "wt1",
        "next": {"step": "ci_green", "owner": "agent", "action": "fix CI"},
        "agent": {"state": "done", "type": "agy", "last": ""},
    }
    w = {
        "path": "/w/wt1",
        "lastOutputAt": 1_700_000_000_000,
        "agents": [
            {"state": "done", "agentType": "agy"},
            {"state": "working", "agentType": "agy", "settling": True},
        ],
    }
    dashboard_rows.update_agent(row, w, w["agents"][0], 1_700_000_005_000, full=False)
    assert row["agent"]["state"] == "working"
    assert row["agent"]["any_active"] is True
    assert row["agent"]["active_panes"] == 1
    assert row["agent"]["settling"] is True
    assert dashboard_rows.advice(row, attempts={"stuck": True, "reason": "Tried 1× · 1 uncommitted file"}) == ""
