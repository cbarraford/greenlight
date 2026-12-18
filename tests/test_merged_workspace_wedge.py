"""Tests for merged-workspace prevention and recovery fixes."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("GREENLIGHT_HOME", tempfile.mkdtemp(prefix="gl-merged-wedge-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade  # noqa: E402
import ade_basement  # noqa: E402
import agent_hook  # noqa: E402
import asks  # noqa: E402
import audit  # noqa: E402
import cleanup  # noqa: E402
import dash  # noqa: E402
import fullsend  # noqa: E402
import greenlight  # noqa: E402
import orchestrate  # noqa: E402


def test_audit_preflight_push_rejects_closed_refs(monkeypatch):
    row = {"project": "org/repo", "forge": "github", "branch": "feat", "goal": "fix bug"}
    mr = {"iid": 42, "sha": "aaa111", "target_branch": "main", "source_branch": "feat"}
    closed_refs = audit._ForgeRefs("aaa111", "main", "bbb222", closed=True)
    monkeypatch.setattr(audit, "git", lambda _p, *args: "" if args[0] == "status" else "aaa111" if args[1] == "HEAD" else "bbb222")
    monkeypatch.setattr(audit, "forge_refs", lambda *_a: closed_refs)
    with pytest.raises(RuntimeError, match="already merged or closed"):
        audit._preflight_push_gate("/tmp/wt", row, mr)


def test_audit_post_context_rejects_closed_refs(monkeypatch):
    row = {"project": "org/repo", "forge": "github", "mr": {"iid": 42, "sha": "aaa111", "target_branch": "main"}}
    closed_refs = audit._ForgeRefs("aaa111", "main", "bbb222", closed=True)
    monkeypatch.setattr(audit, "row_for", lambda _p: row)
    monkeypatch.setattr(audit, "forge_refs", lambda *_a: closed_refs)
    with pytest.raises(RuntimeError, match="already merged or closed"):
        audit._load_post_context("/tmp/wt", [{"body": "hi"}], "review")


def test_audit_cmd_review_skips_when_mr_merged(monkeypatch, capsys):
    row = {"project": "org/repo", "forge": "github", "branch": "feat", "mr": {"iid": 42, "ref": "#42", "state": "merged"}}
    monkeypatch.setattr(audit, "row_for", lambda _p: row)
    monkeypatch.setattr(audit, "git", lambda _p, *_a: "feat")
    rc = audit._cmd_review("/tmp/wt", "main", det_only=True)
    assert rc == 4
    assert "already merged" in capsys.readouterr().out


def test_fullsend_integrate_rejects_closed_refs(monkeypatch):
    row = {
        "project": "org/repo", "forge": "github", "card": "c1",
        "mr": {"iid": 42, "sha": "aaa111", "target_branch": "main", "source_branch": "feat", "conflicts": True},
    }
    closed_refs = audit._ForgeRefs("aaa111", "main", "bbb222", closed=True)
    monkeypatch.setattr(audit, "row_for", lambda _p: row)
    monkeypatch.setattr(audit, "unread_row", lambda _r: False)
    monkeypatch.setattr(audit, "source_is_origin", lambda *_a: True)
    monkeypatch.setattr(audit, "forge_refs", lambda *_a: closed_refs)
    monkeypatch.setattr(fullsend, "generation", lambda _r: "g1")
    monkeypatch.setattr(fullsend, "conflict_history", lambda *_a: {"attempts": 3})
    monkeypatch.setattr(fullsend, "conflict_target", lambda _r: "bbb222")
    monkeypatch.setattr(fullsend, "_integration_method", lambda _r: "merge")
    monkeypatch.setattr(orchestrate, "may_push", lambda _r: True)
    with pytest.raises(ValueError, match="Source or target changed"):
        fullsend.integrate(expected="g1", head="aaa111")


def test_stop_merged_agents_handles_merged_now_and_force_attached(monkeypatch):
    sent = []
    monkeypatch.setattr(ade, "is_native", lambda: True)
    monkeypatch.setattr(greenlight, "is_local", lambda _r: True)
    monkeypatch.setattr(orchestrate, "log", lambda _e: None)

    def fake_tmux(*args):
        if args[0] == "display-message":
            return "mc-12345678\t1"  # attached session
        sent.append(args)
        return ""

    monkeypatch.setattr(ade_basement, "tmux", fake_tmux)
    row = {
        "name": "ws1",
        "_merged_now": True,
        "mr": {"state": "opened", "ref": "#741"},
        "agent": {"state": "working", "type": "agy", "pane_key": "basement:%9"},
    }
    assert orchestrate._stop_merged_agents([row], force_attached=False) == []
    assert orchestrate._stop_merged_agents([row], force_attached=True) == ["ws1"]
    assert ("send-keys", "-t", "%9", "Escape") in sent
    assert ("send-keys", "-t", "%9", "C-c") in sent


def test_prepare_run_refuses_merged_mr(monkeypatch):
    w = {"worktreeId": "w1", "displayName": "ws1", "path": "/tmp/ws1", "branch": "feat", "agents": []}
    monkeypatch.setattr(dash, "live_agents", lambda: {"/tmp/ws1": (w, None)})
    monkeypatch.setattr(dash, "_active_pane_error", lambda *_a: "")
    monkeypatch.setattr(dash, "_scanned_row_for", lambda **_k: {"mr": {"state": "merged"}})
    res = dash._prepare_run("ws1", "fix it", "w1", "", False, False)
    assert "already merged" in res["error"]


def test_asks_still_current_rejects_merged_mr(monkeypatch):
    monkeypatch.setattr(dash, "_scanned_row_for", lambda **_k: {
        "id": "w1", "branch": "feat", "goal": "g", "mr": {"state": "merged", "sha": "aaa"}, "next": {"step": "done"},
    })
    row = {"id": "w1", "branch": "feat", "goal": "g", "mr": {"state": "opened", "sha": "aaa"}, "next": {"step": "reviewed"}}
    with pytest.raises(asks.StaleAnswer, match="already merged"):
        asks._still_current(row)


def test_agent_hooks_skip_when_workspace_merged(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "scripts").mkdir()
    (wt / "scripts" / "check_safety.py").write_text("# ok\n")
    home = tmp_path / "gl"
    home.mkdir()
    (home / "last.json").write_text(json.dumps({"rows": [{"path": str(wt), "mr": {"state": "merged"}}]}))
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    assert agent_hook._workspace_is_merged(wt) is True
    assert agent_hook.handle_agy_stop({"cwd": str(wt)}, root=wt) == {}
    assert agent_hook.handle_claude_stop_ask({"cwd": str(wt), "last_assistant_message": "Should I push?"}) == {}


def test_agent_overlay_short_circuits_on_done_done():
    ws = {
        "id": "w1",
        "next": {"step": "done", "owner": "done", "action": "MR merged: cleanup.py removes it"},
        "agent": {"state": "done", "said": "Should I open a follow-up PR?"},
    }
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "done"
    assert ws["next"]["step"] == "done"


def test_cleanup_discardable_untracked_and_stale_pre_merge_prompt(monkeypatch):
    with mock.patch.object(cleanup, "git", return_value="?? .ruff_cache/\n?? .pytest_cache/\n?? coverage.xml\n"):
        assert cleanup._has_real_dirty("/tmp/wt", merged=True) is False
        assert cleanup._has_real_dirty("/tmp/wt", merged=False) is True
    with mock.patch.object(cleanup, "git", return_value="?? .ruff_cache/\n M scripts/foo.py\n"):
        assert cleanup._has_real_dirty("/tmp/wt", merged=True) is True
    with mock.patch.object(cleanup, "git", return_value="?? scratch.txt\n"):
        assert cleanup._has_real_dirty("/tmp/wt", merged=True) is True

    wt = {"path": "/tmp/wt", "agents": [{"agentType": "agy", "state": "waiting", "asking": True, "stateStartedAt": 1000.0}]}
    with mock.patch.object(cleanup, "last_turn_ms", return_value=1000.0):
        assert cleanup._stale_pre_merge_prompt(wt, 2000.0) is True
        assert cleanup._stale_pre_merge_prompt(wt, 500.0) is False
    wt_new_prompt = {"path": "/tmp/wt", "agents": [{"agentType": "agy", "state": "waiting", "asking": True, "stateStartedAt": 2500.0}]}
    with mock.patch.object(cleanup, "last_turn_ms", return_value=1000.0):
        assert cleanup._stale_pre_merge_prompt(wt_new_prompt, 2000.0) is False


def test_cleanup_save_and_drop_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    wt = tmp_path / "oss-phase-1"
    wt.mkdir()
    rows = [
        {"name": "oss-phase-1", "path": str(wt), "tip": "827f40b9", "verdict": "skip",
         "reason": "MR #740 merged, but local commits aren't in the MR head or any remote"},
        {"name": "busy-ws", "path": str(tmp_path / "busy"), "tip": "111", "verdict": "skip",
         "reason": "MR #742 merged, but a terminal was active in the last 30m"},
    ]
    with mock.patch.object(cleanup, "git", return_value="827f40b9 follow-up tweak\n"):
        saved = cleanup.save_skipped(rows)
    assert list(saved) == [str(wt)]
    assert saved[str(wt)]["code"] == "local_commits"
    assert saved[str(wt)]["commits"] == ["827f40b9 follow-up tweak"]
    loaded = dash._read_cleanup_skipped()
    assert str(wt) in loaded
    cleanup.drop_skipped("")
    cleanup.drop_skipped(str(wt))
    assert dash._read_cleanup_skipped() == {}
    cleanup.drop_skipped(str(wt))  # already absent

    # Exercise all _skip_code branches and dirty/non-dir _skip_entry paths
    assert cleanup._skip_code("MR #1 merged, but has uncommitted/untracked changes") == "dirty"
    assert cleanup._skip_code("MR #1 merged, but its agent is stopped on a prompt waiting for you") == "waiting_prompt"
    assert cleanup._skip_code("MR #1 closed, but its agent holds text you haven't sent") == "unsent_draft"
    assert cleanup._skip_code("MR #1 merged, but claude runs in it outside Greenlight") == "outside_agent"
    assert cleanup._skip_code("something else") == "other"
    assert cleanup._skip_entry({"path": str(tmp_path / "missing"), "reason": "MR #1 merged, but has uncommitted/untracked changes"})["code"] == "dirty"
    with mock.patch.object(cleanup, "git", return_value=" M a.py\n?? b.py\n"):
        dirty_entry = cleanup._skip_entry({"path": str(wt), "reason": "MR #1 merged, but has uncommitted/untracked changes"})
    assert dirty_entry["code"] == "dirty" and dirty_entry["dirty"] == 2
    assert dash._cleanup_skip_for(str(wt), {str(wt): dirty_entry})["dirty"] == 2
    assert dash._cleanup_skip_for(str(wt), {str(wt): {"code": "other"}}) is None


def test_dash_attaches_cleanup_skip_to_sidebar_and_puck(tmp_path, monkeypatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    wt = tmp_path / "oss-phase-1"
    wt.mkdir()
    (tmp_path / "cleanup_skipped.json").write_text(json.dumps({
        str(wt): {
            "code": "local_commits",
            "reason": "MR #740 merged, but local commits aren't in the MR head or any remote",
            "commits": ["827f40b9 follow-up tweak"],
            "ts": 1734476000,
        }
    }))
    frame = dash.DisplayFrame()
    item = {"path": str(wt), "name": "oss-phase-1", "agent": "done", "branch": "oss-phase-1"}
    row = {
        "id": "w1", "name": "oss-phase-1", "path": str(wt), "project": "cbarraford/greenlight",
        "repo": "greenlight", "goal": "phase 1", "agent": {"state": "done", "type": "agy", "last": ""},
        "next": {"step": "done", "owner": "done", "action": "MR merged: cleanup.py removes it"},
        "mr": {"ref": "#740", "state": "merged", "title": "OSS phase 1", "sha": "abc"},
    }
    dash._apply_sidebar_scan(item, row, {"path": str(wt), "agents": []}, None, frame, None)
    assert item["state"] == "done"
    assert item["cleanup_skip"]["code"] == "local_commits"
    assert item["cleanup_skip"]["commits"] == ["827f40b9 follow-up tweak"]
    hosts = dash.WorkspaceHosts({})
    puck = dash._dashboard_puck(row, {"path": str(wt), "branch": "oss-phase-1", "agents": []}, frame, hosts, {}, {})
    assert puck["cleanup_skip"]["code"] == "local_commits"


def test_unpushed_ahead_of_mr_and_tree_merge_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    assert dash._unpushed_ahead_of_mr("", "deadbeef") is False
    wt = tmp_path / "ws1"
    wt.mkdir()
    with mock.patch.object(dash.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="827f40b9\n")):
        assert dash._unpushed_ahead_of_mr(str(wt), "deadbeef") is True
    with mock.patch.object(dash.subprocess, "run", side_effect=OSError("no git")):
        assert dash._unpushed_ahead_of_mr(str(wt), "deadbeef") is False
    row = {
        "id": "w1", "name": "ws1", "path": str(wt), "project": "cbarraford/greenlight",
        "forge": "github", "agent": {"state": "done"},
        "mr": {"iid": 740, "sha": "deadbeef", "target_branch": "main", "state": "opened"},
        "next": {"step": "merge", "owner": "greenlight", "cmd": ["gh", "pr", "merge", "740"]},
    }
    (tmp_path / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.setattr(dash, "moves", lambda _r: [{"kind": "merge", "auto": True}])
    monkeypatch.setattr(dash, "_live_goal_guard", lambda *_a: None)
    monkeypatch.setattr(dash, "_unpushed_ahead_of_mr", lambda p, s: p == str(wt) and s == "deadbeef")
    res = dash.tree_merge(str(wt), automatic=True)
    assert "unpushed local commits" in res["error"]
