"""Unit tests for Cluster D fullsend overnight fixes."""
from __future__ import annotations

import json
import os
from unittest import mock

import adopt
import audit
import dash
import diag
import fullsend
import greenlight
import microtick
import pytest


@pytest.fixture
def env(gl_home):
    greenlight._REF_RESOLVED_CACHE.clear()
    return gl_home, {
        "diag": diag,
        "greenlight": greenlight,
        "microtick": microtick,
        "fullsend": fullsend,
        "dash": dash,
        "adopt": adopt,
    }


def test_verifier_wrapping_up_does_not_block_ready(env):
    """Fix 1: fresh PASS verdict in current session lets `ready` stay greenlight-owned while verifier wraps up."""
    _, m = env
    gl = m["greenlight"]

    ws = {
        "id": "w1",
        "agent": {"state": "working", "type": "agy", "terminal": "%1", "created": 1_000_000, "last": ""},
        "mr": {"sha": "head123", "verify": {"verdict": "pass", "sha": "head123", "stale": False, "ts": 2000}},
        "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"},
    }
    gl._mechanical_step(ws, state="working", idle=False)
    assert ws["next"]["owner"] == "greenlight"

    # Stale or mismatched SHA or non-pass verdict or earlier-session verdict must still hold as working.
    for mutate in (
        lambda r: r["mr"]["verify"].update(verdict="fail"),
        lambda r: r["mr"]["verify"].update(stale=True),
        lambda r: r["mr"]["verify"].update(sha="other"),
        lambda r: r["mr"]["verify"].update(ts=500),  # before agent created (1_000_000 ms)
        lambda r: r["next"].update(step="merge"),
    ):
        r = json.loads(json.dumps(ws))
        mutate(r)
        gl._mechanical_step(r, state="working", idle=False)
        assert r["next"]["owner"] == "working"

    # A live prompt/interruption still escalates to owner="me" even with a PASS verdict.
    r_wait = json.loads(json.dumps(ws))
    gl._mechanical_step(r_wait, state="waiting_for_user", idle=False)
    assert r_wait["next"]["owner"] == "me"


def test_mid_rebase_working_agent_not_interrupted(env, tmp_path):
    """Fix 2: detached HEAD during an active rebase with a working agent is `owner=working`, not `owner=me`."""
    _, m = env
    gl, fs = m["greenlight"], m["fullsend"]

    wt_path = str(tmp_path / "wt")
    os.makedirs(wt_path, exist_ok=True)
    w = {
        "worktreeId": "w-reb",
        "repoId": "repo1",
        "displayName": "ws-reb",
        "path": wt_path,
        "branch": "",
        "comment": "Merge #10",
        "agents": [{"state": "working", "agentType": "codex", "paneKey": "t:1"}],
    }
    fake_rebase = {"branch": "feat/reb", "files": ["a.py"]}
    with mock.patch.object(fs, "interrupted", return_value=fake_rebase), \
         mock.patch.object(fs, "members", return_value={}):
        rows, skipped, _ = gl._scan_rows([w], {"repo1": ("github", "octo/app")}, {})
    assert not skipped and len(rows) == 1
    assert rows[0]["rebase"] == fake_rebase
    assert rows[0]["next"] == {"step": "no_conflicts", "owner": "working", "action": "Rebasing"}

    # Once the agent stops working, the same detached rebase becomes "Resume interrupted rebase".
    w_done = {**w, "agents": [{"state": "done", "agentType": "codex", "paneKey": "t:1"}]}
    with mock.patch.object(fs, "interrupted", return_value=fake_rebase), \
         mock.patch.object(fs, "members", return_value={}):
        rows2, _, _ = gl._scan_rows([w_done], {"repo1": ("github", "octo/app")}, {})
    assert rows2[0]["next"] == {"step": "no_conflicts", "owner": "me", "action": "Resume interrupted rebase"}


def test_ref_resolved_github_issues_api_and_cache(env):
    """Fix 3: GitHub `_ref_resolved` uses REST issues endpoint (no `gh pr view` 404s) and caches results."""
    _, m = env
    gl = m["greenlight"]

    with mock.patch.object(gl, "gh", return_value={"state": "closed"}) as m_gh, \
         mock.patch.object(gl, "mr_state") as m_mr:
        assert gl._ref_resolved("github", "octo/app", "#", 644) is True
        assert gl._ref_resolved("github", "octo/app", "#", 644) is True  # cached hit
        assert m_gh.call_count == 1
        m_gh.assert_called_once_with("api", "repos/octo/app/issues/644")
        m_mr.assert_not_called()

    # Open issue is cached as False and avoids repeat lookups.
    with mock.patch.object(gl, "gh", return_value={"state": "open"}) as m_gh:
        assert gl._ref_resolved("github", "octo/app", "#", 641) is False
        assert gl._ref_resolved("github", "octo/app", "#", 641) is False
        assert m_gh.call_count == 1

    # Transient API error or response missing "state" returns False and is NOT cached.
    with mock.patch.object(gl, "gh", side_effect=RuntimeError("network")) as m_gh:
        assert gl._ref_resolved("github", "octo/app", "#", 699) is False
    with mock.patch.object(gl, "gh", return_value={}) as m_gh:
        assert gl._ref_resolved("github", "octo/app", "#", 699) is False
    with mock.patch.object(gl, "gh", return_value={"state": "closed"}) as m_gh:
        assert gl._ref_resolved("github", "octo/app", "#", 699) is True
        assert m_gh.call_count == 1


def test_audited_merge_handles_closed_verdict_without_escalating(env):
    """_audited_merge returns ('done', ...) when merge_verdict reports closed=True instead of escalating to 'me'."""
    _, m = env
    gl = m["greenlight"]
    ws = {"project": "octo/app", "forge": "github", "path": "/tmp/wt", "name": "wt"}
    mr = {"iid": 7, "sha": "abc123", "target_branch": "main", "state": "opened"}
    with mock.patch.object(audit, "merge_verdict", return_value={"ok": False, "failed": [], "closed": True}):
        owner, action, cmd = gl._audited_merge(ws, mr, ["gh", "pr", "merge", "7"])
    assert owner == "done" and "already merged or closed" in action and cmd is None


def test_ci_edges_skips_semantic_merge_audit(env):
    """Fix 4: `_ci_edges` does not poll CI when `step == 'merge'` is waiting on semantic audit."""
    _, m = env
    mt = m["microtick"]

    polled: list[str] = []

    def fake_settled(row):
        polled.append(row["path"])
        return "sha123"

    rows = {
        "/w/audit": {"path": "/w/audit", "next": {"step": "merge", "owner": "ci",
                                                  "action": "automerge waits on the semantic audit of deadbeef"}},
        "/w/merge-ci": {"path": "/w/merge-ci", "next": {"step": "merge", "owner": "ci",
                                                        "action": "merge status ci_still_running"}},
        "/w/ci": {"path": "/w/ci", "next": {"step": "ci_green", "owner": "ci", "action": "CI running"}},
    }
    out, fired = mt._ci_edges(rows, {"ci": {"/w/audit": "oldsha"}}, fake_settled)
    assert "/w/audit" not in polled
    assert sorted(polled) == ["/w/ci", "/w/merge-ci"]
    assert "/w/audit" not in fired
    assert sorted(out) == [("/w/ci", "ci"), ("/w/merge-ci", "ci")]


def test_fullsend_prune_clears_stale_rebase_and_emits_diag(env, tmp_path):
    """Fix 5a & 5b: `prune()` clears `m['rebase']` once PR head advances and emits `full_send did=off` on prune."""
    _, m = env
    fs, diag = m["fullsend"], m["diag"]

    p_active = str(tmp_path / "active")
    p_merged = str(tmp_path / "merged")
    os.makedirs(p_active, exist_ok=True)
    os.makedirs(p_merged, exist_ok=True)

    fs.set_member(p_active, "ws-active", "c-active", True, wid="w1", branch="feat-1")
    fs.set_member(p_merged, "ws-merged", "c-merged", True, wid="w2", branch="feat-2")

    # Attach a completed rebase record to ws-active.
    data = fs.load()
    data["members"][fs.norm(p_active)]["rebase"] = {
        "identity": {"generation": data["members"][fs.norm(p_active)]["generation"], "remote": "orig-sha"},
        "assignment": "a1",
        "original": "orig-sha",
        "onto": "main-sha",
        "result": "rebased-sha",
    }
    fs._write(fs.FILE, data)

    # While PR head is still at orig-sha, rebase record is preserved.
    row_active_before = {"path": p_active, "id": "w1", "branch": "feat-1", "mr": {"state": "opened", "sha": "orig-sha"}}
    row_merged = {"path": p_merged, "id": "w2", "branch": "feat-2", "mr": {"state": "merged", "sha": "m-sha"}}
    events: list[tuple[str, dict]] = []
    with mock.patch.object(diag, "event", side_effect=lambda k, **kw: events.append((k, kw))):
        gone = fs.prune([row_active_before, row_merged])
    assert gone == [fs.norm(p_merged)]
    assert "rebase" in fs.load()["members"][fs.norm(p_active)]
    assert any(k == "full_send" and kw.get("did") == "off" and kw.get("ws_h") == diag.h("ws-merged") for k, kw in events)

    # Once PR head advances to result (or moves off remote), m["rebase"] is cleared.
    row_active_after = {"path": p_active, "id": "w1", "branch": "feat-1", "mr": {"state": "opened", "sha": "rebased-sha"}}
    fs.prune([row_active_after])
    assert "rebase" not in fs.load()["members"][fs.norm(p_active)]


def test_dash_fullsend_op_rejects_done_and_uses_single_lock(env, tmp_path):
    """Fix 5c: `fullsend_op('on', ...)` rejects merged/closed/done workspaces and uses one `fullsend-toggle.lock`."""
    gl_home, m = env
    dash = m["dash"]

    wt_done = str(tmp_path / "wt-done")
    wt_open = str(tmp_path / "wt-open")
    os.makedirs(wt_done, exist_ok=True)
    os.makedirs(wt_open, exist_ok=True)
    rows = [
        {"id": "w-merged", "name": "ws-merged", "card": "c-merged", "path": wt_done, "branch": "b1",
         "mr": {"state": "merged", "iid": 1}, "next": {"step": "done", "owner": "done"}},
        {"id": "w-closed", "name": "ws-closed", "card": "c-closed", "path": wt_done, "branch": "b2",
         "mr": {"state": "closed", "iid": 2}, "next": {"step": "done", "owner": "done"}},
        {"id": "w-done", "name": "ws-done", "card": "c-done", "path": wt_done, "branch": "b3",
         "mr": {"state": "opened", "iid": 3}, "next": {"step": "done", "owner": "done"}},
        {"id": "w-owner-done", "name": "ws-owner-done", "card": "c-owner-done", "path": wt_done, "branch": "b3b",
         "mr": {"state": "opened", "iid": 31}, "next": {"step": "merge", "owner": "done"}},
        {"id": "w-upper", "name": "ws-upper", "card": "c-upper", "path": wt_done, "branch": "b3c",
         "mr": {"state": "MERGED", "iid": 32}, "next": {"step": "merge", "owner": "greenlight"}},
        {"id": "w-open", "name": "ws-open", "card": "c-open", "path": wt_open, "branch": "b4",
         "mr": {"state": "opened", "iid": 4}, "next": {"step": "ci_green", "owner": "ci"}},
    ]
    (gl_home / "last.json").write_text(json.dumps({"rows": rows}))

    for name in ("ws-merged", "ws-closed", "ws-done", "ws-owner-done", "ws-upper"):
        res = dash.fullsend_op("on", name)
        assert res["ok"] is False and "error" in res

    with mock.patch.object(m["fullsend"], "wake"):
        ok_res = dash.fullsend_op("on", "ws-open")
    assert ok_res["ok"] is True and ok_res["full_send"] is True

    locks = [p.name for p in gl_home.glob("fullsend-toggle*.lock")]
    assert locks == ["fullsend-toggle.lock"]


def test_adopt_apply_logs_worktree_basename(env, tmp_path):
    """Fix 6: `adopt.apply` logs and notes `Path(out['path']).name` instead of raw `c['name']` with `/`."""
    _, m = env
    adopt, gl, diag = m["adopt"], m["greenlight"], m["diag"]

    c = {
        "key": "octo/app#99",
        "project": "octo/app",
        "forge": "github",
        "iid": 99,
        "role": "author",
        "name": "ci/flake-fixes-99",
        "source_branch": "ci/flake-fixes-99",
    }
    plan = {"create": [c], "dismissed": {}, "seen": {}, "pings": [], "items": []}
    events: list[tuple[str, dict]] = []
    with mock.patch.object(adopt, "create", return_value={"path": str(tmp_path / "ci-flake-fixes-99"), "branch": "ci/flake-fixes-99"}), \
         mock.patch.object(diag, "event", side_effect=lambda k, **kw: events.append((k, kw))):
        adopt.apply(plan)

    rec = json.loads(adopt.LOG.read_text().splitlines()[-1])
    assert rec["ws"] == "ci-flake-fixes-99"
    assert "adopted #99 (author)" in gl.history_file("ci-flake-fixes-99").read_text()
    assert not gl.history_file("ci/flake-fixes-99").exists()
    assert any(k == "adopt" and kw.get("ws_h") == diag.h("ci-flake-fixes-99") for k, kw in events)
